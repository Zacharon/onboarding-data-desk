"""A stub of the few parts of Atlas CMMS 1.9.0 that this app uses. It is not Atlas CMMS.

It was written from the product's source at tag v1.9.0 and corrected after a look at
a running copy. Passing against it shows that this app agrees with that reading, not
that it works with the product. docs/ATLAS.md says what was tried on the real one.

  POST /import/{locations|assets|work-orders}?uuid=   save rows, all or none; the answer is the same either way
  POST /{locations|assets|work-orders}/search         records whose field is one of these values
  GET  /locations/mini                                every location
  GET  /auth/me                                       whose key this is

usage: STANDIN_TOKEN=... python -m standin.atlas --port 8898
"""
import argparse
import copy
import hmac
import html
import json
import os
import re
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlsplit

from .api import Server

FAULTS = ("rate_limit", "refused", "error_before_save", "error_after_save", "drop_before_save", "drop_after_save", "timeout_after_save",
          "late_save", "accepted_not_saved", "saved_later", "changes_text", "changes_cost")
NUMBER = {"locations": "L", "assets": "A", "work-orders": "WO"}
ASSET_STATUS = {"operational": "OPERATIONAL", "down": "DOWN", "modernization": "MODERNIZATION", "standby": "STANDBY",
                "inspection scheduled": "INSPECTION_SCHEDULED", "commissioning": "COMMISSIONING", "emergency shutdown": "EMERGENCY_SHUTDOWN"}
STATUS = {"open": "OPEN", "in progress": "IN_PROGRESS", "in_progress": "IN_PROGRESS", "on hold": "ON_HOLD", "on_hold": "ON_HOLD", "complete": "COMPLETE"}
PRIORITY = {"none": "NONE", "low": "LOW", "medium": "MEDIUM", "high": "HIGH"}
WHO = {"id": 1, "email": "stub@not-atlas.example", "companyId": 1, "stub": "standin/atlas.py, NOT the product"}
SOMEBODY = 2  # the number of a colleague, who works in the same company with another account


def cleaned(text):
    """Take out what looks like web code, and write the remaining signs as codes."""
    if not text:
        return text
    return html.escape(html.unescape(re.sub(r"<[a-zA-Z/!?][^>]*>?", "", text)), quote=False).strip()


def yes(text):
    return str(text).casefold() in ("true", "yes", "oui", "evet")


def now(plus=0):
    return (datetime.now(UTC) + timedelta(seconds=plus)).isoformat().replace("+00:00", "Z")


