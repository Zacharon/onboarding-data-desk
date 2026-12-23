"""A small vendor API to load into, written for this project. It is not a real product.

It behaves the way the awkward ones do. An external ID is not unique, so sending
a create twice makes two records unless the Idempotency-Key is the same. Each
record in a batch succeeds or fails alone. Faults can be switched on by name.

  POST /v1/{entity}/batch    up to 100 creates, updates and deletes; needs an Idempotency-Key
  POST /v1/{entity}/lookup   records with these external IDs
  GET  /v1/{entity}?limit=&after=   every record, one page at a time
"""
import hmac
import json
import random
import sqlite3
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socketserver import TCPServer
from urllib.parse import parse_qs, urlsplit

ENTITIES = {"equipment": None, "work_orders": "asset_tag"}  # the field that must name an existing equipment record
COSTS = ("purchase_cost", "total_cost")
BATCH, PAGE = 100, 200
FAULTS = ("rate_limit", "error_before_commit", "error_after_commit", "timeout_before_commit", "timeout_after_commit", "late_commit",
          "drop_before_commit", "drop_after_commit", "partial", "silent_drop", "silent_change")
READ_FAULTS = ("rate_limit", "error_before_commit", "timeout_before_commit", "drop_before_commit")


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self):
        TCPServer.server_bind(self)  # the usual one also looks up this computer's name, which can take a second
        self.server_name, self.server_port = self.server_address[:2]

    def handle_error(self, request, client_address):
        if not isinstance(sys.exc_info()[1], ConnectionError):  # a caller that died mid-request is expected here
            super().handle_error(request, client_address)


class Store:
    def __init__(self, path):
        self.con = sqlite3.connect(path, timeout=30, isolation_level=None, check_same_thread=False)
        self.lock = threading.Lock()
        self.con.executescript("""
        PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;
        CREATE TABLE IF NOT EXISTS records(id INTEGER PRIMARY KEY AUTOINCREMENT, entity TEXT, external_id TEXT, source TEXT,
          version INTEGER, ref TEXT, fields TEXT);
        CREATE INDEX IF NOT EXISTS by_external ON records(entity,external_id);
        CREATE INDEX IF NOT EXISTS by_ref ON records(ref);
        CREATE TABLE IF NOT EXISTS answers(key TEXT PRIMARY KEY, request TEXT, answer TEXT);
        """)

    def rows(self, entity, where="1", args=()):
        with self.lock:
            got = self.con.execute(f"SELECT id,external_id,source,version,fields FROM records WHERE entity=? AND {where}", (entity, *args)).fetchall()  # noqa: S608 (where is only ever text from this file or a test)
        return [dict(id=str(i), external_id=x, source=s, version=v, fields=json.loads(f)) for i, x, s, v, f in got]

    def add(self, entity, external_id, fields, source="someone else"):
        """Put a record in directly, as another user of the vendor's product would."""
        ref = fields.get(ENTITIES[entity]) if ENTITIES[entity] else None
        with self.lock:
            return str(self.con.execute("INSERT INTO records(entity,external_id,source,version,ref,fields) VALUES(?,?,?,1,?,?)",
                                        (entity, external_id, source, ref, json.dumps(fields))).lastrowid)

    def change(self, rec_id, **fields):
        with self.lock:
            old = json.loads(self.con.execute("SELECT fields FROM records WHERE id=?", (rec_id,)).fetchone()[0])
            self.con.execute("UPDATE records SET fields=?,version=version+1 WHERE id=?", (json.dumps({**old, **fields}), rec_id))

    def remove(self, rec_id):
        with self.lock:
            self.con.execute("DELETE FROM records WHERE id=?", (rec_id,))


