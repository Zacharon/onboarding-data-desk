"""Load into a system that is reached over HTTP. Same methods as Target.

A request can be lost after the vendor saved it, and a worker can die at any
line. So each write is saved in a local outbox, with its idempotency key, before
it is sent. It stays there until the vendor gives a definite answer, and whoever
takes over sends the same bytes with the same key. docs/DESIGN.md says why that
is enough, and where it isn't.
"""
import http.client
import json
import random
import re
import sqlite3
import ssl
import time
import uuid
from contextlib import suppress
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import quote, urlsplit

from .target import StaleWrite, Stopped, Unavailable, differing

BATCH = 100
TRIES = 6  # failures of one request before the job goes back to the queue
PATIENCE = 300  # seconds one request may spend waiting, rate limits included
KEY_LIFE = 12 * 3600  # assume the vendor forgets idempotency keys after this long
LATE = 3600  # assume a request that has not landed this long after it was sent never will
DAY = 24 * 3600
WORDS = ("created", "updated", "deleted", "conflict", "not_processed",
         "token_expired", "not_found", "rate_limited", "internal", "bad_request", "key_reused", "in_use", "over_limit", "unknown_equipment")
SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS about(name TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS fences(project_id INTEGER, chunk TEXT, token INTEGER, PRIMARY KEY(project_id,chunk));
CREATE TABLE IF NOT EXISTS outbox(key TEXT PRIMARY KEY, project_id INTEGER, chunk TEXT, entity TEXT, body TEXT, at REAL,
  unknown REAL NOT NULL DEFAULT 0);  -- when a try was last sent whose result isn't known, or 0
CREATE TABLE IF NOT EXISTS ledger(project_id INTEGER, entity TEXT, key TEXT, vendor_id TEXT, chunk TEXT, stale INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(project_id,entity,key,vendor_id));
CREATE TABLE IF NOT EXISTS requests(id INTEGER PRIMARY KEY, project_id INTEGER, run TEXT, outcome TEXT, try INTEGER, ms INTEGER, wait REAL);
CREATE INDEX IF NOT EXISTS requests_by_run ON requests(project_id,run);
"""


class RefusedRequest(Stopped):
    """A whole request was turned down. `definite` means the vendor itself said so, so nothing in it was carried out."""

    def __init__(self, message, definite):
        super().__init__(message)
        self.definite = definite


class TooBig(RefusedRequest):
    """The body was too large. Often a proxy says so, not the vendor. The same records may fit in smaller requests."""
    landed = False  # whether an earlier try of the same request did get through


class AlreadyDone(StaleWrite):
    """Another worker already finished the request this one was about to send."""


class InUse(Stopped):
    """Records that can't be deleted because others point to them."""


class HttpTarget:
    remote, run, recording, tries, patience, sleep = True, None, True, TRIES, PATIENCE, staticmethod(time.sleep)
    batch = BATCH  # records in one request; halved when one is refused as too large
    claim = staticmethod(lambda: None)  # raises when the job this worker is doing now belongs to another

    def __init__(self, folder, url, token="", timeout=30.0):
        self.folder, self.timeout = Path(folder), timeout
        self._token = token.strip()
        # http.client puts a bad header value in its error message, so a bad token must never get that far.
        if re.search(r"[^\x21-\x7e]", self._token):
            raise ValueError("DESK_TARGET_TOKEN has a space, a line break or another character a token can't have")
        path = self.folder / "http_target.db"
        if not path.exists():
            self._parse(url)
        self.con = sqlite3.connect(path, timeout=30, isolation_level=None)
        self.con.row_factory = sqlite3.Row
        self.con.executescript(SCHEMA)
        self.con.executemany("INSERT OR IGNORE INTO about VALUES(?,?)", [("url", url), ("install", uuid.uuid4().hex[:12])])
        about = dict(self.con.execute("SELECT name,value FROM about").fetchall())
        if url and url != about["url"]:
            self.con.close()
            raise ValueError(f"this data folder loads into {about['url']}; use a new folder for another address")
        self.where, self.install, self.http = about["url"], about["install"], None
        self.host, self.base, self.secure = self._parse(self.where)

    @staticmethod
    def _parse(url):
        u = urlsplit(url)
        if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password or u.query or u.fragment:
            raise ValueError("DESK_TARGET_URL must look like https://host/path, with no name, password or query in it")
        if u.scheme == "http" and u.hostname not in ("127.0.0.1", "localhost", "::1"):
            raise ValueError("DESK_TARGET_URL must use https, because the token would cross the network in the open")
        return u.netloc, u.path.rstrip("/"), u.scheme == "https"

    def close(self):
        self._hang_up()
        self.con.close()

    def _hang_up(self):
        if self.http:
            self.http.close()
            self.http = None

    def _current(self, pid, chunk, token):
        seen = self.con.execute("SELECT MAX(token) FROM fences WHERE project_id=? AND (chunk IN (?,'*') OR ?='*')", (pid, chunk, chunk)).fetchone()[0]
        if seen and token < seen:
            raise StaleWrite(f"{chunk}: token {token} is older than {seen}")

    def _tx(self, fn, fence=None):
        """Run fn in one local transaction. With fence=(project, chunk, token), only if no newer worker has been here."""
        c = self.con
        c.execute("BEGIN IMMEDIATE")
        try:
            if fence:
                pid, chunk, token = fence
                self._current(pid, chunk, token)
                c.execute("INSERT INTO fences VALUES(?,?,?) ON CONFLICT DO UPDATE SET token=excluded.token", (pid, chunk, token))
            out = fn()
            c.execute("COMMIT")
            return out
        except BaseException:
            c.execute("ROLLBACK")
            raise

    # ---- one request -----------------------------------------------------------
    def _once(self, path, body, key):
        if self.http is None:
            self.http = (http.client.HTTPSConnection(self.host, timeout=self.timeout, context=ssl.create_default_context()) if self.secure
                         else http.client.HTTPConnection(self.host, timeout=self.timeout))
        headers = {"Authorization": f"Bearer {self._token}", "Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        if key:
            headers["Idempotency-Key"] = key
        self.http.request("GET" if body is None else "POST", self.base + path, body, headers)
        r = self.http.getresponse()
        after = r.headers.get("Retry-After")
        if _outcome(r.status) in ("rate_limited", "server_error"):
            self._hold(after)  # now, because the rest of the answer can take a while and other workers may ask meanwhile
        try:
            raw = r.read()
        except (OSError, http.client.HTTPException):
            if r.status == 200:
                raise
            raw = b""  # the status and the time to wait arrived, and they are what counts
        return r.status, after, raw

    def _hold(self, after):
        """Keep the time the vendor asked for on disk, so that no other worker asks sooner. Returns that time, or 0."""
        asked = _seconds(after)
        until = time.time() + asked if asked else 0
        if until and self.recording:
            self.con.execute("INSERT INTO about VALUES('next_allowed',?) ON CONFLICT DO UPDATE SET value=excluded.value "
                             "WHERE CAST(excluded.value AS REAL)>CAST(value AS REAL)", (repr(until),))
        return until

    def _wait_turn(self, began, waited):
        """Wait until the time the vendor last gave any worker. `waited` is the latest one this request has already waited for."""
        while True:
            row = self.con.execute("SELECT value FROM about WHERE name='next_allowed'").fetchone()
            until = float(row["value"]) if row else 0
            if until <= waited + 0.01:  # a wait given as a date comes out a hair different each time it is worked out
                return waited
            early = until - time.time()
            if early > 0:
                if time.monotonic() - began + early > self.patience:
                    raise _told_to_wait(until)
                self.sleep(early)
            waited = until

    def _call(self, pid, entity, call, path, body=None, key=None, ready=None):
        """Send one request until the answer is definite, and give up only in a way that is safe to resume.

        `ready` runs just before every try and raises if this worker may no longer send. It returns a function
        to call when the answer to that try says that it did nothing.
        """
        if not self._token:
            raise Stopped("DESK_TARGET_TOKEN isn't set where the worker runs. Set it, then load again")
        failures, tries, began, waited = 0, 0, time.monotonic(), 0
        while True:
            waited = self._wait_turn(began, waited)
            did_nothing = ready() if ready else None
            tries, start, status, after, answer = tries + 1, time.monotonic(), None, None, None
            try:
                status, after, raw = self._once(path, body, key)
                outcome = _outcome(status)
                answer = json.loads(raw)
            except TimeoutError:
                outcome = "timeout"
            except (OSError, http.client.HTTPException):
                outcome = "dropped"
            except ValueError:  # an error page from something in between isn't JSON, but its status still counts
                outcome = _outcome(status) if status else "unreadable"
            if outcome == "ok" and not isinstance(answer, dict):
                outcome = "unreadable"
            ms = round((time.monotonic() - start) * 1000)
            if outcome != "ok":
                self._hang_up()
            refused = outcome in ("rate_limited", "token_refused", "refused") and status >= 400
            # Any other page that isn't JSON may come from something in between that did pass the request on.
            if refused and did_nothing and (isinstance(answer, dict) or status in (401, 403, 413, 429)):
                did_nothing()
            wait, asked, until, final = 0.0, _seconds(after), 0, outcome in ("ok", "token_refused", "refused")
            if not final:
                until = self._hold(after)
                failures += outcome != "rate_limited"
                wait = min(8, 0.25 * 2 ** min(tries, 6)) * random.uniform(0.5, 1)
                wait = max(wait, asked * random.uniform(1, 1.1))
                final = failures >= self.tries or time.monotonic() - began + wait > self.patience
                wait = 0.0 if final else wait
            self._note(pid, entity, call, key, tries, status, outcome, ms, wait, answer)
            if outcome == "ok":
                return answer
            if outcome == "token_refused":
                raise Stopped(f"the new system refused the token (HTTP {status}). Put a working one in DESK_TARGET_TOKEN, restart, then load again")
            if status == 413:
                raise TooBig(f"the new system says even the smallest {call} request is too large (HTTP 413). The connection needs fixing, not the data", refused and isinstance(answer, dict))
            if outcome == "refused":
                raise RefusedRequest(f"the new system refused a whole {call} request (HTTP {status}, {_code(answer)}). The connection needs fixing, not the data", refused and isinstance(answer, dict))
            if final and asked and failures < self.tries:
                raise _told_to_wait(until)
            if final:
                raise Unavailable(f"the new system isn't answering properly (last result: {outcome.replace('_', ' ')}, {tries} tries)", until)
            self.sleep(wait)
            waited = max(waited, until)

    def _note(self, pid, entity, call, key, tries, status, outcome, ms, wait, answer):
        """Record the request. Counts and codes only: no IDs from the file, no cell values, no token. A dry run records nothing."""
        if not self.recording:
            return
        self.con.execute("INSERT INTO requests(project_id,run,outcome,try,ms,wait) VALUES(?,?,?,?,?,?)", (pid, self.run, outcome, tries, ms, wait))
        line = {"at": datetime.now(UTC).isoformat(timespec="milliseconds"), "project": pid, "run": self.run, "call": call, "entity": entity,
                "key": key, "try": tries, "status": status, "outcome": outcome, "ms": ms, "wait_s": round(wait, 2)}
        if outcome == "ok" and isinstance(answer.get("results"), list):
            for r in answer["results"]:
                what = "rejected:" + _code(r) if r.get("status") == "error" else _word(r.get("status"))
                line[what] = line.get(what, 0) + 1
        elif outcome == "ok":
            line["records"] = len(answer.get("records", []))
        with open(self.folder / "requests.jsonl", "a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(line) + "\n")

    def counts(self, pid, run):
        r = self.con.execute("SELECT COUNT(*) n, SUM(try>1) again, SUM(outcome='rate_limited') limited, SUM(CASE WHEN outcome='rate_limited' THEN wait END) waited "
                             "FROM requests WHERE project_id=? AND run=?", (pid, run)).fetchone()
        return {"requests": r["n"], "retries": r["again"] or 0, "rate_limit_waits": r["limited"] or 0, "rate_limit_seconds": round(r["waited"] or 0, 1)}

    # ---- the outbox --------------------------------------------------------------
    def _send(self, pid, chunk, token, entity, ops):
        fence, r = (pid, chunk, token), {"key": uuid.uuid4().hex, "chunk": chunk, "entity": entity, "body": json.dumps({"operations": ops}, sort_keys=True), "at": time.time()}
        self._tx(lambda: self.con.execute("INSERT INTO outbox(key,project_id,chunk,entity,body,at) VALUES(?,?,?,?,?,?)", (r["key"], pid, chunk, entity, r["body"], r["at"])), fence)
        return self._deliver(fence, r, r["at"])

    def _deliver(self, fence, r, since):
        """Send a saved request and record its answer. Its key can be trusted from `since` until KEY_LIFE later."""
        pid, chunk, entity, key, body = fence[0], r["chunk"], r["entity"], r["key"], r["body"]

        def ready():
            # A worker can be paused for hours between saving a request and sending it, so look again each time.
            self.claim()

            def go():
                row = self.con.execute("SELECT unknown FROM outbox WHERE key=?", (key,)).fetchone()
                if not row:
                    raise AlreadyDone("another worker finished this request")
                now = time.time()
                if now - since > KEY_LIFE:
                    raise Unavailable("a saved request is too old to send as it is. The next try looks up what it did first")
                # Before sending, because a worker that dies in the middle can't write it down afterwards.
                self.con.execute("UPDATE outbox SET unknown=? WHERE key=?", (now, key))
                return row["unknown"], now
            before, now = self._tx(go, fence)
            return lambda: self.con.execute("UPDATE outbox SET unknown=? WHERE key=? AND unknown=?", (before, key, now))
        try:
            results = self._call(pid, entity, "batch", f"/v1/{quote(entity)}/batch", body, key, ready).get("results")
        except TooBig as x:
            x.landed = self._let_go(fence, r)  # the same bytes would be refused for ever
            raise
        except RefusedRequest as x:
            if x.definite:
                with suppress(Unavailable):
                    self._let_go(fence, r)
            raise
        ops = json.loads(body)["operations"]
        if not isinstance(results, list) or len(results) != len(ops):
            raise Stopped("the new system answered with a different number of results than it was sent")

        def go():
            if not self.con.execute("DELETE FROM outbox WHERE key=?", (key,)).rowcount:
                return  # another worker already recorded this answer
            for op, r in zip(ops, results, strict=True):
                if r["status"] in ("created", "updated"):
                    self._own(pid, entity, op["external_id"], r["id"], chunk)
                elif r["status"] == "deleted":
                    self.con.execute("DELETE FROM ledger WHERE project_id=? AND entity=? AND vendor_id=?", (pid, entity, r["id"]))
        self._tx(go)
        return list(zip(ops, results, strict=True))

    def _own(self, pid, entity, key, vendor_id, chunk, stale=0):
        self.con.execute("INSERT INTO ledger VALUES(?,?,?,?,?,?) ON CONFLICT DO UPDATE SET chunk=excluded.chunk,stale=excluded.stale", (pid, entity, key, vendor_id, chunk, stale))

    def _settle(self, pid, chunk, token):
        """Finish what an earlier worker sent and never heard back about. For '*', that is everything in the project.

        Nothing is dropped while its result is unknown: without an answer this raises, and the load or the undo waits.
        """
        fence = (pid, chunk, token)
        for r in self.con.execute("SELECT * FROM outbox WHERE project_id=? AND (chunk IN (?,'*') OR ?='*') ORDER BY at", (pid, chunk, chunk)).fetchall():
            try:
                since = r["at"]
                if time.time() - since > KEY_LIFE:
                    since = time.time()
                    if self._landed(fence, r):
                        continue
                self._deliver(fence, r, since)
            except (AlreadyDone, TooBig):  # too big: the caller looks at what is there and sends the rest in smaller requests
                continue

    def _let_go(self, fence, r):
        """Forget a request that was refused, and say whether an earlier try of it got through.

        An earlier try without an answer may still land. Sending its rows again under a new key would then make copies,
        so until LATE has passed the request stays and this raises.
        """
        row = self.con.execute("SELECT unknown FROM outbox WHERE key=?", (r["key"],)).fetchone()
        unknown = row["unknown"] if row else 0
        may_land = time.time() < unknown + LATE  # before looking, or it could land in between
        if unknown and self._landed(fence, r, whole=may_land):
            return True
        if may_land:
            raise Unavailable("a request got no answer and was then refused, and the first try may still be saved. "
                              f"The rows aren't sent again before {datetime.fromtimestamp(unknown + LATE, UTC):%Y-%m-%d %H:%M} UTC, so that nothing is created twice", unknown + LATE)
        self._tx(lambda: self.con.execute("DELETE FROM outbox WHERE key=?", (r["key"],)), fence)
        return False

    def _landed(self, fence, r, whole=False):
        """Without an answer, look for what the request would have done, and forget it if the vendor has dealt with it.

        A create is over when its record is there. An update or a delete is over when the record has moved on from the
        version it names, because it can't change it any more. If all are over, so is the request. Long after it was
        sent, one created record is enough. With `whole` it isn't, because the vendor may still be busy with the rest.
        """
        ops = json.loads(r["body"])["operations"]
        there = [x for mine, _ in self._lookup(fence[0], r["entity"], sorted({op["external_id"] for op in ops})).values() for x in mine]
        made, version = {op["external_id"]: op["source"] for op in ops if op["op"] == "create"}, {x["id"]: x["version"] for x in there}
        found = [x for x in there if x["source"] == made.get(x["external_id"])]

        created = {x["external_id"] for x in found}

        def over(op):
            if op["op"] == "create":
                return op["external_id"] in created
            return (op["op"] == "delete" or op["id"] in version) and version.get(op["id"]) != op["version"]
        if not all(over(op) for op in ops) and (whole or not found):
            return False

        def go():
            for x in found:
                self._own(fence[0], r["entity"], x["external_id"], x["id"], r["chunk"])
            self.con.execute("DELETE FROM outbox WHERE key=?", (r["key"],))
        self._tx(go, fence)
        return True

    # ---- the same methods as Target ------------------------------------------------
    def _tag(self, pid):
        return f"desk-{self.install}:{pid}:"

    def _lookup(self, pid, entity, keys):
        """{external ID: (this project's records, someone else's)}"""
        out, tag, at = {k: ([], []) for k in keys}, self._tag(pid), 0
        while at < len(keys):
            part = keys[at:at + self.batch]
            try:
                records = self._call(pid, entity, "lookup", f"/v1/{quote(entity)}/lookup", json.dumps({"external_ids": part}))["records"]
            except TooBig as x:
                if len(part) == 1:
                    raise RefusedRequest(str(x), x.definite) from None  # says nothing about the size of a row
                self.batch = len(part) // 2
                continue
            for r in records:
                if r["external_id"] in out:
                    out[r["external_id"]][not (r["source"] or "").startswith(tag)].append(r)
            at += len(part)
        return out

    def put_chunk(self, project_id, chunk, token, rows):
        """Create or update these rows. Old records of this chunk are only marked, and `tidy` removes them last."""
        pid, entity, fence, refused, todo, stuck = project_id, chunk.rsplit(":", 1)[0], (project_id, chunk, token), {}, rows, 0
        self._tx(lambda: None, fence)
        self._settle(pid, chunk, token)
        while todo:
            found, ops, by_key, again = self._lookup(pid, entity, [r["key"] for r in todo]), [], {r["key"]: r for r in todo}, []
            own = []
            for r in todo:
                mine, others = found[r["key"]]
                source = f"{self._tag(pid)}{r['file_id']}:{r['row_no']}"
                own += [(pid, entity, r["key"], spare["id"], chunk, 1) for spare in mine[1:]]
                if others and not mine:
                    refused[r["row_no"]] = (None, "already_there", "the new system already has a record with this ID that this load didn't create, so it was left alone")
                elif not mine:
                    ops.append({"op": "create", "external_id": r["key"], "source": source, "fields": r["data"]})
                elif mine[0]["source"] != source or differing(r["data"], mine[0]["fields"]):
                    ops.append({"op": "update", "id": mine[0]["id"], "version": mine[0]["version"], "external_id": r["key"], "source": source, "fields": r["data"]})
                else:
                    own.append((pid, entity, r["key"], mine[0]["id"], chunk))
            if own:
                self._tx(lambda: [self._own(*x) for x in own], fence)
            at, shrunk = 0, False
            while at < len(ops):
                part, done = ops[at:at + self.batch], []
                try:
                    done = self._send(pid, chunk, token, entity, part)
                except TooBig as x:
                    if len(part) > 1:  # look again before sending the rest, in case some of this did get through
                        self.batch, shrunk = len(part) // 2, True
                        again += [by_key[op["external_id"]] for op in ops[at:]]
                        break
                    r = by_key[part[0]["external_id"]]
                    if x.landed:
                        again.append(r)
                    else:
                        refused[r["row_no"]] = (None, "too_big", "the new system says this row is too large to accept")
                at += len(part)
                for op, res in done:
                    r = by_key[op["external_id"]]
                    if res["status"] == "error":
                        x = res.get("error") or {}
                        refused[r["row_no"]] = (next((k for k in r["data"] if k == x.get("field")), None), "vendor_rejected", f"the new system refused this row: {self._clean(x.get('message')) or 'it gave no reason'}")
                    elif res["status"] not in ("created", "updated"):  # not processed, or changed since we looked
                        again.append(r)
            stuck = stuck + 1 if len(again) == len(todo) and not shrunk else 0
            if stuck == 5:
                raise Unavailable("the new system kept leaving the same rows unprocessed")
            todo = again
        keep = {r["key"] for r in rows if r["row_no"] not in refused}

        def mark():
            for i in self._unwanted(pid, entity, keep, chunk):
                self.con.execute("UPDATE ledger SET stale=1 WHERE project_id=? AND entity=? AND vendor_id=?", (pid, entity, i))
        self._tx(mark, fence)
        return refused

    def _unwanted(self, pid, entity, keep, chunk=None):
        """Vendor IDs of records this project made whose own ID isn't kept any more. Repair and the dry run both use this."""
        return {r["vendor_id"] for r in self.con.execute("SELECT key,vendor_id FROM ledger WHERE project_id=? AND entity=? AND (chunk=? OR ? IS NULL)", (pid, entity, chunk, chunk))
                if r["key"] not in keep}

    def removals(self, project_id, entity, keep, stored):
        """Which of the stored records a load that keeps these IDs would remove: the unwanted ones, and spare copies."""
        old, seen, out = self._unwanted(project_id, entity, keep), set(), []
        for r in stored:
            if r["id"] in old or r["key"] in keep and r["key"] in seen:
                out.append(r)
            seen.add(r["key"])
        return out

    def _clean(self, text):
        """A vendor's words, for the page. Some vendors repeat the token back."""
        text = " ".join(str(text or "").split())
        return (text.replace(self._token, "[token]") if self._token else text)[:300].rstrip(".")

    def tidy(self, project_id, token, order):
        """Delete records no longer wanted, last kind first, because work orders point to equipment."""
        pid, removed = project_id, 0
        self._tx(lambda: None, (pid, "*", token))
        self._settle(pid, "*", token)
        for entity in reversed(order):
            everything = None
            while True:
                old = {r["vendor_id"]: r["key"] for r in self.con.execute(
                    "SELECT key,vendor_id FROM ledger WHERE project_id=? AND entity=? AND stale=1 ORDER BY key LIMIT ?", (pid, entity, self.batch))}
                if not old:
                    break
                there = {r["id"]: r for mine, _ in self._lookup(pid, entity, sorted(set(old.values()))).values() for r in mine}
                if len(there.keys() & old.keys()) < len(old):  # gone, or the vendor changed its external ID: only the pages can tell
                    if everything is None:
                        everything = {r["id"]: {"version": r["version"], "external_id": r["key"]} for r in self.read(pid, entity)[0]}
                    there = {**everything, **there}
                gone = [i for i in old if i not in there]
                self.con.executemany("DELETE FROM ledger WHERE project_id=? AND entity=? AND vendor_id=?", [(pid, entity, i) for i in gone])
                ops = [{"op": "delete", "id": i, "version": there[i]["version"], "external_id": there[i]["external_id"]} for i in old if i in there]
                try:
                    done = self._send(pid, "*", token, entity, ops) if ops else []
                except TooBig as x:
                    if len(ops) == 1 and not x.landed:
                        raise
                    self.batch, everything = max(1, len(ops) // 2), None  # an earlier try may have deleted some
                    continue
                n = sum(r["status"] == "deleted" for _, r in done)
                blocked = [r for _, r in done if r["status"] == "error"]
                removed += n
                if n < len(done):
                    everything = None  # something changed since those pages were read
                if blocked and not n:
                    raise InUse(f"{len(blocked)} of the {entity.replace('_', ' ')} records can't be removed ({_code(blocked[0])}). "
                                  "Something this load didn't create may still use them. Sort that out in the new system, then try again")
                if done and not n:
                    raise Unavailable("the new system didn't remove any of the records it was asked to")
        return removed

    def read(self, project_id, entity):
        """Every page of what the vendor holds: this project's records, and the IDs of everyone else's."""
        mine, others, after, tag = [], set(), None, self._tag(project_id)
        while True:
            page = self._call(project_id, entity, "page", f"/v1/{quote(entity)}?limit=200" + (f"&after={quote(after)}" if after else ""))
            for r in page["records"]:
                if (r["source"] or "").startswith(tag):
                    file_id, _, row_no = r["source"][len(tag):].partition(":")
                    mine.append({"project_id": project_id, "entity": entity, "key": r["external_id"], "id": r["id"], "version": r["version"], "data": r["fields"],
                                 "file_id": int(file_id) if file_id.isdecimal() else None, "row_no": int(row_no) if row_no.isdecimal() else None})
                else:
                    others.add(r["external_id"])
            if not page.get("next"):
                return sorted(mine, key=lambda r: r["key"]), others
            if page["next"] == after:
                raise Stopped("the new system keeps returning the same page")
            after = page["next"]

    def records(self, project_id, entity):
        return self.read(project_id, entity)[0]

    def keys(self, project_id, entity):
        """IDs the vendor confirmed. Kept here so that checking a link doesn't mean reading every page again."""
        return {r["key"] for r in self.con.execute("SELECT key FROM ledger WHERE project_id=? AND entity=? AND stale=0", (project_id, entity))}

    def remove_project(self, project_id, token, order=()):
        """Undo: delete every record this project created, then read all pages back to prove it."""
        pid, removed = project_id, 0
        self._tx(lambda: None, (pid, "*", token))
        self._settle(pid, "*", token)  # before marking: this can add records to the ledger
        self._tx(lambda: self.con.execute("UPDATE ledger SET stale=1 WHERE project_id=?", (pid,)), (pid, "*", token))
        for _ in range(3):
            blocked = None
            try:
                removed += self.tidy(pid, token, order)
            except InUse as x:  # perhaps by one of ours that the vendor only said it deleted, so read back first
                blocked = x
            left = [r for entity in order for r in self.read(pid, entity)[0]]
            if not left:
                return removed
            self._tx(lambda: [self._own(pid, r["entity"], r["key"], r["id"], "*", 1) for r in left], (pid, "*", token))
        raise blocked or Unavailable(f"{len(left)} records are still in the new system after they were removed")


def _outcome(status):
    return ("ok" if status == 200 else "rate_limited" if status == 429 else "token_refused" if status in (401, 403)
            else "server_error" if status >= 500 or status in (408, 409, 425) else "refused")


def _told_to_wait(until):
    return Unavailable(f"the new system asked us to wait until {datetime.fromtimestamp(until, UTC):%Y-%m-%d %H:%M} UTC, so nothing is sent before then", until)


def _word(x):
    """A vendor's code as one of the words in WORDS. Its own text never goes in a log or an error: it could be the token."""
    return next((w for w in WORDS if w == x), "other")


def _code(answer):
    x = answer.get("error") if isinstance(answer, dict) else None
    return _word(x.get("code") if isinstance(x, dict) else None)


def _seconds(after):
    """Retry-After is a number of seconds or a date. A day is the most we wait before asking again."""
    try:
        return min(DAY, max(0.0, float(after)))
    except (TypeError, ValueError):
        pass
    try:
        return min(DAY, max(0.0, parsedate_to_datetime(after).timestamp() - time.time()))
    except (TypeError, ValueError, OverflowError):
        return 0.0
