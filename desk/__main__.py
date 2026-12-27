"""Command line for agents and scripts. It can prepare work and read results.

Approving columns, deciding held rows, undoing a load, signing off and approving
what is sent to Atlas CMMS need a person, so those exist only on the web page (`serve`).
"""
import argparse
import json
import os
import sys
import tempfile
import webbrowser
from pathlib import Path

if sys.version_info < (3, 12):  # the page code can't even be read by an older Python
    sys.exit(f"This needs Python 3.12 or newer. You ran it with {sys.version.split()[0]}.")

from . import worker  # noqa: E402
from .core import Agent, Desk, Refused, packs  # noqa: E402
from .readers import BadFile  # noqa: E402
from .target import TargetError  # noqa: E402

SAMPLE = Path(__file__).resolve().parent.parent / "sample"
TRIAL = packs()["facility"]["sample"]["customer"]


def prepare_trial(folder, pack="facility"):
    """Fill an empty folder with a pack's small sample, up to the point where a person has to decide. Returns the project's name."""
    d, me, sample = Desk(folder), Agent("sample"), packs()[pack]["sample"]
    try:
        name = d.create(me, sample["customer"], pack, sample["as_of"])["name"]
        for entity, file in sample["files"].items():
            d.add_file(me, name, entity, SAMPLE / file, sample["rows"][entity])
            d.suggest(me, name, entity)
        return name
    finally:
        d.close()


def try_it(port=0, browser=True, pack="facility"):
    from .web import App
    for name in ("DESK_TARGET_URL", "DESK_ATLAS_URL"):  # made-up rows must never go to a real system
        os.environ.pop(name, None)
    with tempfile.TemporaryDirectory(prefix="desk-try-", ignore_cleanup_errors=True) as folder:
        prepare_trial(folder, pack)
        app = App(folder, "You", port)
        print(f"Open this link: {app.link}\n\n"
              + (f"Then follow {SAMPLE.parent / 'FIVE_MINUTE_TEST.md'}\n"
                 "It has the customer's answers and says what you should end up with.\n\n" if pack == "facility" else "") +
              "Press Ctrl+C here to stop. That deletes everything you did.", flush=True)
        app.start_worker()
        if browser:
            webbrowser.open(app.link)
        try:
            app.server.serve_forever()
        except KeyboardInterrupt:
            app.server.server_close()
    if Path(folder).exists():  # Windows keeps a file that is still open
        print(f"Some files were still in use, so this folder is left. You can delete it: {folder}", flush=True)
    return 0


def main(argv=None):
    a = argparse.ArgumentParser(prog="python -m desk", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    a.add_argument("--data", default="var", help="folder for the databases (default: var)")
    s = a.add_subparsers(dest="cmd", required=True)
    c = s.add_parser("try", help="practise on small made-up files; nothing is kept")
    c.add_argument("--port", type=int, default=0)
    c.add_argument("--no-browser", action="store_true", help="only print the link")
    c.add_argument("--pack", choices=sorted(packs()), default="facility", help="which kind of business to practise on")
    c = s.add_parser("create", help="start a project")
    c.add_argument("project")
    c.add_argument("--as-of", help="treat this day as today (YYYY-MM-DD)")
    c.add_argument("--pack", choices=sorted(packs()), default="facility", help="which kind of business the files come from")
    c = s.add_parser("add", help="add a customer file")
    c.add_argument("project")
    c.add_argument("entity")
    c.add_argument("path")
    c.add_argument("--expected-rows", type=int)
    c = s.add_parser("suggest", help="suggest which column goes where")
    c.add_argument("project")
    c.add_argument("entity")
    c.add_argument("--model", help="claude-... or an Ollama model; without it only name rules are used")
    c.add_argument("--send-samples", action="store_true", help="also show the model up to four values per column (off by default)")
    for name, text in [("preview", "say what a load would create, change and remove; writes nothing"), ("load", "queue a load"),
                       ("held", "list held rows"), ("report", "read everything back and run the go-live checks")]:
        c = s.add_parser(name, help=text)
        c.add_argument("project")
        if name == "load":
            c.add_argument("--again", action="store_true", help="check and resend every row, even if nothing changed here")
    c = s.add_parser("atlas", help="Atlas CMMS: make its import files, work out what would be sent, or compare what it holds. Sending starts on the web page only")
    c.add_argument("what", choices=["files", "prepare", "check"])
    c.add_argument("project")
    c.add_argument("--out", default="atlas-files", help="folder for the files (default: atlas-files)")
    s.add_parser("work", help="run queued jobs until done, also a delivery that a person has approved")
    c = s.add_parser("serve", help="open the web page for a person")
    c.add_argument("--operator", required=True, help="name recorded on approvals")
    c.add_argument("--port", type=int, default=0)
    c.add_argument("--host", default="127.0.0.1", help="use 0.0.0.0 only inside a container")
    x = a.parse_args(argv)
    if x.cmd == "try":
        return try_it(x.port, not x.no_browser, x.pack)
    try:
        return run(x)
    except (Refused, BadFile, TargetError, OSError, ValueError) as err:
        print(json.dumps({"error": str(err)}), file=sys.stderr)
        return 2


def run(x):
    if x.cmd == "serve":
        from .web import App
        Desk(x.data).close()  # a wrong address or token should stop here, not on the first page
        app = App(x.data, x.operator, x.port, x.host)
        print(f"Open {app.link}", flush=True)
        app.start_worker()
        try:
            app.server.serve_forever()
        except KeyboardInterrupt:
            return 0
    if x.cmd == "work":
        print(json.dumps({"jobs_finished": worker.work(x.data)}))
        return 0
    d, me = Desk(x.data), Agent("cli")
    try:
        if x.cmd == "create":
            out = dict(d.create(me, x.project, x.pack, x.as_of))
        elif x.cmd == "add":
            out = {"rows": d.add_file(me, x.project, x.entity, x.path, x.expected_rows)}
        elif x.cmd == "suggest":
            m = d.suggest(me, x.project, x.entity, x.model, x.send_samples)
            out = {"revision": m["rev"], "from": m["suggester"], **m["body"], "next": "a person has to approve this on the web page"}
        elif x.cmd == "load":
            out = {"load": d.start_load(me, x.project, x.again), "next": "run: python -m desk work"}
        elif x.cmd == "preview":
            out = d.preview(x.project)
        elif x.cmd == "held":
            out = d.problems(x.project)
        elif x.cmd == "atlas":
            out = atlas_command(x, d, me)
        else:
            out = d.report(x.project)
        print(json.dumps(out, indent=1))
        return 1 if x.cmd == "report" and not out["go"] or x.cmd == "atlas" and out.get("ok") is False else 0
    finally:
        d.close()


def atlas_command(x, d, me):
    from .delivery import Delivery
    a = Delivery(d)
    if x.what == "check":
        return a.check(x.project)
    if x.what == "prepare":
        return {**a.prepare(me, x.project), "next": "a person has to read and approve this on the web page"}
    files, left = a.files(me, x.project)
    folder = Path(x.out)
    folder.mkdir(parents=True, exist_ok=True)
    for name, data in files.items():
        (folder / name).write_bytes(data)
    return {"files": [str(folder / name) for name in files], "left_out": left,
            "next": "import them in Atlas in this order, each one once: a second import of locations or work orders makes them twice"}


if __name__ == "__main__":
    sys.exit(main())
