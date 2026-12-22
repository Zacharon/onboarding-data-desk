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
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import quote, urlsplit

from .target import StaleWrite, Stopped, Unavailable

BATCH = 100
TRIES = 6  # failures of one request before the job goes back to the queue
PATIENCE = 300  # seconds one request may spend waiting, rate limits included
KEY_LIFE = 12 * 3600  # assume the vendor forgets idempotency keys after this long
SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS about(name TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS fences(project_id INTEGER, chunk TEXT, token INTEGER, PRIMARY KEY(project_id,chunk));
CREATE TABLE IF NOT EXISTS outbox(key TEXT PRIMARY KEY, project_id INTEGER, chunk TEXT, entity TEXT, body TEXT, at REAL);
CREATE TABLE IF NOT EXISTS ledger(project_id INTEGER, entity TEXT, key TEXT, vendor_id TEXT, chunk TEXT, stale INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(project_id,entity,key,vendor_id));
CREATE TABLE IF NOT EXISTS requests(id INTEGER PRIMARY KEY, project_id INTEGER, run TEXT, outcome TEXT, try INTEGER, ms INTEGER, wait REAL);
CREATE INDEX IF NOT EXISTS requests_by_run ON requests(project_id,run);
"""


class RefusedRequest(Stopped):
    """The vendor turned a whole request down, so nothing in it was carried out."""


class InUse(Stopped):
    """Records that can't be deleted because others point to them."""


class HttpTarget:
    remote, run, tries, patience, sleep = True, None, TRIES, PATIENCE, staticmethod(time.sleep)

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

    def _tx(self, fn, fence=None):
        """Run fn in one local transaction. With fence=(project, chunk, token), only if no newer worker has been here."""
        c = self.con
        c.execute("BEGIN IMMEDIATE")
        try:
            if fence:
                pid, chunk, token = fence
                seen = c.execute("SELECT MAX(token) FROM fences WHERE project_id=? AND (chunk IN (?,'*') OR ?='*')", (pid, chunk, chunk)).fetchone()[0]
                if seen and token < seen:
                    raise StaleWrite(f"{chunk}: token {token} is older than {seen}")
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
        return r.status, r.headers.get("Retry-After"), r.read()

    def _call(self, pid, entity, call, path, body=None, key=None):
        """Send one request until the answer is definite, and give up only in a way that is safe to resume."""
        if not self._token:
            raise Stopped("DESK_TARGET_TOKEN isn't set where the worker runs. Set it, then load again")
        failures, tries, began = 0, 0, time.monotonic()
        while True:
            tries, start, status, after, answer = tries + 1, time.monotonic(), None, None, None
            try:
                status, after, raw = self._once(path, body, key)
                answer = json.loads(raw)
                outcome = ("ok" if status == 200 else "rate_limited" if status == 429 else "token_refused" if status in (401, 403)
                           else "server_error" if status >= 500 or status in (408, 409, 425) else "refused")
            except TimeoutError:
                outcome = "timeout"
            except (OSError, http.client.HTTPException):
                outcome = "dropped"
            except ValueError:  # an error page from something in between isn't JSON
                outcome = {429: "rate_limited", 401: "token_refused", 403: "token_refused"}.get(status, "unreadable")
            ms = round((time.monotonic() - start) * 1000)
            if outcome != "ok":
                self._hang_up()
            wait, final = 0.0, outcome in ("ok", "token_refused", "refused")
            if not final:
                failures += outcome != "rate_limited"
                wait = min(8, 0.25 * 2 ** min(tries, 6)) * random.uniform(0.5, 1)
                if outcome == "rate_limited":
                    wait = max(wait, _seconds(after) * random.uniform(1, 1.1))
                final = failures >= self.tries or time.monotonic() - began + wait > self.patience
                wait = 0.0 if final else wait
            self._note(pid, entity, call, key, tries, status, outcome, ms, wait, answer)
            if outcome == "ok":
                return answer
            if outcome == "token_refused":
                raise Stopped(f"the new system refused the token (HTTP {status}). Put a working one in DESK_TARGET_TOKEN, restart, then load again")
            if outcome == "refused":
                raise RefusedRequest(f"the new system refused a whole {call} request (HTTP {status}, {_code(answer)}). The connection needs fixing, not the data")
            if final:
                raise Unavailable(f"the new system isn't answering properly (last result: {outcome.replace('_', ' ')}, {tries} tries)")
            self.sleep(wait)

    def _note(self, pid, entity, call, key, tries, status, outcome, ms, wait, answer):
        """Record the request. Counts and codes only: no IDs from the file, no cell values, no token."""
        self.con.execute("INSERT INTO requests(project_id,run,outcome,try,ms,wait) VALUES(?,?,?,?,?,?)", (pid, self.run, outcome, tries, ms, wait))
        line = {"at": datetime.now(timezone.utc).isoformat(timespec="milliseconds"), "project": pid, "run": self.run, "call": call, "entity": entity,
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
        key, body = uuid.uuid4().hex, json.dumps({"operations": ops}, sort_keys=True)
        self._tx(lambda: self.con.execute("INSERT INTO outbox VALUES(?,?,?,?,?,?)", (key, pid, chunk, entity, body, time.time())), (pid, chunk, token))
        return self._deliver(pid, chunk, entity, key, body)

    def _deliver(self, pid, chunk, entity, key, body):
        path = f"/v1/{quote(entity)}/batch"
        try:
            results = self._call(pid, entity, "batch", path, body, key).get("results")
        except RefusedRequest:
            self.con.execute("DELETE FROM outbox WHERE key=?", (key,))
            raise
        ops = json.loads(body)["operations"]
        if not isinstance(results, list) or len(results) != len(ops):
            raise Stopped("the new system answered with a different number of results than it was sent")

        def go():
            if not self.con.execute("DELETE FROM outbox WHERE key=?", (key,)).rowcount:
                return  # another worker already recorded this answer
            for op, r in zip(ops, results):
                if r["status"] in ("created", "updated"):
                    self._own(pid, entity, op["external_id"], r["id"], chunk)
                elif r["status"] == "deleted":
                    self.con.execute("DELETE FROM ledger WHERE project_id=? AND entity=? AND vendor_id=?", (pid, entity, r["id"]))
        self._tx(go)
        return list(zip(ops, results))

    def _own(self, pid, entity, key, vendor_id, chunk, stale=0):
        self.con.execute("INSERT INTO ledger VALUES(?,?,?,?,?,?) ON CONFLICT DO UPDATE SET chunk=excluded.chunk,stale=excluded.stale", (pid, entity, key, vendor_id, chunk, stale))

    def _settle(self, pid, chunk="*"):
        """Finish what an earlier worker sent and never heard back about. For '*', that is everything in the project."""
        for r in self.con.execute("SELECT * FROM outbox WHERE project_id=? AND (chunk IN (?,'*') OR ?='*') ORDER BY at", (pid, chunk, chunk)).fetchall():
            if time.time() - r["at"] > KEY_LIFE:
                # Too old to trust the key. Looking each ID up before a create finds whatever did land.
                self.con.execute("DELETE FROM outbox WHERE key=?", (r["key"],))
            else:
                self._deliver(pid, r["chunk"], r["entity"], r["key"], r["body"])

    # ---- the same methods as Target ------------------------------------------------
    def _tag(self, pid):
        return f"desk-{self.install}:{pid}:"

    def _lookup(self, pid, entity, keys):
        """{external ID: (this project's records, someone else's)}"""
        out, tag = {k: ([], []) for k in keys}, self._tag(pid)
        for i in range(0, len(keys), BATCH):
            for r in self._call(pid, entity, "lookup", f"/v1/{quote(entity)}/lookup", json.dumps({"external_ids": keys[i:i + BATCH]}))["records"]:
                if r["external_id"] in out:
                    out[r["external_id"]][not (r["source"] or "").startswith(tag)].append(r)
        return out

    def put_chunk(self, project_id, chunk, token, rows):
        """Create or update these rows. Old records of this chunk are only marked, and `tidy` removes them last."""
        pid, entity, fence, refused, todo, stuck = project_id, chunk.rsplit(":", 1)[0], (project_id, chunk, token), {}, rows, 0
        self._tx(lambda: None, fence)
        self._settle(pid, chunk)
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
                elif mine[0]["source"] != source or _differs(r["data"], mine[0]["fields"]):
                    ops.append({"op": "update", "id": mine[0]["id"], "version": mine[0]["version"], "external_id": r["key"], "source": source, "fields": r["data"]})
                else:
                    own.append((pid, entity, r["key"], mine[0]["id"], chunk))
            if own:
                self._tx(lambda: [self._own(*x) for x in own], fence)
            for i in range(0, len(ops), BATCH):
                for op, res in self._send(pid, chunk, token, entity, ops[i:i + BATCH]):
                    r = by_key[op["external_id"]]
                    if res["status"] == "error":
                        x = res.get("error") or {}
                        refused[r["row_no"]] = (x.get("field"), "vendor_rejected", f"the new system refused this row: {self._clean(x.get('message')) or 'it gave no reason'}")
                    elif res["status"] not in ("created", "updated"):  # not processed, or changed since we looked
                        again.append(r)
            stuck = stuck + 1 if len(again) == len(todo) else 0
            if stuck == 5:
                raise Unavailable("the new system kept leaving the same rows unprocessed")
            todo = again
        keep = {r["key"] for r in rows if r["row_no"] not in refused}

        def mark():
            for r in self.con.execute("SELECT key,vendor_id FROM ledger WHERE project_id=? AND chunk=?", (pid, chunk)).fetchall():
                if r["key"] not in keep:
                    self.con.execute("UPDATE ledger SET stale=1 WHERE project_id=? AND entity=? AND vendor_id=?", (pid, entity, r["vendor_id"]))
        self._tx(mark, fence)
        return refused

    def _clean(self, text):
        """A vendor's words, for the page. Some vendors repeat the token back."""
        text = " ".join(str(text or "").split())
        return (text.replace(self._token, "[token]") if self._token else text)[:300].rstrip(".")

    def tidy(self, project_id, token, order):
        """Delete records no longer wanted, last kind first, because work orders point to equipment."""
        pid, removed = project_id, 0
        self._tx(lambda: None, (pid, "*", token))
        self._settle(pid)
        for entity in reversed(order):
            while True:
                old = {r["vendor_id"]: r["key"] for r in self.con.execute(
                    "SELECT key,vendor_id FROM ledger WHERE project_id=? AND entity=? AND stale=1 ORDER BY key LIMIT ?", (pid, entity, BATCH))}
                if not old:
                    break
                there = {r["id"]: r for mine, _ in self._lookup(pid, entity, sorted(set(old.values()))).values() for r in mine}
                gone = [i for i in old if i not in there]
                self.con.executemany("DELETE FROM ledger WHERE project_id=? AND entity=? AND vendor_id=?", [(pid, entity, i) for i in gone])
                ops = [{"op": "delete", "id": i, "version": there[i]["version"], "external_id": old[i]} for i in old if i in there]
                done = self._send(pid, "*", token, entity, ops) if ops else []
                n = sum(r["status"] == "deleted" for _, r in done)
                blocked = [r for _, r in done if r["status"] == "error"]
                removed += n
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
                    mine.append({"project_id": project_id, "entity": entity, "key": r["external_id"], "id": r["id"], "data": r["fields"],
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
        self._settle(pid)  # before marking: this can add records to the ledger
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


def _differs(want, have):
    return any(have.get(k) != v for k, v in want.items())


def _word(x):
    """Vendor text that goes in a log or an error: a short code, or nothing."""
    return x if isinstance(x, str) and re.fullmatch(r"[a-z_]{1,40}", x) else "other"


def _code(answer):
    x = answer.get("error") if isinstance(answer, dict) else None
    return _word(x.get("code") if isinstance(x, dict) else None)


def _seconds(after):
    """Retry-After is a number of seconds or a date."""
    try:
        return max(0.0, float(after))
    except (TypeError, ValueError):
        pass
    try:
        return max(0.0, parsedate_to_datetime(after).timestamp() - time.time())
    except (TypeError, ValueError):
        return 0.0
