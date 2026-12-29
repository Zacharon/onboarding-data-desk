"""The page a person uses: review columns, answer questions about held rows, sign off.

The startup link grants access for the server session. Anyone with the link
can use the page, so it cannot establish who is making a request.
"""
import hmac
import html
import json
import re
import secrets
import tempfile
import threading
import time
from email.parser import BytesParser
from email.policy import HTTP
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import groupby
from pathlib import Path
from socketserver import TCPServer
from types import SimpleNamespace
from urllib.parse import parse_qs, quote, unquote, urlsplit

from . import web_atlas, worker
from .core import Desk, Person, Refused, packs
from .readers import MAX_BYTES, BadFile
from .target import TargetError

CSS = """
:root{--ink:#1d2422;--soft:#5b6663;--line:#d5dbd8;--paper:#fff;--ground:#f3f5f3;--go:#17633f;--goS:#e2f1e8;--stop:#9a2f1d;--stopS:#fae9e4;--look:#7a5200;--lookS:#fbf0d7;--act:#1f4e79}
@media(prefers-color-scheme:dark){:root{--ink:#e6ebe8;--soft:#a3aeaa;--line:#39423f;--paper:#1c2220;--ground:#141917;--go:#7fd3a5;--goS:#1c3629;--stop:#f2a08d;--stopS:#40221b;--look:#eac06a;--lookS:#3a2e14;--act:#9cc7ef}}
*{box-sizing:border-box}body{margin:0;background:var(--ground);color:var(--ink);font:16px/1.5 "Segoe UI",system-ui,sans-serif}
header{background:var(--paper);border-bottom:1px solid var(--line)}header div,main{max-width:1080px;margin:auto;padding:14px 20px}
nav{display:flex;flex-wrap:wrap;gap:4px 18px}nav a[aria-current]{color:var(--ink);font-weight:600;text-decoration:none}
a{color:var(--act)}h1{font-size:1.5rem;margin:18px 0 4px;text-wrap:balance}h2{font-size:1.1rem;margin:0 0 8px}p{margin:6px 0;max-width:70ch}.soft{color:var(--soft)}
section{background:var(--paper);border:1px solid var(--line);border-radius:6px;padding:16px 18px;margin:16px 0}
.wide{overflow-x:auto}table{border-collapse:collapse;width:100%}th{text-align:left;font-weight:600;color:var(--soft);font-size:.875rem}td,th{padding:8px 10px 8px 0;border-top:1px solid var(--line);vertical-align:top}tr:first-child th{border-top:0}
td small,.small{font-size:.875rem;color:var(--soft)}code{font:.9em Consolas,monospace;background:var(--ground);padding:1px 4px;border-radius:3px;overflow-wrap:anywhere}
.tag{display:inline-block;padding:1px 8px;border-radius:4px;font-size:.875rem;font-weight:600;white-space:nowrap}.ok{color:var(--go);background:var(--goS)}.bad{color:var(--stop);background:var(--stopS)}.look{color:var(--look);background:var(--lookS)}
select,input,button{font:inherit;color:inherit;background:var(--paper);border:1px solid var(--soft);border-radius:5px;padding:7px 10px;min-height:40px;max-width:100%}
button{cursor:pointer;font-weight:600}button.main{background:var(--act);border-color:var(--act);color:var(--paper)}:focus-visible{outline:3px solid var(--act);outline-offset:2px}
form.row,.row{display:flex;flex-wrap:wrap;gap:10px;align-items:end}label{display:block;font-size:.875rem;font-weight:600}label>*{display:block;font-weight:400;font-size:1rem;margin-top:3px}
.note{border-left:4px solid var(--look);background:var(--lookS);padding:10px 14px;margin:12px 0}.err{border-color:var(--stop);background:var(--stopS)}.big{font-size:1.5rem;font-weight:700;margin:0}
.ticks{flex-basis:100%}label.tick{display:flex;gap:8px;align-items:start;padding:5px 0}label.tick>*{margin:0}label.tick input{min-height:0;margin-top:5px}
.field-label{display:none}
@media(max-width:760px){
  .mapping,.mapping tbody,.mapping tr,.mapping td{display:block}
  .mapping thead{position:absolute;width:1px;height:1px;overflow:hidden;clip-path:inset(50%)}
  .mapping tr+tr{border-top:1px solid var(--line);margin-top:16px;padding-top:12px}
  .mapping td{border:0;padding:4px 0;overflow-wrap:anywhere}
  .mapping select{width:100%;min-height:44px}
  .mapping .field-label{display:block;font-size:.875rem;font-weight:600;color:var(--soft);margin-bottom:3px}
  .mapping td:first-child b{font-size:1.1rem}
  .mapping .tag{white-space:normal}
  .mapping td:last-child br{display:none}
  .mapping td:last-child small{margin-left:6px}
}
details summary{cursor:pointer;padding:4px 0}pre{font:.85rem/1.45 Consolas,monospace;white-space:pre-wrap;overflow-wrap:anywhere;background:var(--ground);padding:10px}.sent td:last-child{min-width:18rem}@media print{header,form{display:none}body{background:#fff}section{break-inside:avoid}}
"""
CODES = {"missing": "Required cell is blank", "ambiguous_date": "Date can be read two ways", "partial_date": "Date has no day", "bad_date": "Not a real date",
         "future_date": "Date is in the future", "bad_amount": "Amount isn't clear", "bad_number": "Number isn't clear", "out_of_range": "Number is out of range",
         "unknown_value": "Word isn't on the list", "damaged_id": "ID was damaged by a spreadsheet", "conflicting_duplicate": "Two different rows share an ID",
         "no_match": "Points to a record that isn't loaded", "wrong_order": "Dates are in the wrong order", "swapped_date": "Day and month may be switched", "placeholder_date": "Date looks like a stand-in for “none”",
         "broken_cell": "Cell was damaged by a spreadsheet", "ditto": "Means “same as above”", "footer_row": "Looks like a total or note", "repeated_header": "Repeats the column names",
         "heading_row": "May be a heading", "unclear_unit": "Unit isn’t clear", "vendor_rejected": "The new system refused this row",
         "already_there": "The new system already has this ID", "too_big": "The new system says this row is too large"}
