"""Run the stand-in vendor API as its own process.

usage: STANDIN_TOKEN=... python -m standin --port 8899 --db vendor.db [--rate 50] [--faults faults.json] [--seed 1]

faults.json gives a chance per request, for example {"rate_limit": 0.05, "timeout_after_commit": 0.02}.
"""
import argparse
import json
import os
import sys
from pathlib import Path

from .api import FAULTS, StandIn

if __name__ == "__main__":
    a = argparse.ArgumentParser(prog="python -m standin", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    a.add_argument("--port", type=int, default=0)
    a.add_argument("--db", default="vendor.db")
    a.add_argument("--rate", type=float, help="requests allowed per second")
    a.add_argument("--faults", help=f"JSON file of chances; names: {', '.join(FAULTS)}")
    a.add_argument("--seed", type=int, default=0)
    a.add_argument("--hang", type=float, default=30, help="seconds a hung request stays silent")
    a.add_argument("--max-cost", type=float, help="refuse any record whose cost is above this")
    x = a.parse_args()
    if not os.environ.get("STANDIN_TOKEN"):
        sys.exit("Set STANDIN_TOKEN to the token callers must send.")
    faults = json.loads(Path(x.faults).read_text(encoding="utf-8")) if x.faults else {}
    api = StandIn(x.db, os.environ["STANDIN_TOKEN"], x.port, x.rate, faults, x.seed, x.hang, x.max_cost)
    print(f"Stand-in vendor API on {api.url}", flush=True)
    try:
        api.server.serve_forever()
    except KeyboardInterrupt:
        pass