class AtlasStub:
    def __init__(self, key, port=0, hang=2.0):
        self.key, self.hang, self.rows, self.numbers, self.last_id = key, hang, {k: {} for k in NUMBER}, dict.fromkeys(NUMBER, 0), 0
        self.categories, self.lock, self.next, self.seen, self.who = {}, threading.RLock(), [], [], dict(WHO)
        stub = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            wbufsize = -1

            def do_GET(self):
                stub.answer(self, None)

            def do_POST(self):
                stub.answer(self, self.rfile.read(int(self.headers.get("Content-Length") or 0)))

            def log_message(self, *_):
                pass
        self.server = Server(("127.0.0.1", port), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    # ---- one request -------------------------------------------------------------
    def answer(self, h, body):
        def reply(code, obj=None):
            data = json.dumps(obj).encode() if obj is not None else b""
            h.send_response(code)
            h.send_header("Content-Type", "application/json")
            h.send_header("Content-Length", str(len(data)))
            h.end_headers()
            h.wfile.write(data)
            h.wfile.flush()

        def hang_up(wait=0.0):
            time.sleep(wait)
            h.close_connection = True
        url = urlsplit(h.path)
        path = url.path.strip("/")
        try:
            if not hmac.compare_digest((h.headers.get("x-api-key") or "").encode(), self.key.encode()):
                return reply(401)
            if body is None:
                if path == "auth/me":
                    return reply(200, self.who)
                if path == "locations/mini":
                    return reply(200, [{k: r[k] for k in ("id", "name", "address", "customId", "parentId")} for r in self.all("locations")])
                return reply(404, {"success": False, "message": "Resource not found"})
            kind, _, what = path.partition("/")
            if what == "search" and kind in NUMBER:
                return reply(200, self.search(kind, json.loads(body)))
            if kind != "import" or what not in NUMBER:
                return reply(404, {"success": False, "message": "Resource not found"})
            rows, uuid = json.loads(body), parse_qs(url.query).get("uuid", [""])[0]
            with self.lock:
                fault = self.next.pop(0) if self.next else None
                self.seen.append((what, [dict(r) for r in rows], uuid))
            if fault == "rate_limit":
                return reply(429, {"error": "Rate limit exceeded", "message": "Too many requests. Please try again later."})
            if fault == "refused":
                return reply(403, {"success": False, "message": "Access Denied"})
            if fault == "error_before_save":
                return reply(500, {"success": False, "message": "Something broke"})
            if fault == "drop_before_save":
                return hang_up()
            if fault == "late_save":  # the caller gives up first, then the rows arrive
                time.sleep(self.hang)
                self.save(what, rows, by=self.who["id"])
                return hang_up()
            if fault == "saved_later":
                threading.Timer(self.hang, self.save, (what, rows, None, self.who["id"])).start()
            elif fault != "accepted_not_saved":
                self.save(what, rows, fault, self.who["id"])
            if fault == "error_after_save":
                return reply(500, {"success": False, "message": "Something broke"})
            if fault in ("drop_after_save", "timeout_after_save"):
                return hang_up(self.hang if fault == "timeout_after_save" else 0)
            reply(200, {"success": True, "message": uuid})
        except (ConnectionError, TimeoutError):
            h.close_connection = True

    def all(self, kind):
        """Every record of one kind. A link shows the name its asset or location has now, not the one it had when it was made."""
        with self.lock:
            out = copy.deepcopy([r for _, r in sorted(self.rows[kind].items())])
            for r in out:
                for link, there in (("asset", self.rows["assets"]), ("location", self.rows["locations"])):
                    if r.get(link) and r[link]["id"] in there:
                        r[link]["name"] = there[r[link]["id"]]["name"]
            return out

    def search(self, kind, ask):
        rows = self.all(kind)
        for f in ask["filterFields"]:
            if f["operation"] != "in":
                raise ValueError("the stub only knows the operation this app uses")
            rows = [r for r in rows if r[f["field"]] in f["values"]]
        n, size = ask.get("pageNum", 0), ask.get("pageSize", 10)
        return {"content": rows[n * size:(n + 1) * size], "totalElements": len(rows), "totalPages": -(-len(rows) // size), "number": n, "size": size}

    # ---- an import -----------------------------------------------------------------
    def save(self, kind, rows, fault=None, by=SOMEBODY):
        """Save every row or none. Like the product, a failure is only noted here and never told to the caller. `by` is whose account it is."""
        with self.lock:
            before = copy.deepcopy((self.rows, self.numbers, self.last_id, self.categories))
            try:
                codes = [r["barCode"] for r in rows if r.get("barCode")]
                if kind == "assets" and len(set(codes)) != len(codes):
                    raise ValueError("Duplicate barcode found")
                for r in rows:
                    self.one(kind, r, by)
                if fault == "changes_text":
                    last = self.rows[kind][self.last_id]
                    last["name" if kind != "work-orders" else "description"] += "!"
                if fault == "changes_cost":
                    self.rows[kind][self.last_id]["acquisitionCost"] = 1.0
                return True
            except (ValueError, KeyError):
                self.rows, self.numbers, self.last_id, self.categories = before
                return False

    def by_name(self, kind, name):
        field = "title" if kind == "work-orders" else "name"
        return next((r for _, r in sorted(self.rows[kind].items()) if name and r[field].casefold() == name.casefold()), None)

    def category(self, kind, name):
        name = cleaned(name)
        return self.categories.setdefault((kind, name.casefold()), {"id": len(self.categories) + 1, "name": name}) if name else None

    def one(self, kind, row, by):
        old = self.rows[kind].get(row.get("id"))
        self.last_id += old is None
        self.numbers[kind] += 1
        r = old or {"id": self.last_id, "createdAt": now(), "createdBy": by, "location": None, "category": None}
        r.update(customId=f"{NUMBER[kind]}{self.numbers[kind]:06d}", updatedAt=now(), updatedBy=by)
        for text in ("name", "title", "area", "model", "manufacturer", "serialNumber", "barCode"):
            if len(cleaned(row.get(text) or "")) > 255:
                raise ValueError("value too long for type character varying(255)")
        place = self.by_name("locations", row.get("locationName"))
        if place:
            r["location"] = {k: place[k] for k in ("id", "name", "address", "customId", "parentId")}
        if row.get("category"):
            r["category"] = self.category(kind, row["category"])
        if kind == "locations":
            r.update(name=cleaned(row["name"]), address=cleaned(row.get("address")), parentLocation=None, parentId=None)
        elif kind == "assets":
            taken = next((a for a in self.rows[kind].values() if row.get("barCode") and a["barCode"] == row["barCode"] and a["id"] != row.get("id")), None)
            if taken:
                raise ValueError("Asset with same barcode exists")
            r.update({k: cleaned(row.get(k)) for k in ("name", "description", "area", "model", "manufacturer", "power", "serialNumber", "additionalInfos")})
            r.update(barCode=row.get("barCode"), archived=yes(row.get("archived")), acquisitionCost=row.get("acquisitionCost"), parentAsset=None, primaryUser=None,
                     warrantyExpirationDate=None, status=ASSET_STATUS.get(str(row.get("status")).strip().casefold(), "OPERATIONAL"), teams=[], assignedTo=[])
        else:
            asset = self.by_name("assets", row.get("assetName"))
            if asset or not old:
                r["asset"] = {k: asset[k] for k in ("id", "name", "customId")} if asset else None
            r.update({k: cleaned(row.get(k)) for k in ("title", "description", "feedback")})
            r.update(status=STATUS.get(str(row.get("status")).casefold(), "OPEN"), priority=PRIORITY.get(str(row.get("priority")).casefold(), "NONE"), archived=yes(row.get("archived")),
                     completedOn=now(600) if row.get("completedOn") is not None else None, completedBy=None, dueDate=None, primaryUser=None, team=None)
        self.rows[kind][r["id"]] = r


if __name__ == "__main__":
    a = argparse.ArgumentParser(prog="python -m standin.atlas", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    a.add_argument("--port", type=int, default=0)
    x = a.parse_args()
    if not os.environ.get("STANDIN_TOKEN"):
        sys.exit("Set STANDIN_TOKEN to the key callers must send.")
    stub = AtlasStub(os.environ["STANDIN_TOKEN"], x.port)
    print(f"Stub of Atlas CMMS (not the product) on {stub.url}. It forgets everything when it stops.", flush=True)
    try:
        stub.server.serve_forever()
    except KeyboardInterrupt:
        pass
