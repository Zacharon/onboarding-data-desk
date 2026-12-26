"""How records are written in Atlas CMMS 1.9.0, and the few calls this app makes to it.

The rules here were read from the product's own source at tag v1.9.0. docs/ATLAS.md
lists the files, says which rules were also seen on a running copy, and which weren't.

Four of them decide how this file works:

- Links are found by name. An unknown name is dropped without a word, so names
  must be unique and spelled the way Atlas stores them.
- Text is cleaned as if it were web code. "&" is stored as "&amp;", and "<b>" disappears.
- One request is saved whole or not at all, but the answer is "success" either way.
- There is no idempotency key. Sending work orders twice makes them twice.
"""
import html
import http.client
import io
import json
import re
import ssl
import time
import zipfile
from urllib.parse import urlsplit
from xml.sax.saxutils import escape

from .target import Stopped, Unavailable

PRODUCT, VERSION = "Atlas CMMS", "1.9.0"
KINDS = ("locations", "assets", "work-orders")  # in the order they have to arrive, because links are found by name
TITLES = {"locations": "Locations", "assets": "Assets", "work-orders": "Work orders"}
KEY = {"locations": "name", "assets": "barCode", "work-orders": "title"}  # the field an earlier copy is found by
NOTES = {"assets": "additionalInfos", "work-orders": "description"}  # where facts without a field of their own go
BATCH, PAGE = 100, 200
SHORT, LONG = 255, 10_000  # characters: ordinary columns, and a work order's description
# The words an import takes, and what the same thing is called when a record is read back.
WORDS = {"assets": {"Operational": "OPERATIONAL", "Down": "DOWN", "Modernization": "MODERNIZATION", "Standby": "STANDBY",
                    "Inspection Scheduled": "INSPECTION_SCHEDULED", "Commissioning": "COMMISSIONING", "Emergency Shutdown": "EMERGENCY_SHUTDOWN"},
         "work-orders": {"Open": "OPEN", "In Progress": "IN_PROGRESS", "On hold": "ON_HOLD", "Complete": "COMPLETE"}}
PRIORITIES = {"None": "NONE", "Low": "LOW", "Medium": "MEDIUM", "High": "HIGH"}
# {field in an import: where the same value is in a record that is read back}
READ = {"locations": {"name": "name", "address": "address"},
        "assets": {"name": "name", "barCode": "barCode", "category": "category.name", "locationName": "location.name", "area": "area",
                   "manufacturer": "manufacturer", "model": "model", "serialNumber": "serialNumber", "acquisitionCost": "acquisitionCost",
                   "status": "status", "archived": "archived", "additionalInfos": "additionalInfos"},
        "work-orders": {"title": "title", "category": "category.name", "locationName": "location.name", "assetName": "asset.name",
                        "priority": "priority", "status": "status", "archived": "archived", "description": "description"}}
# Never sent, so on a new record they have to come back empty.
UNASKED = {"locations": ("parentLocation",), "assets": ("description", "power", "parentAsset", "warrantyExpirationDate", "primaryUser"),
           "work-orders": ("dueDate", "completedOn", "completedBy", "feedback", "primaryUser", "team")}
# Column names of the product's import templates, plus Model and Manufacturer, which its import page also knows.
COLUMNS = {"locations": [("ID", "id"), ("Name", "name"), ("Address", "address")],
           "assets": [("ID", "id"), ("Name", "name"), ("Status", "status"), ("Archived", "archived"), ("Location Name", "locationName"), ("Area", "area"),
                      ("Barcode", "barCode"), ("Category", "category"), ("Additional Information", "additionalInfos"), ("Serial Number", "serialNumber"),
                      ("Acquisition cost", "acquisitionCost"), ("Model", "model"), ("Manufacturer", "manufacturer")],
           "work-orders": [("ID", "id"), ("Title", "title"), ("Status", "status"), ("Priority", "priority"), ("Description", "description"), ("Category", "category"),
                           ("Location Name", "locationName"), ("Asset Name", "assetName"), ("Archived", "archived")]}
FACTS = [
    "Atlas has no field for when a work order was opened, who did it, how long it took or what it cost. Those facts go in its description, as text.",
    "Completed On is left empty and the real date goes in the description. Atlas 1.9.0 ignores the date it is given and stores the time of the import instead.",
    "Every record says which file and row it came from, in its description or its additional information.",
    "Atlas has no word for retired, sold or cancelled. Those records arrive archived, with the old word in their text.",
]
LINKED = "Where a record points to a location or an asset with &, < or > in its name, the name is sent with a web code such as &amp;. Atlas stores names that way, and wouldn't find it otherwise."
UPDATES = "A record that is already there is replaced. Atlas gives it a new number, and clears the people, teams, vendors, contractors and parts set on it there."


