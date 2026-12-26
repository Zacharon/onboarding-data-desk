"""Every action the web page, the command line and the workers can take.

Both front ends call these functions, so the same checks apply whoever is asking.
A Person may approve, decide exceptions, undo and sign off. An Agent may not.
"""
import hashlib
import json
import re
import sqlite3
import time
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

from . import clean, jobs, mapping
from .readers import read_file
from .target import differing, open_target

ROOT = Path(__file__).resolve().parent.parent
CHUNK = 200
SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS projects(id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, pack TEXT NOT NULL, as_of TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS files(id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL, entity TEXT NOT NULL, name TEXT NOT NULL,
  sha256 TEXT NOT NULL, columns TEXT NOT NULL, above TEXT NOT NULL DEFAULT '[]', expected_rows INTEGER, UNIQUE(project_id,entity));
CREATE TABLE IF NOT EXISTS raw_rows(file_id INTEGER, row_no INTEGER, data TEXT, PRIMARY KEY(file_id,row_no));
CREATE TABLE IF NOT EXISTS mappings(file_id INTEGER, rev INTEGER, body TEXT NOT NULL, digest TEXT NOT NULL, suggester TEXT,
  approved_by TEXT, approved_at TEXT, PRIMARY KEY(file_id,rev));
CREATE TABLE IF NOT EXISTS decisions(id INTEGER PRIMARY KEY, file_id INTEGER, row_no INTEGER, field TEXT, col TEXT, action TEXT, value TEXT,
  reason TEXT NOT NULL, by TEXT NOT NULL, at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS keys(file_id INTEGER, row_no INTEGER, key TEXT, PRIMARY KEY(file_id,row_no));
CREATE INDEX IF NOT EXISTS keys_by_key ON keys(file_id,key);
CREATE TABLE IF NOT EXISTS outcomes(file_id INTEGER, row_no INTEGER, outcome TEXT, detail TEXT, PRIMARY KEY(file_id,row_no));
CREATE TABLE IF NOT EXISTS problems(file_id INTEGER, row_no INTEGER, field TEXT, code TEXT, raw TEXT, message TEXT, hint TEXT, col TEXT,
  PRIMARY KEY(file_id,row_no,field));
CREATE TABLE IF NOT EXISTS signoffs(project_id INTEGER, digest TEXT, by TEXT, at TEXT);
CREATE TABLE IF NOT EXISTS runs(project_id INTEGER, run TEXT, started REAL, finished REAL, rows INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(project_id,run));
CREATE TABLE IF NOT EXISTS log(id INTEGER PRIMARY KEY, at TEXT, project_id INTEGER, actor TEXT, action TEXT, detail TEXT);
"""


def packs():
    """Every kind of business the app knows, by name. Adding one means adding a file."""
    return {f.stem: json.loads(f.read_text(encoding="utf-8")) for f in sorted((ROOT / "packs").glob("*.json"))}


class Refused(Exception):
    """The request breaks a rule. Nothing was changed."""


@dataclass(frozen=True)
class Person:
    name: str


@dataclass(frozen=True)
class Agent:
    name: str


REMOVED = "{} removed, from all loads and repairs"


def _digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _now():
    return datetime.now(UTC).isoformat(timespec="seconds")


class Desk:
    def __init__(self, folder):
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        self.con = sqlite3.connect(self.folder / "desk.db", timeout=30, isolation_level=None)
        self.con.row_factory = sqlite3.Row
        self.con.executescript(SCHEMA + jobs.SCHEMA)
        try:
            self.target = open_target(self.folder)
        except BaseException:
            self.con.close()
            raise

    def close(self):
        self.con.close()
        self.target.close()

    # ---- helpers -------------------------------------------------------------
    def _one(self, q, *a):
        return self.con.execute(q, a).fetchone()

    def _all(self, q, *a):
        return self.con.execute(q, a).fetchall()

    def _person(self, actor):
        if not isinstance(actor, Person):
            raise Refused("only a person can do this; ask them to use the web page")

    def _log(self, pid, actor, action, detail=""):
        who = f"{type(actor).__name__.lower()}:{actor.name}"
        self.con.execute("INSERT INTO log(at,project_id,actor,action,detail) VALUES(?,?,?,?,?)", (_now(), pid, who, action, detail))

    def _tx(self, fn):
        self.con.execute("BEGIN IMMEDIATE")
        try:
            out = fn()
            self.con.execute("COMMIT")
            return out
        except BaseException:
            self.con.execute("ROLLBACK")
            raise

    def project(self, name):
        p = self._one("SELECT * FROM projects WHERE name=?", name)
        if p is None:
            raise Refused(f"there's no project called {name}")
        return p

    def pack(self, p):
        return json.loads((ROOT / "packs" / f"{p['pack']}.json").read_text(encoding="utf-8"))

    def file(self, p, entity):
        f = self._one("SELECT * FROM files WHERE project_id=? AND entity=?", p["id"], entity)
        if f is None:
            raise Refused(f"no {entity} file has been added")
        return f

    def files(self, p):
        order = list(self.pack(p)["entities"])
        return sorted(self._all("SELECT * FROM files WHERE project_id=?", p["id"]), key=lambda f: order.index(f["entity"]))

    def latest(self, file_id, approved=False):
        m = self._one("SELECT * FROM mappings WHERE file_id=? AND (?=0 OR approved_by IS NOT NULL) "
                      "ORDER BY rev DESC LIMIT 1", file_id, int(bool(approved)))
        return {**dict(m), "body": json.loads(m["body"])} if m else None

    # ---- setup ---------------------------------------------------------------
    def create(self, actor, name, pack="facility", as_of=None):
        pack = Path(pack).name
        if not name.strip() or not (ROOT / "packs" / f"{pack}.json").exists():
            raise Refused("a project needs a name and a known pack")
        as_of = date.fromisoformat(as_of).isoformat() if as_of else date.today().isoformat()
        try:
            self.con.execute("INSERT INTO projects(name,pack,as_of) VALUES(?,?,?)", (name.strip(), pack, as_of))
        except sqlite3.IntegrityError:
            raise Refused(f"{name} already exists") from None
        p = self.project(name.strip())
        self._log(p["id"], actor, "created project")
        return p

    def add_file(self, actor, project, entity, path, expected_rows=None):
        p = self.project(project)
        if entity not in self.pack(p)["entities"]:
            raise Refused(f"{entity} isn't part of this pack")
        blob = Path(path).read_bytes()
        header, rows, above = read_file(path)
        if not rows:
            raise Refused("the file has no rows")
        sha = hashlib.sha256(blob).hexdigest()

        def go():
            if self._one("SELECT 1 FROM files WHERE project_id=? AND entity=?", p["id"], entity):
                raise Refused(f"{entity} already has a file; start a new project for a new file")
            fid = self.con.execute("INSERT INTO files(project_id,entity,name,sha256,columns,above,expected_rows) VALUES(?,?,?,?,?,?,?)",
                                   (p["id"], entity, Path(path).name, sha, json.dumps(header), json.dumps(above), expected_rows)).lastrowid
            self.con.executemany("INSERT INTO raw_rows VALUES(?,?,?)", [(fid, n, json.dumps(r)) for n, r in rows])
            self._log(p["id"], actor, "added file", f"{entity}: {Path(path).name}, {len(rows)} rows, sha256 {sha[:12]}")
        self._tx(go)
        return len(rows)

    # ---- mapping -------------------------------------------------------------
    def _raw(self, file_id):
        return [(r["row_no"], json.loads(r["data"]))
                for r in self._all("SELECT row_no,data FROM raw_rows WHERE file_id=? ORDER BY row_no", file_id)]

    def _details(self, p, f, picks):
        """Work out date order, status words and key quality for the chosen columns, from every row."""
        ent = self.pack(p)["entities"][f["entity"]]
        rows = self._raw(f["id"])
        dates, values, notes = {}, {}, []
        for field, col in picks.items():
            if not col:
                continue
            spec, cells = ent["fields"][field], [r[col] for _, r in rows]
            if spec["type"] == "date":
                dates[field] = clean.infer_date_rule(cells)
            elif spec["type"] == "enum":
                values[field] = mapping.suggest_values(spec, sorted(set(cells)))
            unit = _other_unit(col, spec)
            if unit:
                notes.append(f"{field}: the column name {col} mentions {unit}, so plain numbers in it will be held")
            blank = sum(map(clean.is_blank, cells))
            if spec.get("required") and blank:
                notes.append(f"{field}: {blank} of {len(rows)} rows are blank, and this field is required")
        key = picks.get(ent["key"])
        if key:
            seen = Counter(clean.squash(r[key]).upper() for _, r in rows if not clean.is_blank(r[key]))
            extra = sum(n - 1 for n in seen.values())
            if extra:
                notes.append(f"{ent['key']}: {extra} repeated value{'s' if extra > 1 else ''} in {key}. A few can be real duplicates; many means it's the wrong column")
        return dates, values, notes

    def suggest(self, actor, project, entity, model=None, send_samples=False, ask=None):
        """Suggest a mapping. Sample cells go to the model only when send_samples is true."""
        p = self.project(project)
        f, fields = self.file(p, entity), self.pack(p)["entities"][entity]["fields"]
        rows = self._raw(f["id"])
        columns = []
        for c in json.loads(f["columns"]):
            seen = []
            for _, r in rows:
                v = clean.squash(r[c])
                if v and v not in seen:
                    seen.append(v)
                if len(seen) == 5:
                    break
            columns.append({"name": c, "samples": seen})
        rules, picked, note = mapping.suggest_by_rules(fields, columns), None, None
        if model:
            shown = columns if send_samples else [{**c, "samples": []} for c in columns]
            try:
                picked = mapping.suggest_by_model(entity, fields, shown, model, ask or mapping.ask_model)
            except Exception as e:  # the desk must keep working when the model is down
                note = f"{model} gave no usable answer ({type(e).__name__}), so these are name-rule suggestions only"
        sugg = mapping.combine(rules, picked)
        picks = {k: v["column"] for k, v in sugg.items()}
        return self._save(actor, p, f, picks, sugg, f"rules + {model}" if picked else "rules", note)

    def _save(self, actor, p, f, picks, sugg, suggester, note=None, dates=None, values=None):
        d, v, notes = self._details(p, f, picks)
        for k, x in (dates or {}).items():
            if k in d:
                d[k] = {**d[k], "order": x.get("order"), "excel_serial": bool(x.get("excel_serial", d[k]["excel_serial"]))}
        for k, x in (values or {}).items():
            if k in v:
                v[k] = {**v[k], **{a: b for a, b in x.items() if a in v[k]}}
        body = {"columns": picks, "dates": d, "values": v, "notes": notes + ([note] if note else []), "suggested": sugg}

        def go():
            last = self._one("SELECT MAX(rev) m FROM mappings WHERE file_id=?", f["id"])["m"] or 0
            digest = _digest([f["sha256"], last + 1, picks, {k: [x["order"], x["excel_serial"]] for k, x in d.items()}, v])
            self.con.execute("INSERT INTO mappings(file_id,rev,body,digest,suggester) VALUES(?,?,?,?,?)",
                             (f["id"], last + 1, json.dumps(body), digest, suggester))
            self._log(p["id"], actor, "saved mapping", f"{f['entity']} revision {last + 1} from {suggester}")
        self._tx(go)
        return self.latest(f["id"])

    def edit(self, actor, project, entity, picks, dates=None, values=None):
        """Save a changed mapping as a new revision. The old approval doesn't carry over."""
        p = self.project(project)
        f, fields = self.file(p, entity), self.pack(p)["entities"][entity]["fields"]
        cols = json.loads(f["columns"])
        picks = {k: (picks.get(k) or None) for k in fields}
        chosen = [c for c in picks.values() if c]
        if any(c not in cols for c in chosen) or len(set(chosen)) != len(chosen):
            raise Refused("each field needs its own column from the file")
        if any(x.get("order") not in (None, "mdy", "dmy", "hold") for x in (dates or {}).values()):
            raise Refused("date order must be mdy, dmy or hold")
        for k, x in (values or {}).items():
            if k not in fields or any(v is not None and v not in fields[k].get("values", []) for v in x.values()):
                raise Refused(f"{k} has a value that isn't allowed")
        last = self.latest(f["id"])
        return self._save(actor, p, f, picks, last["body"]["suggested"] if last else {}, "edited", None, dates, values)

    def approve(self, actor, project, entity, digest):
        """Approve exactly the mapping the person was looking at."""
        self._person(actor)
        p = self.project(project)
        f, ent = self.file(p, entity), self.pack(p)["entities"][entity]

        def go():
            m = self.latest(f["id"])
            if m is None or m["digest"] != digest:
                raise Refused("the mapping changed since you opened it; review it again")
            b = m["body"]
            missing = [k for k, s in ent["fields"].items() if s.get("required") and not b["columns"].get(k)]
            if missing:
                raise Refused(f"required fields have no column: {', '.join(missing)}")
            undecided = [k for k, d in b["dates"].items() if d["order"] is None]
            if undecided:
                raise Refused(f"choose day-first or month-first for: {', '.join(undecided)}")
            self.con.execute("UPDATE mappings SET approved_by=?,approved_at=? WHERE file_id=? AND rev=?",
                             (actor.name, _now(), f["id"], m["rev"]))
            self._log(p["id"], actor, "approved mapping", f"{entity} revision {m['rev']} {digest}")
        self._tx(go)

    # ---- loading -------------------------------------------------------------
    def _version(self, p):
        """Changes whenever an approved mapping or a decision changes, a load is undone, or someone asks to send it all again."""
        maps = [(f["entity"], (self.latest(f["id"], True) or {}).get("digest")) for f in self.files(p)]
        n = self._one("SELECT COALESCE(MAX(d.id),0) m FROM decisions d JOIN files f ON f.id=d.file_id WHERE f.project_id=?", p["id"])["m"]
        undone = self._one("SELECT COALESCE(MAX(id),0) m FROM log WHERE project_id=? AND action IN ('undid load','asked to load again')", p["id"])["m"]
        return _digest([maps, n, undone])

    def undoing(self, pid):
        return self._one("SELECT 1 FROM jobs WHERE project_id=? AND kind='undo' AND state!='done'", pid) is not None

    def start_load(self, actor, project, again=False):
        """Queue the whole load. Asking twice for the same inputs queues it once, unless `again` asks to repair what the new system holds."""
        p = self.project(project)
        fs = self.files(p)
        if not fs:
            raise Refused("add a file first")

        def go():
            # Loading now would throw the rest of the undo away and put back what it has already taken out.
            if self.undoing(p["id"]):
                raise Refused("the records are still being taken out; finish that first")
            for f in fs:
                m = self.latest(f["id"])
                if m is None or not m["approved_by"]:
                    raise Refused(f"the {f['entity']} mapping isn't approved")
            if self._one("SELECT 1 FROM jobs WHERE project_id=? AND state IN ('queued','running')", p["id"]):
                if not self._one("SELECT 1 FROM jobs WHERE project_id=? AND state='failed'", p["id"]):
                    raise Refused("a load is already running")
            if again and not self._one("SELECT 1 FROM jobs WHERE project_id=? AND state='failed'", p["id"]):
                self._log(p["id"], actor, "asked to load again")
            v = self._version(p)
            if self._one("SELECT 1 FROM jobs WHERE project_id=? AND dedupe LIKE ?", p["id"], f"{p['id']}:{v}:%"):
                self.con.execute("UPDATE jobs SET state='queued',attempts=0,run_after=0 WHERE project_id=? AND state='failed'", (p["id"],))
                return v
            self.con.execute("DELETE FROM jobs WHERE project_id=? AND state!='done'", (p["id"],))
            base = self._one("SELECT COALESCE(MAX(stage),0) m FROM jobs WHERE project_id=?", p["id"])["m"]
            for i, f in enumerate(fs):
                jobs.enqueue(self.con, p["id"], "index", {"file": f["id"]}, f"{p['id']}:{v}:index:{f['id']}", base + 1 + 2 * i)
                nos = [r["row_no"] for r in self._all("SELECT row_no FROM raw_rows WHERE file_id=? ORDER BY row_no", f["id"])]
                for k in range(0, len(nos), CHUNK):
                    part = nos[k:k + CHUNK]
                    jobs.enqueue(self.con, p["id"], "load", {"file": f["id"], "first": part[0], "last": part[-1]},
                                 f"{p['id']}:{v}:load:{f['id']}:{part[0]}", base + 2 + 2 * i)
            if self.target.remote:  # last, because equipment can't go while work orders still point to it
                jobs.enqueue(self.con, p["id"], "tidy", {}, f"{p['id']}:{v}:tidy", base + 3 + 2 * len(fs))
            self.con.execute("INSERT INTO runs(project_id,run,started) VALUES(?,?,?)", (p["id"], v, time.time()))
            self._log(p["id"], actor, "started load", v)
            return v
        return self._tx(go)

    def _context(self, file_id):
        f = self._one("SELECT * FROM files WHERE id=?", file_id)
        p = self._one("SELECT * FROM projects WHERE id=?", f["project_id"])
        ent = self.pack(p)["entities"][f["entity"]]
        body, fixes = self.latest(file_id, True)["body"], {}
        for d in self._all("SELECT * FROM decisions WHERE file_id=? ORDER BY id", file_id):
            mine, field = fixes.setdefault(d["row_no"], {}), d["field"] or "*"
            if d["action"] == "reopen":
                mine.pop(field, None)
            # An answer about one column says nothing about another, so it lapses if the column is changed.
            elif field == "*" or d["col"] == body["columns"].get(field):
                mine[field] = d
        return p, f, ent, body, fixes

    def _clean_row(self, p, ent, m, raw, fixes):
        """Clean one row. Returns (data, problems, fields where a marker like N/A was read as blank)."""
        as_of, data, bad, blanked = date.fromisoformat(p["as_of"]), {}, {}, []
        for field, spec in ent["fields"].items():
            col, fix = m["columns"].get(field), fixes.get(field)
            cell, rule, words = (raw[col] if col else None), m["dates"].get(field), m["values"].get(field)
            if fix and fix["action"] == "blank":
                cell = None
            elif fix and fix["action"] == "set":
                cell, rule, words = fix["value"], {"confirmed": True}, {v: v for v in spec.get("values", [])}
            try:
                unit = _other_unit(col, spec) if col and not fix else None
                if unit and re.fullmatch(r"\$?[\d.,]+", clean.squash(cell)):
                    raise clean.Problem("unclear_unit", f"the column name {col} mentions {unit}, so '{clean.squash(cell)}' can't be read as it stands")
                data[field] = clean.clean(cell, spec, as_of, rule, words)
                if data[field] is None and clean.squash(cell):
                    blanked.append(field)
                if data[field] is None and spec.get("required"):
                    raise clean.Problem("missing", f"{field} is required but the cell is blank")
            except clean.Problem as e:
                data[field] = None
                bad[field] = (e.code, clean.squash(cell), e.message, None)
        for field, spec in ent["fields"].items():
            other = data.get(spec.get("not_before"))
            if other and data[field] and data[field] < other:
                bad[field] = ("wrong_order", data[field], f"{field} {data[field]} is before {spec['not_before']} {other}", None)
        key = ent["key"]
        col = m["columns"][key]
        if data[key] and key not in fixes:
            if clean.squash(raw[col]).casefold() == col.casefold():
                bad[key] = ("repeated_header", data[key], "this row repeats the column names", None)
            elif len(raw) > 2 and sum(bool(clean.squash(v)) for v in raw.values()) == 1:
                bad[key] = ("heading_row", data[key], f"'{data[key]}' is the only cell filled in, so this may be a heading and not an item", None)
            if key in bad:
                data[key] = None
        return data, bad, blanked

    def run_job(self, job, before_finish=None):
        """Do one queued job. Called by workers."""
        self.target.run, self.target.claim = job["dedupe"].split(":")[1], lambda: jobs.check(self.con, job)
        try:
            {"index": self._index, "load": self._load, "tidy": self._tidy, "undo": self._undo, "atlas": self._atlas}[job["kind"]](job, before_finish or (lambda: None))
        finally:
            self.target.claim = lambda: None

    def _atlas(self, job, before_finish):
        from .delivery import Delivery
        Delivery(self).run(job, before_finish)

    def _finish(self, job, write, rows=0):
        def go():
            write()
            self.con.execute("UPDATE runs SET finished=?,rows=rows+? WHERE project_id=? AND run=?", (time.time(), rows, job["project_id"], self.target.run))
        jobs.finish(self.con, job, go)

    def _tidy(self, job, before_finish):
        p = self._one("SELECT * FROM projects WHERE id=?", job["project_id"])
        self.target.tidy(p["id"], job["token"], list(self.pack(p)["entities"]))
        before_finish()
        self._finish(job, lambda: None)

    def _index(self, job, before_finish):
        fid = job["payload"]["file"]
        p, f, ent, m, fixes = self._context(fid)
        out = []
        for n, raw in self._raw(fid):
            fx = fixes.get(n, {})
            if "*" in fx:
                continue
            data, _, _ = self._clean_row(p, ent, m, raw, fx)
            if data[ent["key"]]:
                out.append((fid, n, data[ent["key"]]))
        before_finish()

        def write():
            self.con.execute("DELETE FROM keys WHERE file_id=?", (fid,))
            self.con.executemany("INSERT INTO keys VALUES(?,?,?)", out)
        self._finish(job, write)

    def _load(self, job, before_finish):
        fid, lo, hi = job["payload"]["file"], job["payload"]["first"], job["payload"]["last"]
        p, f, ent, m, fixes = self._context(fid)
        rows = [(r["row_no"], json.loads(r["data"])) for r in
                self._all("SELECT * FROM raw_rows WHERE file_id=? AND row_no BETWEEN ? AND ? ORDER BY row_no", fid, lo, hi)]
        refs = {fld: self.target.keys(p["id"], s["ref"].split(".")[0]) for fld, s in ent["fields"].items() if s.get("ref")}
        good, outcomes, problems = self._judge(p, f, ent, m, fixes, rows, refs, lambda key: [
            r["row_no"] for r in self._all("SELECT row_no FROM keys WHERE file_id=? AND key=? ORDER BY row_no", fid, key)])
        refused = self.target.put_chunk(p["id"], f"{f['entity']}:{lo}", job["token"], good)
        if refused:
            data = {r["row_no"]: r["data"] for r in good}
            outcomes = [(a, n, "held", None) if n in refused else (a, n, *rest) for a, n, *rest in outcomes]
            for n, (fld, code, why) in refused.items():
                fld = fld if fld in ent["fields"] else ent["key"]
                problems.append((fid, n, fld, code, str(data[n][fld] or ""), why, None, m["columns"].get(fld)))
        before_finish()

        def write():
            for sql in ("DELETE FROM outcomes WHERE file_id=? AND row_no BETWEEN ? AND ?",
                        "DELETE FROM problems WHERE file_id=? AND row_no BETWEEN ? AND ?"):
                self.con.execute(sql, (fid, lo, hi))
            self.con.executemany("INSERT INTO outcomes VALUES(?,?,?,?)", outcomes)
            self.con.executemany("INSERT INTO problems VALUES(?,?,?,?,?,?,?,?)", problems)
        self._finish(job, write, len(rows))

    def _judge(self, p, f, ent, m, fixes, rows, refs, rows_with):
        """Decide what happens to each row, without writing anything. Returns (rows to load, outcomes, problems)."""
        fid, key = f["id"], ent["key"]
        near = {fld: _loose_index(ks) for fld, ks in refs.items()}
        good, outcomes, problems = [], [], []
        for n, raw in rows:
            fx = fixes.get(n, {})
            if "*" in fx:
                outcomes.append((fid, n, "skipped", fx["*"]["reason"]))
                continue
            data, bad, blanked = self._clean_row(p, ent, m, raw, fx)
            for fld, ks in refs.items():
                if fld not in bad and data[fld] and data[fld] not in ks:
                    bad[fld] = ("no_match", data[fld], f"{data[fld]} isn't a loaded {fld}", near[fld].get(_loose(data[fld])))
            if data[key] and not bad:
                same = rows_with(data[key])
                if len(same) > 1:
                    differ, unmoved = set(), [c for c in raw if c not in m["columns"].values()]
                    for o in same:
                        if o != n:
                            other = json.loads(self._one("SELECT data FROM raw_rows WHERE file_id=? AND row_no=?", fid, o)["data"])
                            d, b, _ = self._clean_row(p, ent, m, other, fixes.get(o, {}))
                            differ |= {m["columns"].get(k) or k for k in data if d[k] != data[k] or k in b}
                            # Also compare columns that aren't moved: they may show these are two real items.
                            differ |= {c for c in unmoved if clean.squash(raw[c]).casefold() != clean.squash(other[c]).casefold()}
                    if differ:
                        cols = [c for c in raw if c in differ] or sorted(differ)
                        bad[key] = ("conflicting_duplicate", data[key], f"rows {', '.join(map(str, same))} share {data[key]} but differ in {', '.join(cols)}", None)
                    elif n != same[0]:
                        outcomes.append((fid, n, "merged", f"identical to row {same[0]}"))
                        continue
            if bad:
                outcomes.append((fid, n, "held", None))
                problems += [(fid, n, fld, *b, m["columns"].get(fld)) for fld, b in bad.items()]
            else:
                outcomes.append((fid, n, "loaded", json.dumps(blanked) if blanked else None))
                good.append({"entity": f["entity"], "key": data[key], "file_id": fid, "row_no": n, "data": data})
        return good, outcomes, problems

    def preview(self, project):
        """Say what a load would do to the new system, by reading it and writing nothing, here or there."""
        self.target.recording = False
        try:
            return self._preview(project)
        finally:
            self.target.recording = True

    def _preview(self, project):
        p, out, keys = self.project(project), [], {}
        for f in self.files(p):
            if not self.latest(f["id"], True):
                raise Refused(f"the {f['entity']} mapping isn't approved")
            p, f, ent, m, fixes = self._context(f["id"])
            rows, by_key = self._raw(f["id"]), {}
            for n, raw in rows:
                k = None if "*" in fixes.get(n, {}) else self._clean_row(p, ent, m, raw, fixes.get(n, {}))[0][ent["key"]]
                if k:
                    by_key.setdefault(k, []).append(n)
            refs = {fld: keys.get(s["ref"].split(".")[0], set()) for fld, s in ent["fields"].items() if s.get("ref")}
            good, outcomes, problems = self._judge(p, f, ent, m, fixes, rows, refs, lambda k: by_key.get(k, []))
            stored, others = self.target.read(p["id"], f["entity"])
            have = {}
            for r in stored:
                have.setdefault(r["key"], r)
            taken = [r for r in good if r["key"] in others and r["key"] not in have]
            good = [r for r in good if r["key"] not in others or r["key"] in have]
            keys[f["entity"]] = {r["key"] for r in good}
            create = [{"id": r["key"], "row": r["row_no"]} for r in good if r["key"] not in have]
            update = [{"id": r["key"], "row": r["row_no"], "fields": differing(r["data"], old["data"])} for r in good if (old := have.get(r["key"]))
                      and (differing(r["data"], old["data"]) or (old["file_id"], old["row_no"]) != (f["id"], r["row_no"]))]
            remove = [{"id": r["key"]} for r in self.target.removals(p["id"], f["entity"], keys[f["entity"]], stored)]
            held = Counter(x[3] for x in problems) + Counter({"already_there": len(taken)} if taken else {})
            n = Counter(o[2] for o in outcomes)
            out.append({"entity": f["entity"], "rows": len(rows), "create": len(create), "update": len(update), "remove": len(remove),
                        "unchanged": len(good) - len(create) - len(update), "merged": n["merged"], "skipped": n["skipped"], "held": n["held"] + len(taken),
                        "held_by_reason": dict(held), "examples": {"create": create[:10], "update": update[:10], "remove": remove[:10]}})
        return {"project": p["name"], "new_system": self.target.where, "written": 0, "files": out}

    def run_numbers(self, p):
        """How the latest load went. These describe the work, so they aren't part of what is signed."""
        r = self._one("SELECT * FROM runs WHERE project_id=? ORDER BY started DESC LIMIT 1", p["id"])
        if r is None or r["finished"] is None:
            return None
        secs = max(r["finished"] - r["started"], 0.001)
        held = self._all("SELECT x.code, COUNT(DISTINCT x.file_id||':'||x.row_no) n FROM problems x JOIN files f ON f.id=x.file_id WHERE f.project_id=? GROUP BY x.code ORDER BY n DESC", p["id"])
        again = self._one("SELECT COALESCE(SUM(attempts-1),0) n FROM jobs WHERE project_id=? AND dedupe LIKE ? AND attempts>1", p["id"], f"{p['id']}:{r['run']}:%")["n"]
        return {"run": r["run"], "rows": r["rows"], "seconds": round(secs, 2), "rows_per_second": round(r["rows"] / secs, 1), "steps_repeated": again,
                "held_by_reason": {h["code"]: h["n"] for h in held}, **(self.target.counts(p["id"], r["run"]) if self.target.remote else {})}

    # ---- exceptions ----------------------------------------------------------
    def problems(self, project):
        p = self.project(project)
        return [dict(r) for r in self._all("SELECT f.entity,x.* FROM problems x JOIN files f ON f.id=x.file_id WHERE f.project_id=? "
                                           "ORDER BY f.entity,x.code,x.field,x.raw,x.row_no", p["id"])]

    def decide(self, actor, project, entity, row_nos, field, action, reason, value=None):
        """Record a person's answer for held rows. It takes effect on the next load."""
        self._person(actor)
        p = self.project(project)
        f, ent = self.file(p, entity), self.pack(p)["entities"][entity]
        if not (reason or "").strip():
            raise Refused("give a short reason, so the customer can check it later")
        if action not in ("set", "blank", "skip"):
            raise Refused("choose set, blank or skip")
        if not row_nos:
            raise Refused("choose at least one row")
        if action != "skip":
            spec = ent["fields"].get(field)
            if spec is None:
                raise Refused("unknown field")
            if action == "blank" and spec.get("required"):
                raise Refused(f"{field} is required, so it can't be blank")
            if action == "set":
                if field == ent["key"] and len(row_nos) > 1:
                    raise Refused("each row needs its own ID, so answer these one at a time")
                try:
                    if clean.clean(value, spec, date.fromisoformat(p["as_of"]), {"confirmed": True}, {v: v for v in spec.get("values", [])}) is None:
                        raise Refused("enter a value, or choose blank")
                except clean.Problem as e:
                    raise Refused(f"{e.message}. Write dates as YYYY-MM-DD") from None

        def go():
            for n in row_nos:
                found = {r["field"]: r["col"] for r in self._all("SELECT field,col FROM problems WHERE file_id=? AND row_no=?", f["id"], n)}
                if not found or action != "skip" and field not in found:
                    raise Refused(f"row {n} isn't waiting on this; reload the page")
                col = None if action == "skip" else found[field]
                if action != "skip" and col != self.latest(f["id"], True)["body"]["columns"].get(field):
                    raise Refused("the columns changed after this row was held; load again first")
                self.con.execute("INSERT INTO decisions(file_id,row_no,field,col,action,value,reason,by,at) VALUES(?,?,?,?,?,?,?,?,?)",
                                 (f["id"], n, None if action == "skip" else field, col, action, value, reason.strip(), actor.name, _now()))
            self._log(p["id"], actor, f"decided: {action}", f"{entity} rows {list(row_nos)[:20]} {field or ''} {value or ''}: {reason.strip()}")
        self._tx(go)

    def decisions(self, project):
        """Every answer now in force, newest first."""
        out = []
        for f in self.files(self.project(project)):
            if self.latest(f["id"], True):
                for mine in self._context(f["id"])[-1].values():
                    out += [{"entity": f["entity"], **dict(d)} for d in mine.values()]
        return sorted(out, key=lambda d: -d["id"])

    def take_back(self, actor, project, decision_id):
        """Withdraw one answer, so the row is judged afresh on the next load."""
        self._person(actor)
        p = self.project(project)

        def go():
            d = next((d for d in self.decisions(project) if d["id"] == decision_id), None)
            if d is None:
                raise Refused("that answer isn't in force any more; reload the page")
            self.con.execute("INSERT INTO decisions(file_id,row_no,field,col,action,reason,by,at) VALUES(?,?,?,?,'reopen',?,?,?)",
                             (d["file_id"], d["row_no"], d["field"], d["col"], "taken back", actor.name, _now()))
            self._log(p["id"], actor, "took back an answer", f"{d['entity']} row {d['row_no']} {d['field'] or ''}")
        self._tx(go)

    # ---- go-live checks ------------------------------------------------------
    def report(self, project):
        """Compare the customer's file with what the new system really holds, read back record by record."""
        p = self.project(project)
        pack, checks, sections, differences = self.pack(p), [], [], []

        def check(name, ok, detail):
            checks.append({"name": name, "ok": bool(ok), "detail": detail})
        left = {r["state"]: r["n"] for r in self._all("SELECT state,COUNT(*) n FROM jobs WHERE project_id=? GROUP BY state", p["id"])}
        v = self._version(p)
        fresh = self._one("SELECT 1 FROM jobs WHERE project_id=? AND dedupe LIKE ?", p["id"], f"{p['id']}:{v}:%") is not None
        check("Loading finished", set(left) == {"done"}, ", ".join(f"{n} {s}" for s, n in left.items() if s != "done") or ("all jobs done" if left else "not started"))
        check("The load used the latest approvals and decisions", fresh, "up to date" if fresh else "load again")
        fs = self.files(p)
        held_there = {f["entity"]: self.target.read(p["id"], f["entity"]) for f in fs}
        missing = [e for e in pack["entities"] if e not in {f["entity"] for f in fs}]
        check("Every expected file was added", not missing, "missing: " + ", ".join(missing) if missing else f"{len(fs)} files")
        for f in fs:
            e, ent = f["entity"], pack["entities"][f["entity"]]
            newest, m = self.latest(f["id"]), self.latest(f["id"], True)
            check(f"{e}: mapping approved", newest and newest["approved_by"], f"by {newest['approved_by']}" if newest and newest["approved_by"] else "not approved")
            raw = self._raw(f["id"])
            out = {r["row_no"]: r for r in self._all("SELECT * FROM outcomes WHERE file_id=?", f["id"])}
            n = Counter(r["outcome"] for r in out.values())
            stored, others = held_there[e]
            check(f"{e}: every source row is accounted for", set(out) == {k for k, _ in raw} and len(raw) == n["loaded"] + n["merged"] + n["held"] + n["skipped"],
                  f"{len(raw)} rows = {n['loaded']} loaded + {n['merged']} merged + {n['held']} held + {n['skipped']} skipped")
            if f["expected_rows"] is not None:
                check(f"{e}: row count matches the customer's count", len(raw) == f["expected_rows"], f"file has {len(raw)}, customer said {f['expected_rows']}")
            gone, extra, wrong = self._compare(p, f, ent, raw, out, stored) if m else ([], [], [])
            money = {}
            differences += [{"entity": e, **x} for x in gone + extra + wrong]
            check(f"{e}: the new system holds exactly the loaded rows", not gone and not extra,
                  f"{len(stored)} records found" + (f", {len(gone)} missing, {len(extra)} that shouldn't be there" if gone or extra else ""))
            check(f"{e}: no rows are waiting for a decision", not n["held"], f"{n['held']} held")
            check(f"{e}: stored values match the source", m and not wrong, f"{len(wrong)} differences in {len(stored)} records")
            if self.target.remote:
                twice = {r["key"] for r in stored} & others
                check(f"{e}: no ID is also used by a record this load didn't create", not twice, f"{len(twice)} shared IDs")
            for fld, s in ent["fields"].items():
                if s.get("ref"):
                    have = {r["key"] for r in held_there.get(s["ref"].split(".")[0], ([], set()))[0]}
                    lost = sum(1 for r in stored if (link := r["data"].get(fld)) and not (isinstance(link, str) and link in have))
                    check(f"{e}: every {fld} points to a loaded record", not lost, f"{lost} broken links")
                if s["type"] == "money" and m and m["body"]["columns"].get(fld):
                    money[fld] = f"{sum((_amount(r['data'].get(fld)) for r in stored), Decimal(0)):,.2f}"
            blanked = Counter(x for r in out.values() if r["outcome"] == "loaded" and r["detail"] for x in json.loads(r["detail"]))
            unused = [c for c in json.loads(f["columns"]) if not m or c not in m["body"]["columns"].values()]
            sections.append({"entity": e, "file": f["name"], "sha256": f["sha256"], "rows": len(raw), "outcomes": dict(n), "money": money,
                             "blanked": dict(blanked), "unused_columns": unused, "above": json.loads(f["above"]),
                             "unlinked": {fld: sum(not r["data"].get(fld) for r in stored) for fld, s in ent["fields"].items() if s.get("ref")}})
        digest = _digest([v, checks, sections, differences])
        s = self._one("SELECT * FROM signoffs WHERE project_id=? ORDER BY rowid DESC LIMIT 1", p["id"])
        return {"project": p["name"], "as_of": p["as_of"], "go": all(c["ok"] for c in checks), "checks": checks, "files": sections,
                "differences": differences[:200], "run": self.run_numbers(p), "new_system": self.target.where,
                "digest": digest, "signed_off": dict(s) if s and s["digest"] == digest else None}

    def _compare(self, p, f, ent, raw, out, stored):
        """Work every loaded row out again from the customer's file and compare each field. Returns (missing, extra, different)."""
        _, _, _, body, fixes = self._context(f["id"])
        src, got, gone, extra, wrong = dict(raw), {}, [], [], []
        for r in stored:
            got.setdefault((r["file_id"], r["row_no"]), []).append(r)
        for n in sorted(k for k, r in out.items() if r["outcome"] == "loaded"):
            want, bad, _ = self._clean_row(p, ent, body, src[n], fixes.get(n, {})) if n in src else ({}, True, None)
            found = got.pop((f["id"], n), [])
            if not found:
                gone.append({"what": "missing", "row": n, "id": want.get(ent["key"]), "fields": []})
                continue
            extra += [{"what": "extra", "row": n, "id": r["key"], "fields": []} for r in found[1:]]
            fields = sorted(want) if bad else differing(want, found[0]["data"]) + ([ent["key"]] if found[0]["key"] != want[ent["key"]] else [])
            if fields:
                wrong.append({"what": "different", "row": n, "id": found[0]["key"], "fields": fields})
        extra += [{"what": "extra", "row": r["row_no"], "id": r["key"], "fields": []} for rs in got.values() for r in rs]
        return gone, extra, wrong

    def sign_off(self, actor, project, digest):
        self._person(actor)
        p = self.project(project)
        before = self._state(p)
        r = self.report(project)
        if r["digest"] != digest:
            raise Refused("the report changed since you opened it; read it again")
        if not r["go"]:
            raise Refused("some checks still fail")

        def go():
            if self._state(p) != before:
                raise Refused("the project changed while the report was being checked; read it again")
            self.con.execute("INSERT INTO signoffs VALUES(?,?,?,?)", (p["id"], digest, actor.name, _now()))
            self._log(p["id"], actor, "signed off", digest)
        self._tx(go)

    def _state(self, p):
        """Everything on this side that a report depends on: decisions, mappings, and each step's state."""
        steps = [tuple(j) for j in self.con.execute("SELECT id,state,token FROM jobs WHERE project_id=? ORDER BY id", (p["id"],))]
        return _digest([self._version(p), [(self.latest(f["id"]) or {}).get("digest") for f in self.files(p)], steps])

    def _undo(self, job, before_finish):
        p = self._one("SELECT * FROM projects WHERE id=?", job["project_id"])
        self.target.remove_project(p["id"], job["token"], list(self.pack(p)["entities"]))
        before_finish()

        def write():
            self._forget(p)
            self.con.execute("INSERT INTO log(at,project_id,actor,action,detail) VALUES(?,?,?,'undid load',?)", (_now(), p["id"], job["payload"]["by"], REMOVED.format("every record")))  # no number: a worker that was killed may have removed some
        jobs.finish(self.con, job, write)

    def _forget(self, p):
        for sql in ("DELETE FROM outcomes WHERE file_id=?", "DELETE FROM problems WHERE file_id=?", "DELETE FROM keys WHERE file_id=?"):
            self.con.executemany(sql, self.con.execute("SELECT id FROM files WHERE project_id=?", (p["id"],)).fetchall())

    def undo_load(self, actor, project):
        """Take this project's records back out of the new system. The customer's rows stay here.

        Over HTTP this can be slow or be cut short, so it is queued and a worker finishes it. Returns the count when it's done at once, else None.
        """
        self._person(actor)
        p = self.project(project)

        def go():
            self.con.execute("UPDATE token_seq SET value=value+1")
            token = self._one("SELECT value FROM token_seq")["value"]
            self.con.execute("DELETE FROM jobs WHERE project_id=? AND state!='done'", (p["id"],))
            if self.target.remote:
                stage = self._one("SELECT COALESCE(MAX(stage),0) m FROM jobs WHERE project_id=?", p["id"])["m"] + 1
                jobs.enqueue(self.con, p["id"], "undo", {"by": f"person:{actor.name}"}, f"{p['id']}:{self._version(p)}:undo:{token}", stage)
                self._log(p["id"], actor, "asked to undo load")
                return None
            self._forget(p)
            n = self.target.remove_project(p["id"], token)
            self._log(p["id"], actor, "undid load", REMOVED.format(f"{n} records"))
            return n
        return self._tx(go)


def _other_unit(col, spec):
    """The unit a column name mentions when it isn't the one this field is kept in, e.g. 'PM Interval (weeks)'."""
    seen = set(mapping.words(col).split()) | {c for c in col if c in "€£¥"}
    bad = next((w for w in sorted(seen) if w in spec.get("wrong_units", []) or spec["type"] == "money" and w in "€£¥"), None)
    if bad:
        return bad
    if spec["type"] == "money" and re.search(r"\$[km]\b", col, re.I):
        return re.search(r"\$[km]\b", col, re.I)[0]
    return None


def _amount(x):
    """A stored amount, or nothing if the new system mangled it. The field check reports that record."""
    try:
        x = Decimal(str(x))
    except ArithmeticError:
        return Decimal(0)
    return x if x.is_finite() else Decimal(0)


def _loose(k):
    return "".join(ch for ch in k if ch.isalnum()).lstrip("0")


def _loose_index(keys):
    """For hints only: ignore dashes and leading zeros, and drop anything that then collides."""
    seen = {}
    for k in keys:
        seen.setdefault(_loose(k), set()).add(k)
    return {a: next(iter(b)) for a, b in seen.items() if len(b) == 1}
