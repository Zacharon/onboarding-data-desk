"""The page where a person reads what would be sent to Atlas CMMS, and approves it.

Every record and the exact text of every request are on the page. Nothing is
shortened: a person approves all of it or none of it.
"""
import json
import time
from datetime import UTC, datetime

from . import atlas
from .atlas import KINDS, TITLES
from .core import Refused
from .delivery import Delivery

WHAT = {"missing": "Not there", "twice": "There more than once", "different": "Different"}


def act(d, person, name, rest, one):
    """Handle a button on this page. Returns True when a worker has something to do."""
    delivery = Delivery(d)
    if rest == ["atlas", "prepare"]:
        delivery.prepare(person, name)
        return False
    if rest == ["atlas", "approve"]:
        if one("read") != "yes":
            raise Refused("tick the box to say that you have read what will be sent")
        delivery.approve(person, name, one("seen"))
        return True
    raise Refused("unknown action")


def file(d, person, name, wanted):
    """One of the files for Atlas's own import page."""
    files, _ = Delivery(d).files(person, name)
    if wanted not in files:
        raise Refused("there's no such file")
    return files[wanted]


def page(ui, d, p, base, flash):
    """`ui` is the web module: its form, tag and text helpers. Returns (page body, whether it should reload by itself)."""
    e, a = ui.e, Delivery(d)
    now = a.latest(p["name"])
    ready = d.report(p["name"])["go"]
    top = f"<h1>Send to {atlas.PRODUCT}</h1><p class=soft>The clean records on this computer, written the way {atlas.PRODUCT} {atlas.VERSION} takes them. Nothing is sent before a person approves it here.</p>{flash}"
    if not ready:
        return f"{top}<section><h2>Not yet</h2><p>The <a href='{base}/report'>go-live report</a> isn’t ready. Load the files and answer the held rows first.</p></section>", False
    links = " ".join(f"<li><a href='{base}/atlas/file/{n}-{k}.xlsx'>{n}. {TITLES[k]}</a>" for n, k in enumerate(KINDS, 1))
    by_hand = (f"<section><details><summary><b>Import by hand instead</b></summary><p>Save these files and give them to Atlas’s own import page in this order, each one once. A second import of locations or work orders makes them twice."
               f" This app can’t see what happens to them.</p><ul>{links}</ul></details></section>")
    prepare = ui.form("atlas/prepare", f"<button{'' if now else ' class=main'}>{'Prepare again' if now else 'Prepare what would be sent'}</button>")
    if now is None:
        return f"{top}<section><h2>Prepare</h2><p>This reads Atlas to see what is already there, and writes nothing.</p>{prepare}</section>{by_hand}", False
    plan, state = now["plan"], now["state"]
    busy, total = state == "being sent", sum(len(r["items"]) for r in plan["requests"])
    done, status = now["result"] is not None, ""
    if now["sent_late"]:
        where = sorted({x["address"] for x in now["sent_late"]})
        names = [f"{TITLES[x['kind']].lower()} <code>{e(x['name'])}</code>" for x in now["sent_late"]]
        some = ", ".join(names[:10]) + (f" and {len(names) - 10:,} more" if len(names) > 10 else "")
        status = (f"<section><h2>Check again</h2><p class='note err'>{ui.tag('bad', 'Look')} These may be in Atlas twice, at <code>{e(' and '.join(where))}</code>: {some}. This computer stopped for more than an hour just as they were leaving, and sent them after they had already been sent.</p>"
                  f"<p>Run <code>python -m desk atlas check \"{e(p['name'])}\"</code> with that address. Under <code>extra_copies</code> it names every record too many, with its number in Atlas. Take those out there and run it again. This message goes away when none are left.</p></section>")
    if busy:
        wait = f"<p>Waiting until {datetime.fromtimestamp(now['retry_at'], UTC):%Y-%m-%d %H:%M} UTC: {e(ui.say((now['error'] or '').split(': ', 1)[-1]))}.</p>" if now["retry_at"] > time.time() + 5 else ""
        status += f"<section><h2>Sending</h2><p role=status>{now['requests_done']} of {len(plan['requests'])} requests done. This page updates by itself.</p>{wait}</section>"
    elif state == "stopped":
        status += (f"<section><h2>Sending stopped</h2><p class='note err'>{ui.tag('bad', 'Stopped')} {e(ui.say((now['error'] or '').split(': ', 1)[-1]))}.</p>"
                   f"<p>{now['requests_done']} of {len(plan['requests'])} requests are done and won’t be repeated.</p></section>")
    elif done:
        status += result(ui, now)
    if busy:
        gate = ""
    elif not now["current"]:
        gate = f"<section><p class=note>The data changed after this was prepared, so it can’t be approved any more.</p>{prepare}</section>"
    elif done or not total:
        gate = f"<section>{'' if total else '<h2>Nothing to send</h2><p>Atlas already has every record that can be sent.</p>'}{prepare}</section>"
    else:
        again = state == "stopped"
        gate = ("<section><h2>Approve</h2>" + ui.form("atlas/approve", f"<input type=hidden name=seen value={now['digest']}>"
                f"<p><label class=tick><input type=checkbox name=read value=yes> <span>I have read the {total:,} records on this page. Send exactly these to <code>{e(plan['address'])}</code>.</span></label></p>"
                f"<button class=main>{'Approve again and carry on' if again else f'Approve and send {total:,} records'}</button>")
                + f"<p class=small>Fingerprint of this content <code>{now['digest']}</code>. Any change to it needs a new approval. An approval lasts a day.</p>{prepare}</section>")
    return f"{top}{status}{content(ui, plan, now)}{gate}{by_hand}", busy


