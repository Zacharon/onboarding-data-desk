"""Take the messy sample files of every pack all the way into Atlas CMMS, and count what went wrong.

usage: python -m evals.atlas_run [--url http://127.0.0.1:18080] [--files folder] [--out result.json]

Without --url it runs against the stub in standin/atlas.py, which is not the product.
With --url it runs against a copy of Atlas CMMS on this computer. DESK_ATLAS_SESSION
or DESK_ATLAS_KEY has to open a company there that has no records yet.

For each pack it answers the held rows, approves, ends the worker's process after the
work orders left and before it reads the answer, lets another worker carry on, runs
everything again, changes the data after an approval, sends the correction, and
changes a record behind the app's back. This script plays the person who answers and
approves, which no command of the app can do. docs/ATLAS.md has the results.
"""
import argparse
import http.client
import json
import os
import platform
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from desk import atlas, worker
from desk.__main__ import prepare_trial
from desk.atlas import Atlas
from desk.core import Agent, Desk, Person, Refused, packs
from desk.delivery import Delivery, from_settings
from desk.target import Unavailable
from standin.atlas import AtlasStub

ROOT = Path(__file__).resolve().parent.parent
AGENT, PERSON, LEASE = Agent("atlas run"), Person("Atlas run (a script)"), 3.0
# What the made-up customers say about their files: columns and words first, then {(kind, column, a cell of that row): answer}. None means not to load the row.
CUSTOMER = {
    "facility": {"columns": {"equipment": {"install_date": "In-Svc Dt"}}, "words": {"equipment": {"status": {"loaner": "active"}}}, "answers": {
        ("equipment", "install_date", "June 2015"): "2015-06-10", ("equipment", "purchase_cost", "$48k"): "48000", ("equipment", "asset_tag", "Fire Door D9"): None,
        ("work_orders", "asset_tag", "50"): "000050", ("work_orders", "opened_at", "2/30/2026"): "2026-02-28"}, "price": ("equipment", "purchase_cost", "47000", "47500")},
    "fleet": {"columns": {}, "words": {"vehicles": {"status": {"spare": "active"}}}, "answers": {
        ("vehicles", "in_service_date", "June 2021"): "2021-06-14", ("vehicles", "purchase_cost", "$52k"): "52000", ("vehicles", "unit_number", "Van 108"): None,
        ("repair_orders", "unit_number", "105"): "0105", ("repair_orders", "opened_at", "2/30/2026"): "2026-06-16"}, "price": ("vehicles", "purchase_cost", "51000", "51500")},
}


def patiently(what, *args):
    """Atlas allows 100 requests a minute. Wait when it says so, but not for a copy that isn't running."""
    for left in range(3, -1, -1):
        try:
            return what(*args)
        except Unavailable as x:
            if not left:
                raise
            print(f"  waiting: {x}", flush=True)
            time.sleep(max(1.0, min(90.0, x.not_before - time.time())))


def name_of(client):
    """What the address leads to. The stub says so itself, so its results can't be taken for the product's."""
    stub = client._read("/auth/me").get("stub")
    return f"the stub in {stub}, at {client.where}" if stub else f"a copy of Atlas CMMS at {client.where}"


def total(client, kind):
    return len(client._read("/locations/mini")) if kind == "locations" else client._read(f"/{kind}/search", {"filterFields": [], "pageNum": 0, "pageSize": 1})["totalElements"]


def totals(client):
    return {k: patiently(total, client, k) for k in atlas.KINDS}


def load(d, name):
    d.start_load(AGENT, name)
    worker.work(d.folder)


def clean_up(d, name, pack):
    """Everything a person does before there is anything to send. Returns how many rows were held at the first load."""
    says = CUSTOMER[pack]
    for entity in d.pack(d.project(name))["entities"]:
        body = d.latest(d.file(d.project(name), entity)["id"])["body"]
        values = {f: {**w, **says["words"].get(entity, {}).get(f, {})} for f, w in body["values"].items()}
        dates = {f: {"order": x.get("order") or "mdy"} for f, x in body["dates"].items()} | {f: {"order": "mdy"} for f in says["columns"].get(entity, {})}
        d.approve(PERSON, name, entity, d.edit(PERSON, name, entity, {**body["columns"], **says["columns"].get(entity, {})}, dates, values)["digest"])
    load(d, name)
    held = len({(x["entity"], x["row_no"]) for x in d.problems(name)})
    answered = set()
    for _ in range(2):  # answers about equipment clear most work orders, so those are looked at afterwards
        for x in d.problems(name):
            cells = json.loads(d._one("SELECT data FROM raw_rows WHERE file_id=? AND row_no=?", x["file_id"], x["row_no"])["data"]).values()
            for (entity, field, cell), answer in says["answers"].items():
                if (entity, field) == (x["entity"], x["field"]) and cell in cells and (entity, x["row_no"]) not in answered:
                    answered.add((entity, x["row_no"]))
                    d.decide(PERSON, name, entity, [x["row_no"]], None if answer is None else field, "skip" if answer is None else "set", "made-up customer", answer)
        load(d, name)
    if not d.report(name)["go"]:
        raise SystemExit(f"{name}: the go-live report isn't ready: {[c for c in d.report(name)['checks'] if not c['ok']]}")
    return held


