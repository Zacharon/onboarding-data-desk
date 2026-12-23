"""Command line for agents and scripts. It can prepare work and read results.

Approving columns, deciding held rows, undoing a load and signing off need a
person, so those exist only on the web page (`serve`).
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
from .core import Agent, Desk, Refused  # noqa: E402
from .readers import BadFile  # noqa: E402
from .target import TargetError  # noqa: E402

SAMPLE = Path(__file__).resolve().parent.parent / "sample"
TRIAL = "Cedar Hollow Hospital (made up)"


def prepare_trial(folder):
    """Fill an empty folder with the small sample, up to the point where a person has to decide."""
    d, me = Desk(folder), Agent("sample")
    try:
        d.create(me, TRIAL, as_of="2026-12-01")
        for entity in ("equipment", "work_orders"):
            d.add_file(me, TRIAL, entity, SAMPLE / f"{entity}.csv", 12)
            d.suggest(me, TRIAL, entity)
    finally:
        d.close()


def try_it(port=0, browser=True):
    from .web import App
    os.environ.pop("DESK_TARGET_URL", None)  # made-up rows must never go to a real system
    with tempfile.TemporaryDirectory(prefix="desk-try-", ignore_cleanup_errors=True) as folder:
        prepare_trial(folder)
        app = App(folder, "You", port)
        print(f"Open this link: {app.link}\n\n"
              f"Then follow {SAMPLE.parent / 'FIVE_MINUTE_TEST.md'}\n"
              "It has the customer's answers and says what you should end up with.\n\n"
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
    c = s.add_parser("try", help="practise on a small made-up hospital; nothing is kept")
    c.add_argument("--port", type=int, default=0)
    c.add_argument("--no-browser", action="store_true", help="only print the link")
    c = s.add_parser("create", help="start a project")
    c.add_argument("project")
    c.add_argument("--as-of", help="treat this day as today (YYYY-MM-DD)")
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
    s.add_parser("work", help="run queued jobs until done")
    c = s.add_parser("serve", help="open the web page for a person")
    c.add_argument("--operator", required=True, help="name recorded on approvals")
    c.add_argument("--port", type=int, default=0)
    c.add_argument("--host", default="127.0.0.1", help="use 0.0.0.0 only inside a container")
    x = a.parse_args(argv)
    if x.cmd == "try":
        return try_it(x.port, not x.no_browser)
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
            out = dict(d.create(me, x.project, as_of=x.as_of))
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
        else:
            out = d.report(x.project)
        print(json.dumps(out, indent=1))
        return 1 if x.cmd == "report" and not out["go"] else 0
    finally:
        d.close()


if __name__ == "__main__":
    sys.exit(main())
