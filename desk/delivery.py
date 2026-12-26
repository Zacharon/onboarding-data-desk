"""Send the clean records to Atlas CMMS: prepare, approve, send, read back.

An approval covers the exact text of every request, the address and the company,
by their SHA-256. The sender works from the stored text and nothing else. It checks
that hash, the approval and the customer's data again before each request.

A request is marked as sent when the connection is open and only the sending is left,
so a worker that was asleep finds out that its turn is over. If the answer is lost, whoever takes
over looks for the records first. Atlas saves a request whole or not at all, so they
are all there or none are. If none are, it waits an hour before it sends them again,
because the first try could still arrive and Atlas would make them twice.

A record counts as sent from here only if this account made it. Atlas can't be asked to
refuse a repeat, so one gap stays: a computer that stops for over an hour between
the last look at the clock and the sending. That worker sees afterwards that a second request
went out, and the report says so until a new comparison finds everything right.
"""
import hashlib
import html
import json
import os
import time
import uuid
from datetime import UTC, datetime

from . import atlas, jobs
from .atlas import KINDS, TITLES, Atlas
from .core import Refused, _now
from .http_target import LATE
from .target import Stopped, Unavailable

GRANT = 24 * 3600  # seconds an approval lasts. After that a person approves again, and what was sent isn't repeated
FRESH = 60  # seconds between the note that a request is leaving and the moment it's too late to send it. Far less than LATE
FORMAT = 2  # of a stored plan. One from another version of this app can't be sent, only prepared again
LOOKS, PAUSE = 30, 1.0  # how often to look for records that Atlas accepted but doesn't show yet, and the wait in between
SCHEMA = """
CREATE TABLE IF NOT EXISTS deliveries(id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL, body TEXT NOT NULL, digest TEXT NOT NULL, version TEXT NOT NULL,
  made_by TEXT NOT NULL, at TEXT NOT NULL, approved TEXT, approved_by TEXT, approved_at REAL, result TEXT);
CREATE TABLE IF NOT EXISTS delivery_steps(delivery_id INTEGER, step INTEGER, state TEXT NOT NULL, at REAL NOT NULL DEFAULT 0, PRIMARY KEY(delivery_id,step));
CREATE TABLE IF NOT EXISTS sent_late(project_id INTEGER NOT NULL, kind TEXT NOT NULL, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS delivered(project_id INTEGER, address TEXT, company TEXT, kind TEXT, key TEXT, atlas_id INTEGER, PRIMARY KEY(project_id,address,company,kind,key));
"""


def digest_of(body):
    """The identity an approval is tied to. The same text always gives the same one, and any change gives another."""
    return hashlib.sha256(body.encode()).hexdigest()


def lane(project_id):
    """Deliveries wait in a queue of their own, so that a stopped delivery doesn't look like a stopped load, or the other way round."""
    return -project_id


def from_settings(environ=None):
    env = os.environ if environ is None else environ
    url = env.get("DESK_ATLAS_URL", "").strip()
    if not url:
        raise Refused("DESK_ATLAS_URL isn't set, so nothing can be sent. You can still save the files and import them in Atlas by hand")
    return Atlas(url, env.get("DESK_ATLAS_KEY", "").strip(), env.get("DESK_ATLAS_SESSION", "").strip(), float(env.get("DESK_ATLAS_TIMEOUT") or 120))


def _until(t):
    return f"{datetime.fromtimestamp(t, UTC):%Y-%m-%d %H:%M} UTC"