def new_price(d, name, pack, value):
    """The customer corrects the one price that was held."""
    entity, field, *_ = CUSTOMER[pack]["price"]
    mine = next(x for x in d.decisions(name) if x["entity"] == entity and x["field"] == field)
    d.take_back(PERSON, name, mine["id"])
    load(d, name)
    d.decide(PERSON, name, entity, [mine["row_no"]], field, "set", "the customer corrected it", value)
    load(d, name)


def approve(a, name):
    patiently(a.approve, PERSON, name, a.latest(name)["digest"])


def dying_worker(folder, kind):
    """Send everything up to the first request of this kind, let that one arrive, and end the process without reading the answer."""
    real = Atlas._once

    def once(self, path, body, ready=None):
        if body is None or not path.startswith(f"/import/{kind}"):
            return real(self, path, body, ready)
        c = http.client.HTTPConnection(self.host, timeout=30)
        ready()
        c.request("POST", self.base + path, body, {**self._head, "Content-Type": "application/json", "Accept": "application/json"})
        time.sleep(2)  # ending at once would break the connection, and then the request may never arrive
        os._exit(9)
    Atlas._once = once
    worker.work(folder, "doomed", LEASE)


def one_pack(folder, pack, client, files):
    """Returns [(what was checked, what came out, whether it is right)]."""
    out, name = [], prepare_trial(folder, pack)
    d = Desk(folder)
    a = Delivery(d, client)

    def check(what, value, ok):
        out.append({"pack": pack, "name": what, "value": value, "ok": bool(ok)})
        print(f"  {'ok ' if ok else 'BAD'} {what}: {value}", flush=True)
    try:
        spec, rows = packs()[pack]["atlas"], packs()[pack]["sample"]["rows"]
        held = clean_up(d, name, pack)
        check("rows in the files", sum(rows.values()), True)
        check("rows held for a person at the first load", held, held)
        before = totals(client)
        plan = patiently(a.prepare, AGENT, name)["plan"]
        texts = {r["kind"]: r["text"] for r in plan["requests"]}
        want = {k: len(json.loads(texts.get(k, "[]"))) for k in atlas.KINDS}
        loaded = {k: len(d.target.records(d.project(name)["id"], spec[k]["entity"])) for k in atlas.KINDS[1:]}
        check("prepared", want, {k: want[k] for k in loaded} == loaded and not plan["left_out"])
        check("written before anybody approved", {k: n - before[k] for k, n in totals(client).items()}, totals(client) == before)
        if files:
            save(Path(files) / pack, a, name, texts)
        try:
            a.approve(AGENT, name, a.latest(name)["digest"])
            check("an agent tried to approve", "allowed", False)
        except Refused as x:
            check("an agent tried to approve", str(x), True)

        approve(a, name)
        code = subprocess.run([sys.executable, "-X", "utf8", "-m", "evals.atlas_run", "--doomed-worker", str(folder), "work-orders"], cwd=ROOT).returncode
        check("requests done when the worker's process ended", a.latest(name)["requests_done"], code == 9 and a.latest(name)["requests_done"] == len(texts) - 1)
        time.sleep(LEASE + 1)
        worker.work(folder)
        now = a.latest(name)
        r = now["result"] or {}
        check("state after another worker carried on", now["state"] + (f": {now['error']}" if now["error"] else ""), now["state"] == "sent")
        check("records read back as approved", f"{r.get('matched')} of {r.get('records')}", r.get("matched") == r.get("records") == sum(want.values()))
        check("records created in Atlas", {k: n - before[k] for k, n in totals(client).items()}, {k: n - before[k] for k, n in totals(client).items()} == want)
        check("of them with a sign that Atlas stores as a web code", r.get("with_web_codes"), True)

        again = patiently(a.prepare, AGENT, name)
        check("a second run", again["state"], again["state"] == "nothing to send" and worker.work(folder) == 0)

        *_, first, second = CUSTOMER[pack]["price"]
        new_price(d, name, pack, first)
        patiently(a.prepare, AGENT, name)
        approve(a, name)
        new_price(d, name, pack, second)
        after = totals(client)
        worker.work(folder)
        now = a.latest(name)
        field = spec["assets"]["fields"]["acquisitionCost"]
        tag = next(x["key"] for x in d.target.records(d.project(name)["id"], spec["assets"]["entity"]) if x["data"][field] and float(x["data"][field]) == float(second))
        cost = lambda: patiently(client.by_key, "assets", [tag])[tag][0]  # noqa: E731
        check("changed after the approval", now["state"], now["state"] == "stopped" and "data changed" in now["error"] and cost()["acquisitionCost"] not in (float(first), float(second)))
        old = cost()["id"]
        plan = patiently(a.prepare, AGENT, name)["plan"]
        approve(a, name)
        worker.work(folder)
        now = a.latest(name)
        check("the correction, approved again", [i["id"] for x in plan["requests"] for i in x["items"]],
              now["state"] == "sent" and not now["result"]["differences"] and (cost()["id"], cost()["acquisitionCost"]) == (old, float(second)) and totals(client) == after)

        first_order = json.loads(texts["work-orders"])[0]["title"]
        theirs = patiently(client.by_key, "work-orders", [first_order])[first_order][0]
        client.send("/import/work-orders?uuid=somebody-else", json.dumps([{"id": theirs["id"], "title": first_order, "status": "On hold", "description": "changed in Atlas"}]))
        found = patiently(a.check, name)
        check("a record changed in Atlas afterwards", [[x["what"], x["id"], x["fields"]] for x in found["differences"]],
              len(found["differences"]) == 1 and {"status", "description"} <= set(found["differences"][0]["fields"]) and not found["ok"])
        return out
    finally:
        d.close()