ORDERS = [("", "Choose…"), ("mdy", "Month first (3/4 is March 4)"), ("dmy", "Day first (3/4 is 3 April)"), ("hold", "Mixed: hold unclear dates")]


def e(x):
    return html.escape("" if x is None else str(x))


def nice(x):
    return x.replace("_", " ").capitalize()


def say(text):
    """Turn a message from the core into a sentence: asset_tag becomes asset tag."""
    text = re.sub(r"\b([a-z]+(?:_[a-z]+)+)\b", lambda m: m[1].replace("_", " "), text)
    return text[:1].upper() + text[1:]


def options(pairs, chosen):
    return "".join(f'<option value="{e(v)}"{" selected" if v == (chosen or "") else ""}>{e(t)}</option>' for v, t in pairs)


def tag(kind, text):
    return f'<span class="tag {kind}">{e(text)}</span>'


class Server(ThreadingHTTPServer):
    def server_bind(self):
        TCPServer.server_bind(self)  # the usual one also looks up this computer's name, which can take a second
        self.server_name, self.server_port = self.server_address[:2]


class App:
    def __init__(self, folder, operator, port=0, host="127.0.0.1", public_port=None):
        self.folder, self.person, self.key, self.form = folder, Person(operator), secrets.token_urlsafe(24), secrets.token_urlsafe(24)
        self.worker = None
        app = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                app.handle(self, None)

            def do_POST(self):
                app.handle(self, self.rfile)

            def log_message(self, *_):
                pass
        self.server = Server((host, port), Handler)
        self.port = public_port or self.server.server_address[1]
        self.link = f"http://127.0.0.1:{self.port}/?key={self.key}"

    def start_worker(self):
        self.worker = threading.Thread(target=worker.work, args=(self.folder, "web-worker"), daemon=True)
        self.worker.start()

    # ---- request handling ----------------------------------------------------
    def send(self, h, code, body="", headers=(), kind="text/html; charset=utf-8"):
        data = body if isinstance(body, bytes) else body.encode()
        h.send_response(code)
        for k, v in [("Content-Type", kind), ("Content-Length", str(len(data))), ("Cache-Control", "no-store"),
                     ("X-Content-Type-Options", "nosniff"), ("Referrer-Policy", "no-referrer"),
                     ("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"), *headers]:
            h.send_header(k, v)
        h.end_headers()
        h.wfile.write(data)

    def handle(self, h, body):
        try:
            self.answer(h, body)
        except (ConnectionError, TimeoutError):
            pass  # the browser went away
        except Exception as x:
            print(f"page failed: {type(x).__name__}: {x}", flush=True)
            self.send(h, 500, self.shell("Something went wrong", "<h1>Something went wrong</h1><p>Nothing was saved. The window that started this desk has the details.</p><p><a href='/'>All projects</a></p>"))

    def answer(self, h, body):
        url = urlsplit(h.path)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        if h.headers.get("Host") not in (f"127.0.0.1:{self.port}", f"localhost:{self.port}"):
            return self.send(h, 421, "This page only answers on this computer.")
        if hmac.compare_digest(query.get("key", "").encode(), self.key.encode()):
            return self.send(h, 303, "", [("Location", "/"), ("Set-Cookie", f"desk={self.key}; HttpOnly; SameSite=Strict; Path=/")])
        cookie = SimpleCookie(h.headers.get("Cookie", "")).get("desk")
        if not cookie or not hmac.compare_digest(cookie.value.encode(), self.key.encode()):
            return self.send(h, 403, "Open the link printed in the window that started this desk.")
        desk = Desk(self.folder)
        desk.target.tries, desk.target.patience = 3, 15  # a person is waiting for this page
        try:
            parts = [unquote(x) for x in url.path.split("/") if x]
            if body is not None:
                size = h.headers.get("Content-Length", "")
                if not size.isdecimal():
                    return self.send(h, 411, "The form has no size.")
                size = int(size)
                if size > MAX_BYTES + 100_000:
                    return self.send(h, 413, "That file is too large.")
                fields, upload = self.read_form(h, body.read(size))
                if not hmac.compare_digest(fields.get("form", [""])[0].encode(), self.form.encode()):
                    return self.send(h, 403, "This form is out of date. Go back and reload the page.")
                try:
                    where = self.act(desk, parts, fields, upload)
                except (Refused, BadFile, TargetError, ValueError) as x:
                    back = "/" + "/".join(quote(a, safe="") for a in parts[:-1])
                    return self.send(h, 303, "", [("Location", f"{back}?error={quote(str(x))}")])
                return self.send(h, 303, "", [("Location", where)])
            try:
                if parts[2:4] == ["atlas", "file"] and len(parts) == 5 and parts[0] == "p":
                    return self.send(h, 200, web_atlas.file(desk, self.person, parts[1], parts[4]), [("Content-Disposition", f'attachment; filename="{parts[4]}"')],
                                     "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
                return self.send(h, 200, self.page(desk, parts, query))
            except Refused as x:
                return self.send(h, 404, self.shell("Not found", f"<h1>Not found</h1><p>{e(x)}</p><p><a href='/'>All projects</a></p>"))
            except TargetError as x:
                return self.send(h, 503, self.shell("The new system didn’t answer", f"<h1>The new system didn’t answer</h1><p>{e(say(str(x)))}.</p><p>Nothing was changed. Reload this page to try again.</p>", *parts[1:2]))
        finally:
            desk.close()

    @staticmethod
    def read_form(h, raw):
        kind = h.headers.get("Content-Type", "")
        if not kind.startswith("multipart/form-data"):
            return parse_qs(raw.decode(), keep_blank_values=True), None
        msg = BytesParser(policy=HTTP).parsebytes(b"Content-Type: " + kind.encode() + b"\r\n\r\n" + raw)
        fields, upload = {}, None
        for part in msg.iter_parts():
            name = part.get_param("name", header="content-disposition")
            if part.get_filename():
                upload = (re.sub(r"[^\w .()&+-]", "_", part.get_filename().replace("\\", "/").split("/")[-1])[-120:].strip(" .") or "file", part.get_payload(decode=True))
            elif name:
                fields.setdefault(name, []).append(part.get_payload(decode=True).decode())
        return fields, upload

    # ---- actions -------------------------------------------------------------
    def act(self, d, parts, f, upload):
        def one(k, default=""):
            return f.get(k, [default])[0]
        if parts == ["new"]:
            p = d.create(self.person, one("name"), one("pack", "facility"))
            return f"/p/{quote(p['name'], safe='')}"
        if len(parts) < 3 or parts[0] != "p":
            raise Refused("unknown action")
        _, name, *rest = parts
        home = f"/p/{quote(name, safe='')}"
        if rest == ["add"]:
            if not upload:
                raise Refused("choose a file first")
            with tempfile.TemporaryDirectory() as t:
                path = Path(t) / upload[0]
                path.write_bytes(upload[1])
                d.add_file(self.person, name, one("entity"), path, int(one("expected")) if one("expected").strip() else None)
            d.suggest(self.person, name, one("entity"))
            return f"{home}/map/{one('entity')}"
        if rest[0] == "map" and rest[2:] == ["save"]:
            entity = rest[1]
            file = d.file(d.project(name), entity)
            last = d.latest(file["id"])
            if last["digest"] != one("seen"):
                raise Refused("the mapping changed since you opened it; review it again")
            picks = {k[4:]: v[0] for k, v in f.items() if k.startswith("col:")}
            dates, values = {}, {}
            for k, v in f.items():
                if k.startswith("order:"):
                    dates[k[6:]] = {"order": v[0] or None, "excel_serial": one("serial:" + k[6:]) == "yes"}
                elif k.startswith("val:"):
                    _, field, word = k.split(":", 2)
                    values.setdefault(field, {})[word] = v[0] or None
            # A changed column brings its own dates and words, so the old answers for it don't apply.
            same = {k for k in picks if (picks[k] or None) == last["body"]["columns"].get(k)}
            m = d.edit(self.person, name, entity, picks, {k: v for k, v in dates.items() if k in same}, {k: v for k, v in values.items() if k in same})
            if one("do") == "approve":
                if len(same) != len(picks):
                    raise Refused("you changed a column, so it's saved but not approved; check the new date and word choices, then approve")
                d.approve(self.person, name, entity, m["digest"])
                return home
            return f"{home}/map/{entity}?saved=1"
        if rest == ["load"]:
            d.start_load(self.person, name, one("again") == "yes")
            self.start_worker()
            return home
        if rest == ["held", "decide"]:
            d.decide(self.person, name, one("entity"), [int(x) for x in f.get("row", [])], one("field"), one("action"), one("reason"), one("value"))
            return f"{home}/held?saved=1"
        if rest == ["held", "undo"]:
            d.take_back(self.person, name, int(one("id")))
            return f"{home}/held?saved=1"
        if rest == ["report", "sign"]:
            d.sign_off(self.person, name, one("seen"))
            return f"{home}/report"
        if rest == ["report", "undo"]:
            if one("sure") != "yes":
                raise Refused("tick the box to confirm you want to take the records back out")
            d.undo_load(self.person, name)
            if d.target.remote:
                self.start_worker()
            return home
        if rest[0] == "atlas":
            if web_atlas.act(d, self.person, name, rest, one):
                self.start_worker()
            return f"{home}/atlas"
        raise Refused("unknown action")

    # ---- pages ---------------------------------------------------------------
    def shell(self, title, body, name=None, here=None, refresh=False):
        nav = ""
        if name:
            base = f"/p/{quote(name, safe='')}"
            nav = "<nav aria-label='Project'>" + "".join(
                f'<a href="{base}{path}"{" aria-current=page" if here == path else ""}>{t}</a>' for path, t in [("", "Overview"), ("/held", "Held rows"), ("/report", "Go-live report"), ("/atlas", "Send to Atlas CMMS")]) + "</nav>"
        return (f"<!doctype html><html lang=en><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
                f"{'<meta http-equiv=refresh content=2>' if refresh else ''}<title>{e(title)}</title><style>{CSS}</style>"
                f"<header><div class=row style='justify-content:space-between;align-items:center'><a href='/'>All projects</a>{nav}</div></header><main>{body}</main></html>")

    def form_open(self, action, extra=""):
        return f'<form method=post action="{action}" {extra}><input type=hidden name=form value="{self.form}">'

    def page(self, d, parts, q):
        flash = f"<p class='note err' role=alert>{e(say(q['error']))}.</p>" if q.get("error") else ("<p class=note role=status>Saved.</p>" if q.get("saved") else "")
        if not parts:
            rows = "".join(f"<tr><td><a href='/p/{quote(p['name'], safe='')}'>{e(p['name'])}</a><td>{e(p['as_of'])}" for p in d._all("SELECT * FROM projects ORDER BY id DESC"))
            table = f"<section><table><tr><th>Project<th>Started{rows}</table></section>" if rows else ""
            kinds = options([(k, v["title"]) for k, v in packs().items()], "facility")
            return self.shell("Projects", f"<h1>Projects</h1>{flash}{table}<section><h2>Start a project</h2>{self.form_open('/new', 'class=row')}"
                              f"<label>Customer name<input name=name required></label><label>What they keep track of<select name=pack>{kinds}</select></label><button class=main>Create project</button></form></section>")
        if parts[0] != "p" or len(parts) < 2:
            raise Refused("that page doesn't exist")
        name, rest = parts[1], parts[2:]
        p = d.project(name)
        base = f"/p/{quote(name, safe='')}"
        if not rest:
            return self.overview(d, p, base, flash)
        if rest[0] == "map" and len(rest) == 2:
            return self.mapping(d, p, rest[1], base, flash)
        if rest == ["held"]:
            return self.held(d, p, base, flash)
        if rest == ["report"]:
            return self.report(d, p, base, flash)
        if rest == ["preview"]:
            return self.preview(d, p, base)
        if rest == ["atlas"]:
            return self.atlas(d, p, base, flash)
        raise Refused("that page doesn't exist")

    def atlas(self, d, p, base, flash):
        ui = SimpleNamespace(e=e, tag=tag, say=say, form=lambda path, inside: f"{self.form_open(f'{base}/{path}')}{inside}</form>")
        body, busy = web_atlas.page(ui, d, p, base, flash)
        if busy and not (self.worker and self.worker.is_alive()):
            self.start_worker()
        return self.shell("Send to Atlas CMMS", body, p["name"], "/atlas", refresh=busy)

    def overview(self, d, p, base, flash):
        pack, files, out, ready = d.pack(p), {f["entity"]: f for f in d.files(p)}, [], True
        for ent in pack["entities"]:
            f = files.get(ent)
            if not f:
                ready = False
                out.append(f"<section><h2>{nice(ent)}</h2>{self.form_open(base + '/add', 'class=row enctype=multipart/form-data')}<input type=hidden name=entity value={ent}>"
                           "<label>File (.csv or .xlsx)<input type=file name=file accept='.csv,.tsv,.txt,.xlsx' required></label>"
                           "<label>Rows the customer expects<input name=expected inputmode=numeric pattern='[0-9]*' placeholder=Optional></label><button>Add file</button></form></section>")
                continue
            m = d.latest(f["id"])
            okd = bool(m and m["approved_by"])
            ready &= okd
            n = d._one("SELECT COUNT(*) n FROM raw_rows WHERE file_id=?", f["id"])["n"]
            look = sum(s["check"] for s in (m or {"body": {"suggested": {}}})["body"]["suggested"].values())
            state = tag("ok", f"Columns approved by {m['approved_by']}") if okd else tag("look", "Columns need your review")
            out.append(f"<section><h2>{nice(ent)}</h2><p>{e(f['name'])}, {n:,} rows</p><p>{state}</p><p><a href='{base}/map/{ent}'>{'See the columns' if okd else 'Review the columns'}</a>"
                       f"{'' if okd or not look else f' <span class=small>({look} need a closer look)</span>'}</p></section>")
        states = {r["state"]: r["n"] for r in d._all("SELECT state,COUNT(*) n FROM jobs WHERE project_id=? GROUP BY state", p["id"])}
        busy = any(states.get(s) for s in ("queued", "running")) and not states.get("failed")
        held = d._one("SELECT COUNT(DISTINCT x.file_id||':'||x.row_no) n FROM problems x JOIN files f ON f.id=x.file_id WHERE f.project_id=?", p["id"])["n"]
        load, undoing = "", d.undoing(p["id"])
        if busy:
            if not (self.worker and self.worker.is_alive()):
                self.start_worker()
            total = sum(states.values())
            late = d._one("SELECT error FROM jobs WHERE project_id=? AND state='queued' AND error IS NOT NULL AND run_after>? ORDER BY run_after DESC", p["id"], time.time() + 60)
            wait = f"<p>Waiting: {e(late['error'].split(': ', 1)[-1])}.</p>" if late else ""
            load = f"<section><h2>{'Taking the records out' if undoing else 'Loading'}</h2><p role=status>{states.get('done', 0)} of {total} steps done. This page updates by itself.</p>{wait}</section>"
        elif undoing:  # whatever else has changed since, this has to be finished before anything can be loaded
            err = d._one("SELECT error FROM jobs WHERE project_id=? AND state='failed'", p["id"])["error"]
            load = (f"<section><h2>Taking the records out</h2><p class='note err'>A step failed {tag('bad', 'Stopped')}<br>{e(err)}<br>Trying again carries on from there. Nothing can be loaded until this is finished.</p>"
                    f"{self.form_open(base + '/report/undo')}<input type=hidden name=sure value=yes><button class=main>Finish taking the records out</button></form></section>")
        elif ready:
            msg = f"<p>{held:,} rows are held. <a href='{base}/held'>Answer the questions</a>, then load again.</p>" if held else ""
            if states.get("failed"):
                err = d._one("SELECT error FROM jobs WHERE project_id=? AND state='failed'", p["id"])["error"]
                msg = f"<p class='note err'>A step failed {tag('bad', 'Stopped')}<br>{e(err)}<br>Loading again retries it. Nothing is loaded twice.</p>"
            again = "<input type=hidden name=again value=yes>" if states and d.target.remote and not states.get("failed") else ""
            where = f"<p>Loads into <code>{e(d.target.where)}</code></p>" if d.target.remote else ""
            load = (f"<section><h2>Load into the new system</h2>{where}{msg}<p><a href='{base}/preview'>See what a load would change</a> before anything is written.</p>"
                    f"{self.form_open(base + '/load')}{again}<button class=main>{'Load again' if states else 'Load'}</button></form></section>")
        return self.shell(p["name"], f"<h1>{e(p['name'])}</h1>{flash}{''.join(out)}{load}", p["name"], "", refresh=busy)

    def mapping(self, d, p, ent, base, flash):
        f, fields = d.file(p, ent), d.pack(p)["entities"].get(ent, {"fields": {}})["fields"]
        m = d.latest(f["id"])
        if not m:
            d.suggest(self.person, p["name"], ent)
            m = d.latest(f["id"])
        b, cols = m["body"], json.loads(f["columns"])
        sample = [r for _, r in d._raw(f["id"])[:200]]

        def show(c):
            seen = []
            for r in sample:
                v = str(r[c]).strip()
                if v and v not in seen:
                    seen.append(v)
            return " ".join(f"<code>{e(v[:32])}</code>" for v in seen[:3])
        rows = []
        # Fields nobody found a column for come first, then the unsure ones: a missed column is the easiest mistake to overlook.
        for k, s in sorted(fields.items(), key=lambda kv: (bool(b["suggested"].get(kv[0], {}).get("column")), not b["suggested"].get(kv[0], {}).get("check", True))):
            sg, c = b["suggested"].get(k, {}), b["columns"].get(k)
            why = ("Two suggesters agree" if sg and not sg["check"] else f"AI says {sg.get('model') or 'nothing fits'}, name rules say {sg.get('rules') or 'nothing fits'}" if sg.get("model") or m["suggester"].startswith("rules + ") else "From name rules only" if sg.get("rules") else "No column found by name")
            mark = tag("ok", "Likely") if sg and not sg["check"] else tag("look", "Check")
            extra = ""
            if k in b["dates"]:
                x = b["dates"][k]
                extra = (f"<label style='margin-top:8px'>How dates are written<select name='order:{k}'>{options(ORDERS, x['order'])}</select></label><small>{e(x['why'][:1].upper() + x['why'][1:])}.</small>"
                         + (f"<label style='margin-top:6px'><span><input type=checkbox name='serial:{k}' value=yes {'checked' if x['excel_serial'] else ''} style='min-height:0'> Read spreadsheet day numbers as dates</span></label>"))
            for word, v in b["values"].get(k, {}).items():
                extra += f"<label style='margin-top:6px'>“{e(word)}” means<select name='val:{k}:{e(word)}'>{options([('', 'Hold these rows')] + [(a, nice(a)) for a in s['values']], v)}</select></label>"
            examples = show(c) if c else ""
            rows.append(
                f"<tr role=row><td role=cell><b>{nice(k)}</b>{' (required)' if s.get('required') else ''}<br><small>{e(s['about'])}</small>"
                f"<td role=cell><span class=field-label aria-hidden=true>Customer’s column</span>"
                f"<select name='col:{k}' aria-label='Column for {nice(k)}'>{options([('', 'Leave empty')] + [(c2, c2) for c2 in cols], c)}</select>{extra}"
                f"<td role=cell><span class=field-label aria-hidden=true>Examples</span>{examples or '<small>No sample values</small>'}"
                f"<td role=cell>{mark}<br><small>{e(why)}</small>")
        unused = [c for c in cols if c not in b["columns"].values()]
        notes = "".join(f"<p class=note>{e(say(n))}.</p>" for n in b["notes"])
        done = f"<p>{tag('ok', 'Approved by ' + m['approved_by'])} Saving a change means approving again.</p>" if m["approved_by"] else ""
        return self.shell(f"{nice(ent)} columns", f"<h1>{nice(ent)} columns</h1><p class=soft>Match each field in the new system to a column in {e(f['name'])}. The ones to check come first.</p>{flash}{done}{notes}"
                          f"{self.form_open(f'{base}/map/{ent}/save')}<input type=hidden name=seen value={m['digest']}><section class=wide><table class=mapping role=table aria-label='Column matches'>"
                          "<thead role=rowgroup><tr role=row><th role=columnheader scope=col>New system<th role=columnheader scope=col>Customer’s column"
                          "<th role=columnheader scope=col>Examples<th role=columnheader scope=col>Suggestion</thead>"
                          f"<tbody role=rowgroup>{''.join(rows)}</tbody></table></section>"
                          f"<section><h2>Columns that won’t be moved</h2><p>{', '.join(f'<code>{e(c)}</code>' for c in unused) or 'None. Every column is used.'}</p></section>"
                          "<div class=row><button class=main name=do value=approve>Approve these columns</button><button name=do value=save>Save without approving</button></div></form>", p["name"])

    def held(self, d, p, base, flash):
        out, pack = [], d.pack(p)
        first = next(iter(pack["entities"]))
        items = [x for x in d.problems(p["name"])]
        waiting = [x for x in items if x["code"] == "no_match" and not x["hint"]]
        for (ent, code, field, raw), g in groupby(items, key=lambda x: (x["entity"], x["code"], x["field"], x["raw"])):
            g = list(g)
            spec, one_by_one = pack["entities"][ent]["fields"][field], field == pack["entities"][ent]["key"]
            nums = ", ".join(str(x["row_no"]) for x in g[:12]) + (f" and {len(g) - 12} more" if len(g) > 12 else "")
            hint = f"<p>Closest match: <code>{e(g[0]['hint'])}</code></p>" if g[0]["hint"] else ""
            box = (f"<select name=value>{options([('', 'Choose…')] + [(v, nice(v)) for v in spec['values']], '')}</select>" if spec["type"] == "enum"
                   else f"<input name=value value=\"{e(g[0]['hint'] or '')}\" placeholder=\"{'YYYY-MM-DD' if spec['type'] == 'date' else ''}\">")
            acts = [("set", "Use this value")] + ([] if spec.get("required") else [("blank", "Leave the field empty")]) + [("skip", "Don’t load the row")]
            out.append((list(pack["entities"]).index(ent), code == "no_match" and not g[0]["hint"], -len(g), f"<section><h2>{e(CODES.get(code, code))}: {nice(field)} {f'<code>{e(raw)}</code>' if raw else ''}</h2><p>{e(say(g[0]['message']))}.</p>{hint}"
                        f"<p class=small>{nice(ent)}, {'row' if len(g) == 1 else f'{len(g)} rows:'} {nums}</p>{self.form_open(base + '/held/decide', 'class=row')}<input type=hidden name=entity value={ent}><input type=hidden name=field value={field}>"
                        + (self.pick_rows(d, g) if one_by_one else "".join(f"<input type=hidden name=row value={x['row_no']}>" for x in g)) +
                        f"<label>Decision<select name=action>{options(acts[::-1] if one_by_one else acts, 'skip' if one_by_one else 'set')}</select></label><label>Value{box}</label><label>Reason<input name=reason required placeholder='Who confirmed it, or why'></label><button>{'Save for the ticked rows' if one_by_one else f"Save for {len(g)} {'row' if len(g) == 1 else 'rows'}"}</button></form></section>"))
        # In the pack's order, so equipment comes first: fixing it clears most work order rows.
        shown = [t[-1] for t in sorted(out, key=lambda t: t[:3])]
        n = len({(x["entity"], x["row_no"]) for x in items})
        intro = (f"<p>{n:,} rows weren’t loaded because something in them isn’t clear. Answers take effect the next time you load.</p>"
                 + (f"<p class=note>{len(waiting):,} of these problems are rows that point to a record in {nice(first).lower()} that isn’t loaded. Fix the {nice(first).lower()} rows first, load again, and many will clear.</p>" if waiting else "")) if items else "<p>No rows are held.</p>"
        gave = d.decisions(p["name"])
        past = "".join(f"<tr><td>{nice(x['entity'])} row {x['row_no']}<td>{nice(x['field']) if x['field'] else 'Whole row'}<td>{e({'blank': 'Leave empty', 'skip': 'Don’t load'}.get(x['action']) or 'Use ' + x['value'])}"
                       f"<td>{e(x['reason'])}<br><small>{e(x['by'])}</small><td>{self.form_open(base + '/held/undo')}<input type=hidden name=id value={x['id']}><button aria-label='Take back the answer for row {x['row_no']}'>Take back</button></form>" for x in gave[:200])
        past = f"<section class=wide><details><summary><b>Answers already given ({len(gave):,})</b></summary><table><tr><th>Row<th>Field<th>Answer<th>Reason<th>{past}</table></details></section>" if gave else ""
        more = f"<p>Showing the first 60 groups of {len(shown)}. The rest appear as these are cleared.</p>" if len(shown) > 60 else ""
        return self.shell("Held rows", f"<h1>Held rows</h1>{flash}{intro}{''.join(shown[:60])}{more}{past}", p["name"], "/held")

    @staticmethod
    def pick_rows(d, g):
        """Rows that share or lack an ID are different things, so each gets its own tick box."""
        out = ""
        for x in g[:30]:
            raw = json.loads(d._one("SELECT data FROM raw_rows WHERE file_id=? AND row_no=?", x["file_id"], x["row_no"])["data"])
            cells = ", ".join(f"{k}: {v.strip()}" for k, v in raw.items() if v.strip())
            out += f"<label class=tick><input type=checkbox name=row value={x['row_no']}{' checked' if len(g) == 1 else ''}> <span>Row {x['row_no']}. <small>{e(cells)}</small></span></label>"
        rest = f"<p class=small>{len(g) - 30} more rows appear after these are answered.</p>" if len(g) > 30 else ""
        return f"<div class=ticks>{out}{rest}</div>"

    def preview(self, d, p, base):
        r, out = d.preview(p["name"]), ""
        for f in r["files"]:
            why = "".join(f"<li>{e(CODES.get(k, k))}: {v:,}</li>" for k, v in sorted(f["held_by_reason"].items(), key=lambda kv: -kv[1]))
            lists = ""
            for kind, title in [("create", "To create"), ("update", "To change"), ("remove", "To remove")]:
                rows = "".join(f"<li><code>{e(x['id'])}</code>{' row ' + str(x['row']) if x.get('row') else ''}{': ' + e(', '.join(nice(c).lower() for c in x['fields'])) if x.get('fields') else ''}</li>" for x in f["examples"][kind])
                lists += f"<details><summary>{title}: first {len(f['examples'][kind])} of {f[kind]:,}</summary><ul>{rows}</ul></details>" if rows else ""
            counts = "".join(f"<tr><td>{t}<td>{f[k]:,}" for k, t in [("create", "Create"), ("update", "Change"), ("remove", "Remove"), ("unchanged", "Already right"),
                                                                    ("held", "Held for you"), ("merged", "Exact repeats, loaded once"), ("skipped", "Left out by your decision")])
            out += (f"<section><h2>{nice(f['entity'])}</h2><p>{f['rows']:,} rows in the file</p><table>{counts}</table>{lists}"
                    f"{f'<details><summary>Why rows are held</summary><ul>{why}</ul></details>' if why else ''}</section>")
        return self.shell("What a load would change", f"<h1>What a load would change</h1><p>Read from {e(r['new_system'])} just now. Nothing was written.</p>"
                          f"<p class=soft>The new system can still refuse a row when it’s sent. Those rows are held, with its reason.</p>{out}<p><a href='{base}'>Back to the overview</a></p>", p["name"])

    def differences(self, r, base):
        if not r["differences"]:
            return ""
        what = {"missing": "Missing", "extra": "Shouldn’t be there", "different": "Different"}
        rows = "".join(f"<tr><td>{tag('bad', what[x['what']])}<td>{nice(x['entity'])} <code>{e(x['id'])}</code><td>{'row ' + str(x['row']) if x['row'] else ''}<td>{e(', '.join(nice(c) for c in x['fields']))}" for x in r["differences"][:50])
        more = f"<p>The first 50 of {len(r['differences'])}{' or more' if len(r['differences']) == 200 else ''}.</p>" if len(r["differences"]) > 50 else ""
        return (f"<section class=wide><h2>Records that don’t match</h2><table><tr><th>Problem<th>Record<th>Source<th>Fields{rows}</table>{more}"
                f"<p>Loading again compares every row and puts these right. It leaves an extra record alone if this app has no note of creating it.</p>{self.form_open(base + '/load')}<input type=hidden name=again value=yes><button>Load again and repair</button></form></section>")

    @staticmethod
    def numbers(r):
        n = r["run"]
        if not n:
            return ""
        lines = [("Rows worked through", f"{n['rows']:,}"), ("Time", f"{n['seconds']:,.0f} seconds, waits included" if n["seconds"] >= 10 else f"{n['seconds']} seconds"),
                 ("Rows per second", f"{n['rows_per_second']:,}"), ("Steps repeated after a failure", n["steps_repeated"])]
        if "requests" in n:
            lines += [("Requests sent", f"{n['requests']:,}"), ("Retries", f"{n['retries']:,}"), ("Waits for the rate limit", f"{n['rate_limit_waits']:,} ({n['rate_limit_seconds']:g} seconds)")]
        lines += [("Held: " + CODES.get(k, k), f"{v:,}") for k, v in n["held_by_reason"].items()]
        return f"<section><details><summary><b>How the last load went</b></summary><table>{''.join(f'<tr><td>{e(a)}<td>{e(b)}' for a, b in lines)}</table></details></section>"

    def report(self, d, p, base, flash):
        r = d.report(p["name"])
        bad = [c for c in r["checks"] if not c["ok"]]
        top = ("<p class=big>" + tag("ok", "Ready to go live") + "</p>") if r["go"] else f"<p class=big>{tag('bad', 'Not ready')}</p><p>{len(bad)} of {len(r['checks'])} checks need attention.</p>"
        checks = "".join(f"<tr><td>{tag('ok', 'Pass') if c['ok'] else tag('bad', 'Fix')}<td>{e(say(c['name']))}<td>{e(c['detail'])}" for c in sorted(r["checks"], key=lambda c: c["ok"]))
        files = ""
        for f in r["files"]:
            money = "".join(f"<p>{nice(k)} in the new system: ${v}</p>" for k, v in f["money"].items())
            blank = ", ".join(f"{nice(k).lower()} ({v})" for k, v in f["blanked"].items())
            money += "".join(f"<p>Loaded without {nice(k).lower()}: {v:,}</p>" for k, v in f["unlinked"].items() if v)
            if f["above"]:
                money += f"<p>Lines above the column names, not loaded: {', '.join(f'<code>{e(x[:80])}</code>' for x in f['above'][:5])}</p>"
            files += (f"<section><h2>{nice(f['entity'])}</h2><p>{e(f['file'])}, {f['rows']:,} rows</p>{money}<p>Cells such as “N/A” read as empty: {blank or 'none'}</p>"
                      f"<p>Columns not moved: {', '.join(f'<code>{e(c)}</code>' for c in f['unused_columns']) or 'none'}</p><p class=small>File fingerprint <code>{f['sha256'][:16]}</code></p></section>")
        s = r["signed_off"]
        sign = f"<p>{tag('ok', 'Signed off by ' + s['by'])} {e(s['at'][:16].replace('T', ' '))} UTC</p>" if s else (f"{self.form_open(base + '/report/sign')}<input type=hidden name=seen value={r['digest']}><button class=main>Sign off</button></form>" if r["go"] else "")
        undo = (f"<section><h2>Take the records back out</h2><p>Removes every record this project created in the new system, across all its loads and repairs. It doesn’t bring back earlier values. The customer’s file and your decisions stay.</p>{self.form_open(base + '/report/undo')}"
                "<label><span><input type=checkbox name=sure value=yes style='min-height:0'> Yes, remove all of them</span></label><button>Remove all records</button></form></section>")
        return self.shell("Go-live report", f"<h1>Go-live report for {e(p['name'])}</h1>{flash}<section>{top}{sign}</section><section class=wide><h2>Checks</h2><table>{checks}</table></section>{self.differences(r, base)}{files}{self.numbers(r)}{undo}", p["name"], "/report")