def kept(text):
    """The way Atlas stores a text field."""
    return html.escape(text, quote=False)


def same_text(a, b):
    """Atlas ignores capitals when it looks up a name."""
    return html.unescape(a or "").casefold() == html.unescape(b or "").casefold()


def trouble(text, limit=SHORT):
    """Why Atlas would change or refuse this text, or None."""
    if re.search(r"<[a-zA-Z/!?]", text):
        return "has < followed by a letter or a sign, so Atlas would take it for web code and delete part of it"
    if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", text):
        return "has a character that can't be shown, so nobody could check it"
    if html.unescape(text) != text:
        return "has a web code such as &amp; in it, so Atlas would change it"
    if len(kept(text)) > limit:
        return f"is longer than the {limit:,} characters Atlas can store"
    return None


# ---- from clean records to import rows ---------------------------------------
def build(pack, stored, files):
    """Write clean records the way an import takes them. Sends nothing.

    `stored` is {entity: records}, `files` is {entity: file name}. Returns ({kind: [row]}, [what is left out and why]).
    A row has its body, the ID it had in the customer's file, and where it came from.
    """
    spec, out, left, bad_places = pack["atlas"], {k: [] for k in KINDS}, [], {}
    places = {}
    for kind in ("assets", "work-orders"):
        col = spec[kind]["fields"].get("locationName")
        for r in stored.get(spec[kind]["entity"], []) if col else []:
            name = r["data"][col]
            if name:
                places.setdefault(name.casefold(), name)
    for name in sorted(places.values(), key=str.casefold):
        why = trouble(name)
        if why:
            bad_places[name.casefold()] = why
            left.append({"kind": "locations", "id": name, "why": f"the name {why}"})
        else:
            out["locations"].append({"id": name, "row": None, "body": {"name": name}})
    assets = {}
    for kind in ("assets", "work-orders"):
        s, names = spec[kind], set()
        for r in stored.get(s["entity"], []):
            body, why = _row(kind, s, r, files[s["entity"]])
            place = r["data"].get(s["fields"].get("locationName"))
            if place and not why:
                body["locationName"] = kept(places[place.casefold()])
                if place.casefold() in bad_places:
                    why = f"its location {place} is left out"
            tag = r["data"].get(s.get("asset"))
            if tag and not why:
                if tag in assets:
                    body["assetName"] = kept(assets[tag])
                else:
                    why = f"{tag}, the record it belongs to, is left out"
            title = body["name" if kind == "assets" else "title"]
            if not why and title.casefold() in names:
                why = "another record would have the same name, and Atlas finds records by name"
            names.add(title.casefold())
            if why:
                left.append({"kind": kind, "id": r["key"], "why": why})
                continue
            if kind == "assets":
                assets[r["key"]] = title
            out[kind].append({"id": r["key"], "row": r["row_no"], "body": body, **({"asset": tag} if tag else {})})
    return out, left


def _row(kind, spec, r, file):
    data, key, text = r["data"], r["key"], r["data"].get(spec["text"])
    if kind == "assets":
        body = {"name": f"{text} ({key})" if text else key}
    else:
        body = {"title": f"{key}: {text}" if text else key}
    for field, src in spec["fields"].items():
        if data[src] is not None:
            body[field] = float(data[src]) if field == "acquisitionCost" else str(data[src])
    lines = []
    for field, w in spec["words"].items():
        word = data[w["from"]]
        body[field] = w["to"][word] if word else w["blank"]
        if body[field] is None:
            del body[field]
        if (word or "") in w.get("note", ()):
            lines.append((w["label"], word.replace("_", " ") if word else "not given"))
    lines += [(label, data[src]) for label, src in spec["notes"] if data[src] is not None]
    body[NOTES[kind]] = "\n".join(f"{a}: {b}" for a, b in [*lines, ("Source", f"{file}, row {r['row_no']}")])
    for field, value in body.items():
        why = trouble(value, LONG if field == NOTES[kind] else SHORT) if isinstance(value, str) else None
        if why:
            return body, f"its {field} {why}"
    return body, None


def text_of(rows):
    """The exact text of a request. It is plain ASCII, so what a person reads on the page is what is sent, letter for letter."""
    return json.dumps(rows, indent=1, ensure_ascii=True, allow_nan=False)


def coded_links(rows):
    return any(r["body"].get(f, "") != html.unescape(r["body"].get(f, "")) for kind in KINDS for r in rows[kind] for f in ("locationName", "assetName"))


# ---- reading back --------------------------------------------------------------
def dig(record, path):
    for part in path.split("."):
        record = record.get(part) if isinstance(record, dict) else None
    return record