class StandIn:
    def __init__(self, db, token, port=0, rate=None, faults=None, seed=0, hang=30.0, max_cost=None):
        self.store, self.token, self.rate, self.faults = Store(db), token, rate, faults or {}
        self.random, self.hang, self.max_cost = random.Random(seed), hang, max_cost
        self.next, self.next_read = [], []  # faults to use up first, in order; None means behave
        self.retry_after, self.expired, self.page = 1, False, PAGE
        self.seen, self.tokens, self.stamp, self.lock = [], float(rate or 0), time.monotonic(), threading.Lock()
        api = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            disable_nagle_algorithm = True
            wbufsize = -1

            def do_GET(self):
                api.answer(self, None)

            def do_POST(self):
                api.answer(self, self.rfile.read(int(self.headers.get("Content-Length") or 0)))

            def log_message(self, *_):
                pass
        self.server = Server(("127.0.0.1", port), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def allowed(self):
        if not self.rate:
            return True
        with self.lock:
            now = time.monotonic()
            self.tokens = min(self.rate, self.tokens + (now - self.stamp) * self.rate)
            self.stamp = now
            if self.tokens < 1:
                return False
            self.tokens -= 1
            return True

    def fault(self, write):
        with self.lock:
            queue = self.next if write else self.next_read
            if queue:
                return queue.pop(0)
            roll = self.random.random()
            for name, chance in self.faults.items():
                if write or name in READ_FAULTS:
                    roll -= chance
                    if roll < 0:
                        return name
        return None

    def answer(self, h, body):
        def reply(code, obj, **headers):
            data = json.dumps(obj).encode()
            h.send_response(code)
            for k, v in {"Content-Type": "application/json", "Content-Length": str(len(data)), **headers}.items():
                h.send_header(k.replace("_", "-"), v)
            h.end_headers()
            h.wfile.write(data)
            h.wfile.flush()

        def problem(code, name, text, **headers):
            reply(code, {"error": {"code": name, "message": text}}, **headers)

        def hang_up(wait=0.0):
            time.sleep(wait)
            h.close_connection = True
        url = urlsplit(h.path)
        parts = [x for x in url.path.split("/") if x]
        write = parts[2:] == ["batch"]
        given = (h.headers.get("Authorization") or "").removeprefix("Bearer ")
        try:
            if self.expired or not hmac.compare_digest(given.encode(), self.token.encode()):
                self.seen.append(("auth", None))
                # Some vendors echo the token back, so the client has to be ready for it.
                return problem(401, "token_expired", f"The token {given} has expired")
            if len(parts) < 2 or parts[0] != "v1" or parts[1] not in ENTITIES:
                return problem(404, "not_found", "No such address")
            fault = self.fault(write)
            self.seen.append((parts[-1] if len(parts) == 3 else "page", fault))
            if fault == "rate_limit" or not self.allowed():
                return problem(429, "rate_limited", "Too many requests", Retry_After=str(self.retry_after))
            if fault == "error_before_commit":
                return problem(500, "internal", "Something broke")
            if fault == "drop_before_commit":
                return hang_up()
            if fault == "timeout_before_commit":
                return hang_up(self.hang)
            if not write:
                return reply(200, self.read(parts, parse_qs(url.query), body))
            if fault == "late_commit":  # the caller gives up first, then the write lands
                time.sleep(self.hang)
            code, out = self.batch(parts[1], h.headers.get("Idempotency-Key"), json.loads(body), fault)
            if fault == "error_after_commit":
                return problem(500, "internal", "Something broke")
            if fault in ("drop_after_commit", "timeout_after_commit", "late_commit"):
                return hang_up(self.hang if fault == "timeout_after_commit" else 0)
            reply(code, out)
        except (ConnectionError, TimeoutError):
            h.close_connection = True

    def read(self, parts, q, body):
        if parts[2:] == ["lookup"]:
            ids = json.loads(body)["external_ids"][:BATCH]
            return {"records": self.store.rows(parts[1], f"external_id IN ({','.join('?' * len(ids))}) ORDER BY id", ids)}
        n = min(int(q.get("limit", [self.page])[0]), self.page)
        rows = self.store.rows(parts[1], "id>? ORDER BY id LIMIT ?", (int(q.get("after", ["0"])[0]), n + 1))
        return {"records": rows[:n], "next": rows[n - 1]["id"] if len(rows) > n else None}

    def batch(self, entity, key, body, fault):
        ops = body.get("operations")
        if not key or not isinstance(ops, list) or not 0 < len(ops) <= BATCH:
            return 400, {"error": {"code": "bad_request", "message": f"Send 1 to {BATCH} operations and an Idempotency-Key"}}
        request, c = json.dumps([entity, body], sort_keys=True), self.store.con
        with self.store.lock:
            c.execute("BEGIN IMMEDIATE")
            try:
                old = c.execute("SELECT request,answer FROM answers WHERE key=?", (key,)).fetchone()
                if old:
                    c.execute("COMMIT")
                    return (200, json.loads(old[1])) if old[0] == request else (422, {"error": {"code": "key_reused", "message": "That key was used for a different request"}})
                stop = max(1, len(ops) // 2) if fault == "partial" else len(ops)
                out = {"results": [{"external_id": op.get("external_id"), **(self.one(entity, op, fault if i == 0 else None) if i < stop else {"status": "not_processed"})}
                                   for i, op in enumerate(ops)]}
                c.execute("INSERT INTO answers VALUES(?,?,?)", (key, request, json.dumps(out)))
                c.execute("COMMIT")
                return 200, out
            except BaseException:
                c.execute("ROLLBACK")
                raise

    def one(self, entity, op, fault):
        def no(code, text, field=None):
            return {"status": "error", "error": {"code": code, "message": text, "field": field}}
        c, kind, fields, ref = self.store.con, op.get("op"), op.get("fields") or {}, ENTITIES[entity]
        if kind != "create":
            now = c.execute("SELECT version,external_id FROM records WHERE id=? AND entity=?", (op.get("id"), entity)).fetchone()
            if now is None or now[0] != op.get("version"):
                return {"status": "conflict"}
            if kind == "delete":
                if (entity == "equipment" and c.execute("SELECT 1 FROM records WHERE ref=? LIMIT 1", (now[1],)).fetchone()
                        and c.execute("SELECT COUNT(*) FROM records WHERE entity=? AND external_id=?", (entity, now[1])).fetchone()[0] == 1):
                    return no("in_use", "Work orders still point to this record")
                if fault != "silent_drop":
                    c.execute("DELETE FROM records WHERE id=?", (op["id"],))
                return {"status": "deleted", "id": op["id"]}
        for f in COSTS:
            if self.max_cost is not None and fields.get(f) and float(fields[f]) > self.max_cost:
                return no("over_limit", f"{f} can't be more than {self.max_cost:g}", f)
        if ref and fields.get(ref) and not c.execute("SELECT 1 FROM records WHERE entity='equipment' AND external_id=? LIMIT 1", (fields[ref],)).fetchone():
            return no("unknown_equipment", "No equipment has this tag", ref)
        if fault == "silent_change":
            fields = {**fields, "description": (fields.get("description") or "")[:3]}
        args = (fields.get(ref) if ref else None, json.dumps(fields))
        if kind == "update":
            c.execute("UPDATE records SET source=?,ref=?,fields=?,version=version+1 WHERE id=?", (op.get("source"), *args, op["id"]))
            return {"status": "updated", "id": op["id"], "version": op["version"] + 1}
        new = c.execute("INSERT INTO records(entity,external_id,source,version,ref,fields) VALUES(?,?,?,1,?,?)",
                        (entity, op["external_id"], op.get("source"), *args)).lastrowid
        if fault == "silent_drop":
            c.execute("DELETE FROM records WHERE id=?", (new,))
        return {"status": "created", "id": str(new), "version": 1}
