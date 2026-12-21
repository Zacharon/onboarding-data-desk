"""Command line for agents and scripts. It can prepare work and read results.

Approving columns, deciding held rows, undoing a load and signing off need a
person, so those exist only on the web page (`serve`).
"""
import argparse
import json
import sys

from . import worker
from .core import Agent, Desk, Refused
from .readers import BadFile


def main(argv=None):
    a = argparse.ArgumentParser(prog="python -m desk", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    a.add_argument("--data", default="var", help="folder for the databases (default: var)")
    s = a.add_subparsers(dest="cmd", required=True)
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
    for name, text in [("load", "queue a load"), ("held", "list held rows"), ("report", "run the go-live checks")]:
        s.add_parser(name, help=text).add_argument("project")
    s.add_parser("work", help="run queued jobs until done")
    c = s.add_parser("serve", help="open the web page for a person")
    c.add_argument("--operator", required=True, help="name recorded on approvals")
    c.add_argument("--port", type=int, default=0)
    c.add_argument("--host", default="127.0.0.1", help="use 0.0.0.0 only inside a container")
    x = a.parse_args(argv)
    if x.cmd == "serve":
        from .web import App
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
            out = {"load": d.start_load(me, x.project), "next": "run: python -m desk work"}
        elif x.cmd == "held":
            out = d.problems(x.project)
        else:
            out = d.report(x.project)
        print(json.dumps(out, indent=1))
        return 1 if x.cmd == "report" and not out["go"] else 0
    except (Refused, BadFile, OSError, ValueError) as err:
        print(json.dumps({"error": str(err)}), file=sys.stderr)
        return 2
    finally:
        d.close()


if __name__ == "__main__":
    sys.exit(main())