def differing(kind, sent, got, new=True):
    """Fields of a record in Atlas that aren't what was sent."""
    out = []
    for field, path in READ[kind].items():
        want, have = sent.get(field), dig(got, path)
        if field in ("status", "priority"):
            ok = have == (PRIORITIES if field == "priority" else WORDS[kind])[want]
        elif field == "archived":
            ok = have is (want == "Yes")
        elif want is None:
            ok = have in (None, "")
        elif field in ("category", "locationName", "assetName"):
            ok = isinstance(have, str) and same_text(have, want)
        elif isinstance(want, str):
            ok = have in (want, kept(want))
        else:
            ok = have == want
        if not ok:
            out.append(field)
    return out + [f for f in UNASKED[kind] if new and got.get(f) not in (None, "", [])]


def shown(kind, got):
    """What a person would lose by replacing this record, and enough to notice that somebody touched it."""
    return {**{f: dig(got, path) for f, path in READ[kind].items()}, "assetId": dig(got, "asset.id"), "customId": got.get("customId"), "updatedAt": got.get("updatedAt")}


def touched(was, now):
    """Whether somebody changed a record. A new name on the asset it belongs to doesn't count, because a work order shows that by itself."""
    return {**was, "assetName": None} != {**now, "assetName": None}


# ---- calls ---------------------------------------------------------------------
class Atlas:
    tries, sleep = 4, staticmethod(time.sleep)

    def __init__(self, url, key="", session="", timeout=120.0):
        u = urlsplit(url)
        here = u.hostname in ("127.0.0.1", "localhost", "::1")
        if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password or u.query or u.fragment:
            raise ValueError("DESK_ATLAS_URL must look like https://host/api, with no name, password or query in it")
        if u.scheme == "http" and not here:
            raise ValueError("DESK_ATLAS_URL must use https, because the key would cross the network in the open")
        if session and not here:
            raise ValueError("DESK_ATLAS_SESSION is only for a test copy on this computer. Use an API key, in DESK_ATLAS_KEY")
        if not key and not session:
            raise ValueError("DESK_ATLAS_KEY isn't set")
        if re.search(r"[^\x21-\x7e]", key + session):
            raise ValueError("the Atlas key has a space, a line break or another character a key can't have")
        self.where, self.host, self.base, self.secure, self.timeout = url.rstrip("/"), u.netloc, u.path.rstrip("/"), u.scheme == "https", timeout
        self._head = {"x-api-key": key} if key else {"Authorization": f"Bearer {session}"}
        self._secret = key or session

    def _once(self, path, body, ready=None):
        """One request. Returns (status, answer as JSON or None, seconds to wait or 0). `ready` is called once there is a connection."""
        c = (http.client.HTTPSConnection(self.host, timeout=self.timeout, context=ssl.create_default_context()) if self.secure
             else http.client.HTTPConnection(self.host, timeout=self.timeout))
        try:
            if ready:
                c.connect()
                ready()
            c.request("GET" if body is None else "POST", self.base + path, body,
                      {"Accept": "application/json", **self._head, **({"Content-Type": "application/json"} if body is not None else {})})
            r = c.getresponse()
            after = r.headers.get("Retry-After") or ""
            try:
                answer = json.loads(r.read())
            except ValueError:
                answer = None
            return r.status, answer, min(3600, int(after)) if after.isdecimal() else 0
        finally:
            c.close()

    def _say(self, answer):
        """Atlas's own words, for the page, without the key."""
        text = " ".join(str(answer.get("message") or answer.get("error") or "").split()) if isinstance(answer, dict) else ""
        return text.replace(self._secret, "[key]")[:300] or "it gave no reason"

    def _read(self, path, body=None):
        for n in range(1, self.tries + 1):
            status, answer = None, None
            try:
                status, answer, after = self._once(path, None if body is None else json.dumps(body))
            except (OSError, http.client.HTTPException):
                pass
            if status == 200 and answer is not None:
                return answer
            if status in (401, 403):
                raise Stopped(f"Atlas refused the key (HTTP {status}: {self._say(answer)}). It needs API access, and rights to see and create locations, assets and work orders")
            if status == 429:
                wait = after or 60  # 1.9.0 allows 100 requests a minute and doesn't say when to come back
                raise Unavailable("Atlas says there were too many requests", time.time() + wait)
            if status is not None and status < 500 and status != 408:
                raise Stopped(f"Atlas doesn't know this request (HTTP {status}: {self._say(answer)}). Check DESK_ATLAS_URL, which usually ends in /api, and the version, which should be {VERSION}")
            if n < self.tries:
                self.sleep(0.5 * 2 ** n)
        raise Unavailable("Atlas isn't answering properly")

    def account(self):
        """Whose data this key opens, so that a person can see it isn't another customer's."""
        me = self._read("/auth/me")
        if not isinstance(me, dict) or not me.get("companyId"):
            raise Stopped("Atlas doesn't say which company this key belongs to")
        if not me.get("id"):
            raise Stopped("Atlas doesn't say which account this key belongs to, so its records couldn't be told from somebody else's")
        return {"company": me["companyId"], "user": me.get("email"), "id": me["id"]}

    def places(self):
        """Every location there is, as {name in lower case: [records]}."""
        out = {}
        for r in self._read("/locations/mini"):
            out.setdefault(html.unescape(r.get("name") or "").casefold(), []).append(r)
        return out

    def find(self, kind, field, values):
        """Every record whose field is one of these."""
        out = []
        for i in range(0, len(values), BATCH):
            page = 0
            while True:
                got = self._read(f"/{kind}/search", {"filterFields": [{"field": field, "operation": "in", "values": values[i:i + BATCH]}],
                                                     "pageNum": page, "pageSize": PAGE, "sortField": "id", "direction": "ASC"})
                if not isinstance(got, dict) or not isinstance(got.get("content"), list):
                    raise Stopped("Atlas answered a search in a way this app doesn't know")
                out += got["content"]
                pages = got.get("totalPages", dig(got, "page.totalPages"))
                if not isinstance(pages, int):
                    raise Stopped("Atlas doesn't say how many pages a search has, so some records could be missed")
                page += 1
                if page >= pages:
                    break
        return out

    def by_key(self, kind, keys, field=None):
        """{key: [records]} for the names or barcodes these records are known by. Atlas compares them letter for letter here, capitals included."""
        field = field or KEY[kind]
        if kind == "locations":
            there = self.places()
            return {k: there.get(k.casefold(), []) for k in keys}
        out = {k: [] for k in keys}
        ways = {k: {k} if field == "barCode" else {k, kept(k)} for k in keys}  # a barcode isn't cleaned, a name or title is
        back = {w: k for k, ws in ways.items() for w in ws}
        for r in self.find(kind, field, sorted(back)):
            if r.get(field) in back:
                out[back[r[field]]].append(r)
        return out

    def send(self, path, text, ready=lambda: None):
        """Send one import, once. Returns (what is known, Atlas's words): "yes" it was accepted, "no" nothing was done, "unsent" it never left, or "unknown".

        `ready` runs when only the sending itself is left to do. If it raises, nothing is sent. It may return
        the time after which it's too late to send, for a computer that goes to sleep right there.
        """
        left = []

        def leave():
            until = ready()
            if until and time.time() > until:
                raise OSError("too late")
            left.append(True)
        try:
            status, answer, _ = self._once(path, text, leave)
        except (OSError, http.client.HTTPException):
            return ("unknown", "no answer") if left else ("unsent", "no connection, or too late")
        said = f"HTTP {status}: {self._say(answer)}"
        if status == 200 and isinstance(answer, dict) and answer.get("success") is True:
            return "yes", said
        ours = isinstance(answer, dict) and answer.get("success") is False
        if status in (401, 403, 404, 405, 413, 429) or 400 <= status < 500 and status not in (408, 409, 425) and ours:
            return "no", said
        return "unknown", said