def result(ui, now):
    e, r = ui.e, now["result"]
    bad = "".join(f"<tr><td>{ui.tag('bad', WHAT[x['what']])}<td>{TITLES[x['kind']]} <code>{e(x['id'])}</code><td>{e(', '.join(x['fields']))}" for x in r["differences"])
    table = f"<div class=wide><table><tr><th>Problem<th>Record<th>Fields{bad}</table></div>" if bad else ""
    codes = (f"<p class=note>{r['with_web_codes']:,} of them have an &amp;amp;, a &amp;lt; or a &amp;gt; in Atlas where your file has &amp;, &lt; or &gt;. Atlas {atlas.VERSION} stores those signs that way. They count as matching here.</p>"
             if r["with_web_codes"] else "")
    left = len(now["plan"]["left_out"])
    more = f"<p>{ui.tag('look', f'{left:,} left out')} The reasons are below. They aren’t in Atlas from this project.</p>" if left else ""
    return (f"<section><h2>Sent and read back</h2><p class=big>{ui.tag('bad' if bad else 'ok', f'''{r['matched']:,} of {r['records']:,} records {'were' if now['sent_late'] else 'are'} in Atlas as approved''')}</p>"
            f"<p>Approved by {e(now['approved_by'])}. Read back {e(r['at'][:16].replace('T', ' '))} UTC, field by field.</p>{more}{codes}{table}</section>")


def content(ui, plan, now):
    """Everything that is covered by the approval."""
    e, out = ui.e, ""
    account = plan["account"]
    counts = "".join(f"<tr><td>{TITLES[k]}<td>{sum('was' not in i for r in plan['requests'] if r['kind'] == k for i in r['items']):,}"
                     f"<td>{sum('was' in i for r in plan['requests'] if r['kind'] == k for i in r['items']):,}<td>{plan['already_right'][k]:,}<td>{sum(x['kind'] == k for x in plan['left_out']):,}" for k in KINDS)
    out += (f"<section><h2>{'What was sent' if now['result'] else 'What will be sent'}</h2><p>To <code>{e(plan['address'])}</code>, company number <b>{e(account['company'])}</b>, signed in as <b>{e(account['user'])}</b>.</p>"
            f"<div class=wide><table><tr><th>Kind<th>New<th>Replaced<th>Already right<th>Left out{counts}</table></div></section>")
    if plan.get("location_ids"):  # a plan from an older version has none
        rows = ", ".join(f"<b>{e(name)}</b> (number {e(i)})" for name, i in plan["location_ids"].items())
        out += f"<section><h2>Locations that Atlas already has</h2><p>They are used as they are: {rows}</p></section>"
    if plan["left_out"]:
        rows = "".join(f"<tr><td>{TITLES[x['kind']]} <code>{e(x['id'])}</code><td>{e(ui.say(x['why']))}" for x in plan["left_out"])
        out += f"<section class=wide><h2>Left out</h2><p>These can’t be sent as they are. Approving means going ahead without them.</p><table><tr><th>Record<th>Why{rows}</table></section>"
    if plan["no_longer_in_your_files"]:
        rows = ", ".join(f"{TITLES[x['kind']].lower()} <code>{e(x['id'])}</code>" for x in plan["no_longer_in_your_files"])
        out += f"<section><h2>In Atlas, but no longer in your data</h2><p>This project sent them earlier. The app never deletes anything in Atlas, so take them out there if they shouldn’t stay: {rows}</p></section>"
    out += "<section><h2>What Atlas can’t hold as it is</h2><ul>" + "".join(f"<li>{e(x)}" for x in plan["notes"]) + "</ul></section>"
    for n, r in enumerate(plan["requests"], 1):
        rows = json.loads(r["text"])
        fields = [f for f in ("id", *atlas.READ[r["kind"]]) if any(f in b for b in rows)]
        head = "".join(f"<th>{e(f)}" for f in fields)
        body = "".join("<tr>" + "".join(f"<td>{e(b.get(f)).replace(chr(10), '<br>')}{before(ui, f, b, i, r['kind'])}" for f in fields) for b, i in zip(rows, r["items"], strict=True))
        out += (f"<section class=wide><h2>Request {n} of {len(plan['requests'])}: {len(rows):,} {TITLES[r['kind']].lower()}</h2><p class=small>POST <code>{e(plan['address'] + r['path'])}</code></p>"
                f"<table class=sent><tr>{head}{body}</table><details><summary>The exact text of this request</summary><pre>{e(r['text'])}</pre></details></section>")
    return out


def before(ui, field, body, item, kind):
    """What a replaced field holds now."""
    if "was" not in item or field == "id":
        return ""
    old, want = item["was"].get(field), body.get(field)
    words = {**atlas.WORDS.get(kind, {}), **atlas.PRIORITIES}
    if old in (want, words.get(want)) or field == "archived" and old is (want == "Yes") or isinstance(want, str) and old == atlas.kept(want):
        return ""
    return f"<br><small>now: {ui.e(old if old not in (None, '') else 'empty')}</small>"