class Delivery:
    def __init__(self, desk, client=None):
        self.d, self.con, self._client = desk, desk.con, client
        self.con.executescript(SCHEMA)

    @property
    def client(self):
        self._client = self._client or from_settings()
        return self._client

    # ---- prepare: anyone may ----------------------------------------------------
    def _clean(self, p):
        """The records a person has already been asked about, as Atlas's import rows. Returns (report, rows, left out)."""
        d, pack = self.d, self.d.pack(p)
        if "atlas" not in pack:
            raise Refused(f"the {p['pack']} pack doesn't say how its records are written in {atlas.PRODUCT}")
        if d.target.remote:
            raise Refused("Atlas is filled from the copy on this computer; use a data folder without DESK_TARGET_URL")
        report = d.report(p["name"])
        if not report["go"]:
            raise Refused("the go-live report isn't ready; load the files and answer the held rows first")
        rows, left = atlas.build(pack, {e: d.target.records(p["id"], e) for e in pack["entities"]}, {f["entity"]: f["name"] for f in d.files(p)})
        return report, rows, left

    def files(self, actor, project):
        """The same rows as files for Atlas's own import page. Returns ({file name: bytes}, [what is left out])."""
        p = self.d.project(project)
        _, rows, left = self._clean(p)
        self.d._log(p["id"], actor, "made Atlas files", ", ".join(f"{len(rows[k])} {k}" for k in KINDS))
        return {f"{n}-{k}.xlsx": atlas.workbook(k, rows[k]) for n, k in enumerate(KINDS, 1) if rows[k]}, left

    def prepare(self, actor, project):
        """Work out exactly what would be sent, by reading Atlas and writing nothing there."""
        p = self.d.project(project)
        before = self._standing(p)
        report, rows, left = self._clean(p)
        if self._running(p):
            raise Refused("a delivery is still being sent; wait until it has finished")
        client = self.client
        account = client.account()
        self._settle(p, client, account)
        mine, make, change = {k: self._mine(p, account, k) for k in KINDS[1:]}, {k: [] for k in KINDS}, {k: [] for k in KINDS}
        was, same, used, there = {}, dict.fromkeys(KINDS, 0), {}, client.places()
        for r in rows["locations"]:
            hits = there.get(r["id"].casefold(), [])
            if len(hits) > 1:
                raise Refused(f"Atlas has {len(hits)} locations called {r['id']} and would pick one by itself; rename or remove one there first")
            if hits:
                used[r["id"]] = hits[0]["id"]
                same["locations"] += 1
            else:
                make["locations"].append(r)
        no_asset = set()  # left out here, so their work orders have nothing to point to
        for kind in KINDS[1:]:
            ids = mine[kind]
            by_id = {r["id"]: r for r in client.find(kind, "id", sorted({ids[r["id"]] for r in rows[kind] if r["id"] in ids}))}
            key = atlas.KEY[kind]
            found = client.by_key(kind, [r["body"][key] for r in rows[kind]])
            named = client.by_key(kind, [r["body"]["name"] for r in rows[kind]], "name") if kind == "assets" else {}  # a work order would find the wrong one of two
            for r in rows[kind]:
                now, others = by_id.get(ids.get(r["id"])), [x for x in found[r["body"][key]] + named.get(r["body"].get("name"), []) if x["id"] != ids.get(r["id"])]
                if r.get("asset") in no_asset:
                    left.append({"kind": kind, "id": r["id"], "why": f"{r['asset']}, the record it belongs to, is left out"})
                elif others:
                    left.append({"kind": kind, "id": r["id"], "why": "Atlas already has a record with this " + ("barcode or name" if kind == "assets" else "title") + " that this project didn't create, so it is left alone"})
                    if kind == "assets":
                        no_asset.add(r["id"])
                elif now is None:
                    make[kind].append(r)
                elif self._differing(kind, r, now, mine["assets"], used):
                    change[kind].append(r)
                    was[kind, r["id"]] = {"was_id": now["id"], "was": atlas.shown(kind, now)}
                else:
                    same[kind] += 1
        requests = []
        for kind in KINDS:
            todo = [(r, was.get((kind, r["id"]))) for r in make[kind] + change[kind]]
            for i in range(0, len(todo), atlas.BATCH):
                part = todo[i:i + atlas.BATCH]
                text = atlas.text_of([{**({"id": old["was_id"]} if old else {}), **r["body"]} for r, old in part])
                # Atlas asks for a number to report progress under. Taken from the content, so the same content is the same request.
                ref = uuid.uuid5(uuid.NAMESPACE_URL, f"{client.where} {account['company']} {digest_of(text)}")
                requests.append({"kind": kind, "path": f"/import/{kind}?uuid={ref}", "text": text,
                                 "items": [{"id": r["id"], "row": r["row"], "asset": r.get("asset"), **(old or {})} for r, old in part]})
        stale = [{"kind": k, "id": x} for k in KINDS[1:] for x in sorted(mine[k].keys() - {r["id"] for r in rows[k]})]
        body = json.dumps({"format": FORMAT, "product": atlas.PRODUCT, "version": atlas.VERSION, "address": client.where, "account": account, "project": p["name"], "pack": p["pack"],
                           "requests": requests, "left_out": left, "already_right": same, "location_ids": used, "locations_there": sorted(x["id"] for xs in there.values() for x in xs), "no_longer_in_your_files": stale,
                           "notes": atlas.FACTS + ([atlas.LINKED] if atlas.coded_links(rows) else []) + ([atlas.UPDATES] if was else []), "data": report["digest"]}, sort_keys=True, ensure_ascii=True)

        def go():
            if self._running(p) or self._standing(p) != before:
                raise Refused("something was prepared, approved or changed while this was being worked out; look at what is there now, or prepare again")
            row = self._last(p)
            if row is None or row["digest"] != digest_of(body) or row["result"]:
                self.con.execute("INSERT INTO deliveries(project_id,body,digest,version,made_by,at) VALUES(?,?,?,?,?,?)",
                                 (p["id"], body, digest_of(body), self.d._version(p), f"{type(actor).__name__.lower()}:{actor.name}", _now()))
                self.con.execute("DELETE FROM jobs WHERE project_id=? AND state!='done'", (lane(p["id"]),))  # what it would have sent isn't current any more
                self.d._log(p["id"], actor, "prepared a delivery", f"{len(requests)} requests, {digest_of(body)[:16]}")
        self.d._tx(go)
        return self.latest(project)

    @staticmethod
    def _differing(kind, r, now, assets, places):
        """Fields that need sending again. A link is judged by the record it leads to: an asset's name may be about to change, and a location's name may have moved to another one."""
        fields = [f for f in atlas.differing(kind, r["body"], now, new=False) if f not in ("assetName", "locationName")]
        want, place = assets.get(r["asset"], "not there yet") if r.get("asset") else None, r["body"].get("locationName")
        there = {n.casefold(): i for n, i in places.items()}.get(html.unescape(place).casefold(), "not there yet") if place else None
        return fields + ["assetName"] * (atlas.dig(now, "asset.id") != want and kind == "work-orders") + ["locationName"] * (atlas.dig(now, "location.id") != there)

    def _settle(self, p, client, account):
        """Find out what an unanswered request did before anything new is worked out."""
        row = self._last(p)
        for n, state, at in self._steps(row) if row else []:
            if state == "sent":
                plan = json.loads(row["body"])
                if plan["address"] != client.where:
                    raise Refused(f"a request to {plan['address']} has no answer yet; set DESK_ATLAS_URL back to it and finish that first")
                if any(plan["account"][k] != account[k] for k in ("company", "user")):
                    raise Refused(f"a request signed in as {plan['account']['user']} has no answer yet; use that key again and finish that first")
                sides, ids = self._look(client, account, plan, n)
                if set(sides.values()) == {"ours"}:
                    self._landed(p, row, plan, n, ids)
                elif time.time() < at + LATE:
                    raise Refused(f"an earlier request got no clear answer and could still arrive; prepare again after {_until(at + LATE)}")
                else:
                    self.con.execute("UPDATE delivery_steps SET state='waiting' WHERE delivery_id=? AND step=?", (row["id"], n))

    # ---- look at it -----------------------------------------------------------------
    def _last(self, p):
        return self.d._one("SELECT * FROM deliveries WHERE project_id=? ORDER BY id DESC LIMIT 1", p["id"])

    def _standing(self, p):
        """What a new plan must not overtake: the data it is made from, and the newest plan with what a person or a worker did to it."""
        row = self._last(p)
        return self.d._version(p), row and (row["id"], row["approved_at"], row["result"])

    def _steps(self, row):
        return [tuple(s) for s in self.con.execute("SELECT step,state,at FROM delivery_steps WHERE delivery_id=? ORDER BY step", (row["id"],))]

    def _running(self, p):
        return self.d._one("SELECT 1 FROM jobs WHERE project_id=? AND state IN ('queued','running')", lane(p["id"])) is not None

    def _mine(self, p, account, kind):
        """{ID in the customer's file: ID in Atlas} for the records this project made there."""
        return {r["key"]: r["atlas_id"] for r in self.con.execute("SELECT key,atlas_id FROM delivered WHERE project_id=? AND address=? AND company=? AND kind=?",
                                                                  (p["id"], self.client.where, str(account["company"]), kind))}

    def latest(self, project):
        """The newest plan and how far it is, or None. Reads nothing outside this computer."""
        p = self.d.project(project)
        row = self._last(p)
        if row is None:
            return None
        plan, steps = json.loads(row["body"]), {n: state for n, state, _ in self._steps(row)}
        job = self.d._one("SELECT * FROM jobs WHERE project_id=? ORDER BY id DESC LIMIT 1", lane(p["id"]))
        state = ("sent" if row["result"] else "nothing to send" if not plan["requests"] else "waiting for approval" if not row["approved"]
                 else "stopped" if job and job["state"] == "failed" else "being sent")
        late = [dict(r) for r in self.con.execute("SELECT kind,at FROM sent_late WHERE project_id=? ORDER BY at", (p["id"],))]
        if late and state in ("sent", "nothing to send"):
            state = "check again"
        return {"digest": row["digest"], "state": state, "current": self.d._version(p) == row["version"], "plan": plan, "approved_by": row["approved_by"],
                "requests_done": sum(steps.get(n) == "done" for n in range(len(plan["requests"]))), "error": job["error"] if job and state in ("stopped", "being sent") else None,
                "retry_at": job["run_after"] if job and state == "being sent" else 0, "result": json.loads(row["result"]) if row["result"] else None, "sent_late": late}

    # ---- approve: only a person may ------------------------------------------------
    def approve(self, actor, project, digest):
        """Allow exactly the content the person was looking at, and start sending it."""
        self.d._person(actor)
        p = self.d.project(project)
        row = self._last(p)
        if row is None or row["digest"] != digest or digest_of(row["body"]) != digest:
            raise Refused("what would be sent changed since you opened it; read it again")
        self._still_true(p, row)

        def go():
            now = self._last(p)
            if now["id"] != row["id"] or self.d._version(p) != row["version"]:
                raise Refused("what would be sent changed since you opened it; read it again")
            if now["result"]:
                raise Refused("this has already been sent")
            if not json.loads(row["body"])["requests"]:
                raise Refused("there's nothing to send")
            if self._running(p):
                raise Refused("this is already being sent")
            self.con.execute("UPDATE deliveries SET approved=?,approved_by=?,approved_at=? WHERE id=?", (digest, actor.name, time.time(), row["id"]))
            self.con.execute("DELETE FROM jobs WHERE project_id=? AND state!='done'", (lane(p["id"]),))
            jobs.enqueue(self.con, lane(p["id"]), "atlas", {"delivery": row["id"], "project": p["id"]}, f"{lane(p['id'])}:atlas:{uuid.uuid4().hex}", 1)
            self.d._log(p["id"], actor, "approved a delivery", digest)
        self.d._tx(go)

    def _still_true(self, p, row):
        """The customer's data must still be what the plan was made from, and this version of the app must know how to send it."""
        if json.loads(row["body"]).get("format") != FORMAT:
            raise Refused("this was prepared by another version of the app; prepare it again and read it")
        if self.d._version(p) != row["version"] or self.d.report(p["name"])["digest"] != json.loads(row["body"])["data"]:
            raise Refused("the data changed after this was prepared; prepare it again and read the new content")

    # ---- send: a worker does ---------------------------------------------------------
    def _allowed(self, p, row_id):
        """Look again, as late as possible, whether this exact content may still be sent."""
        row = self._last(p)
        if row is None or row["id"] != row_id:
            raise Stopped("something newer was prepared. Read that and approve it")
        if not row["approved"] or row["approved"] != row["digest"] or digest_of(row["body"]) != row["approved"]:
            raise Stopped("the stored content isn't what a person approved, so nothing more is sent. Prepare it again")
        if time.time() > row["approved_at"] + GRANT:
            raise Stopped("the approval is more than a day old. Read the content and approve it again. What was sent isn't repeated")
        if self.d._version(p) != row["version"]:
            raise Stopped("the data changed after this was approved, so nothing more is sent. Prepare it again and approve the new content")
        return row

    def run(self, job, before_finish=lambda: None):
        p = self.d._one("SELECT * FROM projects WHERE id=?", job["payload"]["project"])
        row = self._allowed(p, job["payload"]["delivery"])
        try:
            self._still_true(p, row)
            _, rows, _ = self._clean(p)
            client = self.client
        except (Refused, ValueError) as x:
            raise Stopped(str(x)) from None
        plan = json.loads(row["body"])
        if client.where != plan["address"]:
            raise Stopped(f"the approval is for {plan['address']}, and DESK_ATLAS_URL now names another address")
        account = client.account()
        if account != plan["account"]:
            raise Stopped("the approval is for another account in Atlas than the one this key belongs to")
        self.d._tx(lambda: [self._note(p, plan, "locations", name, i) for name, i in plan["location_ids"].items()])
        for n in range(len(plan["requests"])):
            self._step(job, p, row, plan, n, client, account)
        began = time.time()
        result = self._read_back(p, plan, rows, client)
        before_finish()

        def write():
            self.con.execute("UPDATE deliveries SET result=? WHERE id=?", (json.dumps(result), row["id"]))
            self.con.execute("DELETE FROM sent_late WHERE project_id=? AND at<=?", (p["id"], began))  # what it did is in this result
            self.con.execute("INSERT INTO log(at,project_id,actor,action,detail) VALUES(?,?,?,'sent a delivery',?)",
                             (_now(), p["id"], f"person:{row['approved_by']}", f"{row['digest'][:16]}: {result['matched']} of {result['records']} records read back as approved"))
        jobs.finish(self.con, job, write)

    def _step(self, job, p, row, plan, n, client, account):
        request = plan["requests"][n]
        state, at = next(((s, a) for k, s, a in self._steps(row) if k == n), ("waiting", 0))
        if state == "done":
            return
        sides, ids = self._look(client, account, plan, n)
        if state == "sent":
            if set(sides.values()) == {"ours"}:
                return self._landed(p, row, plan, n, ids)
            if "ours" in sides.values():
                raise Stopped("only part of one request is in Atlas, which it shouldn't do. Look at those records there before anything else is sent")
            if time.time() < at + LATE:
                raise self._wait(at)
        if any(sides.values()):
            names = ", ".join(str(k) for k, v in sides.items() if v)[:200]
            raise Stopped(f"Atlas changed after this was prepared ({names}). Prepare it again and approve the new content")
        self._same_links(p, account, request, client)
        marked = []

        def mark():
            jobs.check(self.con, job)
            self._allowed(p, row["id"])
            now = time.time()
            self.con.execute("INSERT INTO delivery_steps VALUES(?,?,'sent',?) ON CONFLICT DO UPDATE SET state='sent',at=excluded.at", (row["id"], n, now))
            return now

        def leaving():
            marked.append(self.d._tx(mark))
            return marked[0] + FRESH
        known, said = client.send(request["path"], request["text"], leaving)
        now = marked[0] if marked else None
        if known in ("unsent", "no"):  # so the note that it left isn't true, unless somebody else made a newer one
            self.con.execute("UPDATE delivery_steps SET state=?,at=? WHERE delivery_id=? AND step=? AND at=?", (state, at, row["id"], n, now))
        if known == "unsent":
            raise Unavailable("Atlas couldn't be reached in time, so nothing was sent")
        if known == "no":
            if "HTTP 429" in said:
                raise Unavailable("Atlas says there were too many requests", time.time() + 60)
            raise Stopped(f"Atlas refused the {TITLES[request['kind']].lower()} ({said}). Nothing in that request was saved")
        self._only_once(p, row, n, now, request["kind"])
        for look in range(LOOKS if known == "yes" else 3):
            if look:
                client.sleep(PAUSE)
            sides, ids = self._look(client, account, plan, n)
            if set(sides.values()) == {"ours"}:
                return self._landed(p, row, plan, n, ids)
        taken = ", ".join(k for k, v in sides.items() if v == "theirs")[:200]
        if known == "yes" and taken:
            raise Stopped(f"Atlas accepted the {TITLES[request['kind']].lower()}, but {taken} leads to a record that isn't from here. Look at it there, then prepare again after {_until(now + LATE)}")
        if known == "yes":
            raise Stopped(f"Atlas accepted the {TITLES[request['kind']].lower()} but they aren't there. When an import fails, Atlas {atlas.VERSION} says so only in its own server log, "
                          f"under {request['path'].split('=')[1]}. A copy without a license takes no more imports, not even corrections, once it has 10 locations, 50 assets or 30 open work orders. Fix the cause, then approve again after {_until(now + LATE)}")
        raise self._wait(now)

    def _only_once(self, p, row, n, now, kind):
        """After a request left: see whether another worker had already taken over and sent it, or a person had given up on it. Then it may be in Atlas twice."""
        def go():
            step = self.d._one("SELECT state,at FROM delivery_steps WHERE delivery_id=? AND step=?", row["id"], n)
            if step and step["at"] == now and step["state"] in ("sent", "done"):
                return True
            self.con.execute("INSERT INTO sent_late VALUES(?,?,?)", (p["id"], kind, time.time()))
            self.con.execute("INSERT INTO log(at,project_id,actor,action,detail) VALUES(?,?,'agent:worker','sent a request again by mistake',?)",
                             (_now(), p["id"], f"{row['digest'][:16]}: the {TITLES[kind].lower()} may be in Atlas twice"))
            return False
        if not self.d._tx(go):
            raise jobs.LostLease(f"it stopped for so long that somebody else had taken over, and then it still sent the {TITLES[kind].lower()}. They may be in Atlas twice")

    def _same_links(self, p, account, request, client):
        """Atlas looks a location and an asset up by name. So each name must still lead to one record only, and to the one that was approved or made here."""
        pairs = list(zip(json.loads(request["text"]), request["items"], strict=True))
        places = {html.unescape(b["locationName"]) for b, _ in pairs if b.get("locationName")}
        assets = {html.unescape(b["assetName"]): i["asset"] for b, i in pairs if b.get("assetName")}
        there, known = client.places() if places else {}, self._mine(p, account, "locations")
        for name in sorted(places):
            if [r["id"] for r in there.get(name.casefold(), [])] != [known.get(name)]:
                raise Stopped(f"the name {name} doesn't lead to the location in Atlas that it did when this was prepared. Look at the locations there, then prepare it again")
        there, known = client.by_key("assets", sorted(assets), "name") if assets else {}, self._mine(p, account, "assets")
        for name, tag in sorted(assets.items()):
            if [r["id"] for r in there[name]] != [known.get(tag)]:
                raise Stopped(f"the name {name} doesn't lead to the asset {tag} in Atlas that this project sent. Look at the assets with that name there, then prepare it again")

    @staticmethod
    def _wait(at):
        return Unavailable(f"a request got no answer and its records aren't in Atlas. It could still arrive, so it isn't sent again before {_until(at + LATE)}", at + LATE)

    def _look(self, client, account, plan, n):
        """How Atlas shows each record of a request. Returns ({ID: side}, {ID: its number in Atlas}).

        The side is "" for the way it was before the request, and "ours" for the way it is after it. It's "theirs"
        for a new record that isn't from here: another account made it, or the location was already there.
        """
        request = plan["requests"][n]
        kind, pairs, out, numbers = request["kind"], list(zip(json.loads(request["text"]), request["items"], strict=True)), {}, {}
        key = atlas.KEY[kind]
        there = client.by_key(kind, [b[key] for b, i in pairs if "was" not in i])
        ids = [i["was_id"] for _, i in pairs if "was" in i]
        old = {r["id"]: r for r in client.find(kind, "id", ids)} if ids else {}
        makers = {}
        if kind == "locations":  # the short list doesn't say who made them
            before = set(plan.get("locations_there", []))
            makers = {r["id"]: r.get("createdBy") for r in client.find(kind, "id", sorted({r["id"] for hits in there.values() for r in hits} - before))}
        for b, i in pairs:
            if "was" not in i:
                hits = there[b[key]]
                ours = [r["id"] for r in hits if (makers.get(r["id"]) if kind == "locations" else r.get("createdBy")) == account["id"]]
                out[i["id"]] = "ours" if ours else "theirs" if hits else ""
                numbers.update({i["id"]: min(ours)} if ours else {})
            else:  # a record that is gone isn't the way it was, either
                now = old.get(i["was_id"])
                out[i["id"]] = "ours" if now is None or atlas.touched(i["was"], atlas.shown(kind, now)) else ""
                numbers[i["id"]] = i["was_id"]
        return out, numbers

    def _note(self, p, plan, kind, key, number):
        self.con.execute("INSERT INTO delivered VALUES(?,?,?,?,?,?) ON CONFLICT DO UPDATE SET atlas_id=excluded.atlas_id",
                         (p["id"], plan["address"], str(plan["account"]["company"]), kind, key, number))

    def _landed(self, p, row, plan, n, numbers):
        """Keep Atlas's numbers, so that a later correction changes these records and makes no new ones, and a link to them can be checked."""
        def go():
            for key, number in numbers.items():
                self._note(p, plan, plan["requests"][n]["kind"], key, number)
            self.con.execute("UPDATE delivery_steps SET state='done' WHERE delivery_id=? AND step=?", (row["id"], n))
        self.d._tx(go)

    # ---- read back --------------------------------------------------------------------
    def _read_back(self, p, plan, rows, client):
        """Read every record from Atlas, also those that were already right, and compare each field. What was sent is compared with the approved text."""
        sent = {(r["kind"], i["id"]): {"id": i["id"], "body": b, "asset": i["asset"], "new": "was" not in i}
                for r in plan["requests"] for b, i in zip(json.loads(r["text"]), r["items"], strict=True)}
        left = {(x["kind"], x["id"]) for x in plan["left_out"]}
        every = {k: [sent.pop((k, r["id"]), r) for r in rows[k] if (k, r["id"]) not in left] for k in KINDS}
        for (kind, _), r in sent.items():
            every[kind].append(r)
        return self._compare(p, plan["account"], every, client)

    def _compare(self, p, account, rows, client):
        """A location has to be the one that was approved or made here. If none is on record, its name has to lead to one location."""
        bad, seen, coded, ids = [], 0, 0, {k: self._mine(p, account, k) for k in KINDS}
        spot = {name: there[0]["id"] for name, there in client.places().items() if len(there) == 1} | {name.casefold(): i for name, i in ids["locations"].items()}
        for kind in KINDS:
            key = atlas.KEY[kind]
            found = client.by_key(kind, [r["body"][key] for r in rows[kind]])
            for r in rows[kind]:
                seen += 1
                hits = found[r["body"][key]]
                if len(hits) != 1:
                    bad.append({"kind": kind, "id": r["id"], "what": "twice" if hits else "missing", "fields": []})
                    continue
                fields = [] if kind == "locations" and not r.get("new") else atlas.differing(kind, r["body"], hits[0], r.get("new", False))
                if ids[kind].get(r["id"], hits[0]["id"]) != hits[0]["id"]:
                    fields.append("id")  # another record goes by this name now
                if r.get("asset") and atlas.dig(hits[0], "asset.id") != ids["assets"].get(r["asset"]) and "assetName" not in fields:
                    fields.append("assetName")  # the right name on the wrong record
                place = r["body"].get("locationName")
                if place and atlas.dig(hits[0], "location.id") != spot.get(html.unescape(place).casefold()) and "locationName" not in fields:
                    fields.append("locationName")
                if fields:
                    bad.append({"kind": kind, "id": r["id"], "what": "different", "fields": fields})
                coded += any(isinstance(v, str) and atlas.kept(v) != v for f, v in r["body"].items() if f not in ("locationName", "assetName"))
        return {"records": seen, "matched": seen - len(bad), "differences": bad, "with_web_codes": coded, "at": _now()}

    def check(self, project):
        """Work out again, from the customer's data, what Atlas should hold, and compare it with what it holds. Changes nothing."""
        p = self.d.project(project)
        _, rows, left = self._clean(p)
        account, began = self.client.account(), time.time()
        r = self._compare(p, account, rows, self.client)
        if not r["differences"]:
            self.con.execute("DELETE FROM sent_late WHERE project_id=? AND at<=?", (p["id"], began))
        stale = [{"kind": k, "id": x} for k in KINDS[1:] for x in sorted(self._mine(p, account, k).keys() - {y["id"] for y in rows[k]})]
        return {"project": p["name"], "address": self.client.where, "account": account, "ok": not r["differences"] and not left and not stale, **r, "left_out": left, "no_longer_in_your_files": stale}