def save(folder, a, name, texts):
    """The files for Atlas's own import page, next to the text of the requests, so that the two can be compared."""
    folder.mkdir(parents=True, exist_ok=True)
    for file, data in a.files(AGENT, name)[0].items():
        (folder / file).write_bytes(data)
    for kind, text in texts.items():
        (folder / f"{kind}.json").write_text(text, encoding="utf-8")


def main():
    p = argparse.ArgumentParser(prog="python -m evals.atlas_run", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--url", help="a copy of Atlas CMMS on this computer; without it the stub is used")
    p.add_argument("--files", help="also save the import files and the request texts here")
    p.add_argument("--out", help="write the result as JSON")
    p.add_argument("--doomed-worker", nargs=2, help=argparse.SUPPRESS)
    x = p.parse_args()
    if x.doomed_worker:
        return dying_worker(*x.doomed_worker)
    if x.url and urlsplit(x.url).hostname not in ("127.0.0.1", "localhost"):
        sys.exit("This run makes and changes records, so it only accepts a copy on this computer.")
    os.environ.pop("DESK_TARGET_URL", None)
    if x.url:
        os.environ["DESK_ATLAS_URL"] = x.url
    else:
        stub = AtlasStub(secrets.token_urlsafe(), hang=0.5)
        threading.Thread(target=stub.server.serve_forever, daemon=True).start()
        os.environ.update(DESK_ATLAS_URL=stub.url, DESK_ATLAS_KEY=stub.key, DESK_ATLAS_SESSION="")
    client, out, start = from_settings(), [], time.time()
    note = name_of(client)
    print(f"Target: {note}", flush=True)
    if any(totals(client).values()):
        sys.exit(f"That company already has records {totals(client)}. Use an empty one.")
    for pack in CUSTOMER:
        print(pack, flush=True)
        with tempfile.TemporaryDirectory(prefix="desk-atlas-", ignore_cleanup_errors=True) as folder:
            out += one_pack(Path(folder), pack, client, x.files)
    good = all(c["ok"] for c in out)
    if x.out:
        Path(x.out).write_text(json.dumps({"passed": good, "target": note, "made_up_data": True, "python": platform.python_version(), "system": platform.system(),
                                           "seconds": round(time.time() - start), "checks": out}, indent=1) + "\n", encoding="utf-8", newline="\n")
    print("PASSED" if good else "FAILED", f"against {note}", flush=True)
    return 0 if good else 1


if __name__ == "__main__":
    sys.exit(main())
