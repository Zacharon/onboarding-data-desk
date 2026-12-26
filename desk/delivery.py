"""Send the clean records to Atlas CMMS: prepare, approve, send, read back.

An approval covers the exact text of every request, the address and the company,
by their SHA-256. The sender works from the stored text and nothing else. It checks
that hash, the approval and the customer's data again before each request.

A request is marked as sent when the connection is open and only the sending is left,
so a worker that was asleep finds out that its turn is over. If the answer is lost, whoever takes
over looks for the records first. Atlas saves a request whole or not at all, so they
are all there or none are. If none are, it waits an hour before it sends them again,
because the first try could still arrive and Atlas would make them twice.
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
LOOKS, PAUSE = 30, 1.0  # how often to look for records that Atlas accepted but doesn't show yet, and the wait in between
SCHEMA = """
CREATE TABLE IF NOT EXISTS deliveries(id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL, body TEXT NOT NULL, digest TEXT NOT NULL, version TEXT NOT NULL,
  made_by TEXT NOT NULL, at TEXT NOT NULL, approved TEXT, approved_by TEXT, approved_at REAL, result TEXT);
CREATE TABLE IF NOT EXISTS delivery_steps(delivery_id INTEGER, step INTEGER, state TEXT NOT NULL, at REAL NOT NULL DEFAULT 0, PRIMARY KEY(delivery_id,step));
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
        self._settle(p, client)
        account = client.account()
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
                elif self._differing(kind, r, now, mine["assets"]):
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
        body = json.dumps({"product": atlas.PRODUCT, "version": atlas.VERSION, "address": client.where, "account": account, "project": p["name"], "pack": p["pack"],
                           "requests": requests, "left_out": left, "already_right": same, "location_ids": used, "no_longer_in_your_files": stale,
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
    def _differing(kind, r, now, assets):
        """Fields that need sending again. The link of a work order is judged by the asset it leads to, whose name may be about to change."""
        fields = [f for f in atlas.differing(kind, r["body"], now, new=False) if f != "assetName"]
        want = assets.get(r["asset"], "not there yet") if r.get("asset") else None
        return fields + ["assetName"] * (atlas.dig(now, "asset.id") != want and kind == "work-orders")

    def _settle(self, p, client):
        """Find out what an unanswered request did before anything new is worked out."""
        row = self._last(p)
        for n, state, at in self._steps(row) if row else []:
            if state == "sent":
                plan = json.loads(row["body"])
                if plan["address"] != client.where:
                    raise Refused(f"a request to {plan['address']} has no answer yet; set DESK_ATLAS_URL back to it and finish that first")
                sides = self._sides(client, plan["requests"][n])
                if all(sides.values()):
                    self._landed(p, row, plan, n, client)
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
        return {"digest": row["digest"], "state": state, "current": self.d._version(p) == row["version"], "plan": plan, "approved_by": row["approved_by"],
                "requests_done": sum(steps.get(n) == "done" for n in range(len(plan["requests"]))), "error": job["error"] if job and state in ("stopped", "being sent") else None,
                "retry_at": job["run_after"] if job and state == "being sent" else 0, "result": json.loads(row["result"]) if row["result"] else None}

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
        """The customer's data must still be what the plan was made from."""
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
            client = self.client
        except (Refused, ValueError) as x:
            raise Stopped(str(x)) from None
        plan = json.loads(row["body"])
        if client.where != plan["address"]:
            raise Stopped(f"the approval is for {plan['address']}, and DESK_ATLAS_URL now names another address")
        if client.account() != plan["account"]:
            raise Stopped("the approval is for another account in Atlas than the one this key belongs to")
        for n in range(len(plan["requests"])):
            self._step(job, p, row, plan, n, client)
        result = self._read_back(p, plan, client)
        before_finish()

        def write():
            self.con.execute("UPDATE deliveries SET result=? WHERE id=?", (json.dumps(result), row["id"]))
            self.con.execute("INSERT INTO log(at,project_id,actor,action,detail) VALUES(?,?,?,'sent a delivery',?)",
                             (_now(), p["id"], f"person:{row['approved_by']}", f"{row['digest'][:16]}: {result['matched']} of {result['records']} records read back as approved"))
        jobs.finish(self.con, job, write)

    def _step(self, job, p, row, plan, n, client):
        request = plan["requests"][n]
        state, at = next(((s, a) for k, s, a in self._steps(row) if k == n), ("waiting", 0))
        if state == "done":
            return
        sides = self._sides(client, request)
        if state == "waiting" and any(sides.values()):
            names = ", ".join(str(k) for k, v in sides.items() if v)[:200]
            raise Stopped(f"Atlas changed after this was prepared ({names}). Prepare it again and approve the new content")
        if state == "sent":
            if all(sides.values()):
                return self._landed(p, row, plan, n, client)
            if any(sides.values()):
                raise Stopped("only part of one request is in Atlas, which it shouldn't do. Look at those records there before anything else is sent")
            if time.time() < at + LATE:
                raise self._wait(at)
        self._same_places(plan, request, client)
        marked = []

        def mark():
            jobs.check(self.con, job)
            self._allowed(p, row["id"])
            now = time.time()
            self.con.execute("INSERT INTO delivery_steps VALUES(?,?,'sent',?) ON CONFLICT DO UPDATE SET state='sent',at=excluded.at", (row["id"], n, now))
            return now
        known, said = client.send(request["path"], request["text"], lambda: marked.append(self.d._tx(mark)))
        if known == "unsent":
            raise Unavailable("Atlas couldn't be reached, so nothing was sent")
        now = marked[0]
        if known == "no":
            self.con.execute("UPDATE delivery_steps SET state=?,at=? WHERE delivery_id=? AND step=? AND at=?", (state, at, row["id"], n, now))
            if "HTTP 429" in said:
                raise Unavailable("Atlas says there were too many requests", time.time() + 60)
            raise Stopped(f"Atlas refused the {TITLES[request['kind']].lower()} ({said}). Nothing in that request was saved")
        for look in range(LOOKS if known == "yes" else 3):
            if look:
                client.sleep(PAUSE)
            if all(self._sides(client, request).values()):
                return self._landed(p, row, plan, n, client)
        if known == "yes":
            raise Stopped(f"Atlas accepted the {TITLES[request['kind']].lower()} but they aren't there. When an import fails, Atlas {atlas.VERSION} says so only in its own server log, "
                          f"under {request['path'].split('=')[1]}. A copy without a license takes no more imports, not even corrections, once it has 10 locations, 50 assets or 30 open work orders. Fix the cause, then approve again after {_until(now + LATE)}")
        raise self._wait(now)

    def _same_places(self, plan, request, client):
        """Atlas looks a location up by its name. So the name must still lead to one location only, and to the one that was approved."""
        names = {html.unescape(b["locationName"]) for b in json.loads(request["text"]) if b.get("locationName")}
        there = client.places() if names else {}
        for name in sorted(names):
            now = [r["id"] for r in there.get(name.casefold(), [])]
            if len(now) != 1 or now[0] != plan["location_ids"].get(name, now[0]):
                raise Stopped(f"the name {name} doesn't lead to the location in Atlas that it did when this was prepared. Look at the locations there, then prepare it again")

    @staticmethod
    def _wait(at):
        return Unavailable(f"a request got no answer and its records aren't in Atlas. It could still arrive, so it isn't sent again before {_until(at + LATE)}", at + LATE)

    def _sides(self, client, request):
        """{ID: whether Atlas shows this record the way it is after the request, and not the way it was before}"""
        kind, pairs, out = request["kind"], list(zip(json.loads(request["text"]), request["items"], strict=True)), {}
        key = atlas.KEY[kind]
        there = client.by_key(kind, [b[key] for b, i in pairs if "was" not in i])
        ids = [i["was_id"] for _, i in pairs if "was" in i]
        old = {r["id"]: r for r in client.find(kind, "id", ids)} if ids else {}
        for b, i in pairs:
            if "was" not in i:
                out[i["id"]] = bool(there[b[key]])
            else:  # a record that is gone isn't the way it was, either
                now = old.get(i["was_id"])
                out[i["id"]] = now is None or atlas.touched(i["was"], atlas.shown(kind, now))
        return out

    def _landed(self, p, row, plan, n, client):
        """Note the IDs Atlas gave, so that a later correction changes these records and makes no new ones."""
        request = plan["requests"][n]
        kind, key, bodies = request["kind"], atlas.KEY[request["kind"]], json.loads(request["text"])
        found = client.by_key(kind, [b[key] for b in bodies]) if kind != "locations" else {}

        def go():
            for b, i in zip(bodies, request["items"], strict=True):
                for r in found.get(b[key], [])[:1]:
                    self.con.execute("INSERT INTO delivered VALUES(?,?,?,?,?,?) ON CONFLICT DO UPDATE SET atlas_id=excluded.atlas_id",
                                     (p["id"], plan["address"], str(plan["account"]["company"]), kind, i["id"], i.get("was_id", r["id"])))
            self.con.execute("INSERT INTO delivery_steps VALUES(?,?,'done',?) ON CONFLICT DO UPDATE SET state='done',at=excluded.at", (row["id"], n, time.time()))
        self.d._tx(go)

    # ---- read back --------------------------------------------------------------------
    def _read_back(self, p, plan, client):
        """Read every record of an approved plan from Atlas and compare each field with the approved text."""
        rows = {k: [] for k in KINDS}
        for request in plan["requests"]:
            rows[request["kind"]] += [{"id": i["id"], "body": b, "asset": i["asset"], "new": "was" not in i} for b, i in zip(json.loads(request["text"]), request["items"], strict=True)]
        return self._compare(p, plan["account"], rows, client, plan["location_ids"])

    def _compare(self, p, account, rows, client, places=None):
        """`places` is {name: ID in Atlas} for the locations a person approved. Without it, each name has to lead to one location."""
        bad, seen, coded, ids = [], 0, 0, {}
        spot = {name: there[0]["id"] for name, there in client.places().items() if len(there) == 1} | {name.casefold(): i for name, i in (places or {}).items()}
        for kind in KINDS:
            ids[kind], key = self._mine(p, account, kind), atlas.KEY[kind]
            found = client.by_key(kind, [r["body"][key] for r in rows[kind]])
            for r in rows[kind]:
                seen += 1
                hits = found[r["body"][key]]
                if len(hits) != 1:
                    bad.append({"kind": kind, "id": r["id"], "what": "twice" if hits else "missing", "fields": []})
                    continue
                fields = [] if kind == "locations" and not r.get("new") else atlas.differing(kind, r["body"], hits[0], r.get("new", False))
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
        account = self.client.account()
        r = self._compare(p, account, rows, self.client)
        stale = [{"kind": k, "id": x} for k in KINDS[1:] for x in sorted(self._mine(p, account, k).keys() - {y["id"] for y in rows[k]})]
        return {"project": p["name"], "address": self.client.where, "account": account, "ok": not r["differences"] and not left and not stale, **r, "left_out": left, "no_longer_in_your_files": stale}