# ---- the same rows as files ------------------------------------------------------
def workbook(kind, rows):
    """An .xlsx for Atlas's own import page. Not a .csv: that page reads the tag 000041 in a .csv as the number 41, and 3-4 as a date."""
    def cell(ref, v):
        if v is None:
            return ""
        if isinstance(v, float):
            return f'<c r="{ref}"><v>{v!r}</v></c>'
        return f'<c r="{ref}" t="inlineStr"><is><t xml:space="preserve">{escape(v)}</t></is></c>'
    names = [h for h, _ in COLUMNS[kind]]
    table = [names] + [[r["body"].get(f) for _, f in COLUMNS[kind]] for r in rows]
    sheet = "".join(f'<row r="{n}">' + "".join(cell(f"{chr(65 + i)}{n}", v) for i, v in enumerate(line)) + "</row>" for n, line in enumerate(table, 1))
    main = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    top = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    parts = {
        "[Content_Types].xml": f'{top}<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                               '<Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
                               '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/></Types>',
        "_rels/.rels": f'{top}<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="{rel}/officeDocument" Target="xl/workbook.xml"/></Relationships>',
        "xl/workbook.xml": f'{top}<workbook xmlns="{main}" xmlns:r="{rel}"><sheets><sheet name="{TITLES[kind]}" sheetId="1" r:id="rId1"/></sheets></workbook>',
        "xl/_rels/workbook.xml.rels": f'{top}<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="{rel}/worksheet" Target="worksheets/sheet1.xml"/></Relationships>',
        "xl/worksheets/sheet1.xml": f'{top}<worksheet xmlns="{main}"><sheetData>{sheet}</sheetData></worksheet>',
    }
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, text in parts.items():
            z.writestr(zipfile.ZipInfo(name, (2000, 1, 1, 0, 0, 0)), text)  # a fixed date, so the same rows always give the same file
    return out.getvalue()
