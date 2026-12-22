"""Load a lot of rows into a failing vendor API while killing the workers, then count what went wrong.

usage: python -m evals.chaos [--small] [--rows 20000] [--seed 20261222] [--out result.json]

evals/CHAOS.md says what counts as a pass. All data is made up, and the vendor
is the stand-in in this repository.
"""
import argparse
import json
import os
import platform
import random
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

from desk import jobs
from desk.core import Agent, Desk, Person, Refused
from evals.make_hospital import HOSPITALS, PRI, WSTAT, make, save

ROOT = Path(__file__).resolve().parent.parent
FAULTS = {"rate_limit": 0.03, "error_before_commit": 0.03, "error_after_commit": 0.03, "timeout_before_commit": 0.01, "timeout_after_commit": 0.02,
          "late_commit": 0.02, "drop_before_commit": 0.02, "drop_after_commit": 0.03, "partial": 0.03}
MAX_COST, SOMEONE_ELSES, LEASE = 88000, 50, 2.0
AGENT, PERSON = Agent("chaos"), Person("Chaos run")
ORDER = {"mdy": "mdy", "mixed": "hold"}  # a person holds dates that can be read two ways when both orders appear


def prepare(d, name, folder, h, truth):
    """Do what an operator would: add the files, point each field at its column, say what each status word means, approve."""
    d.create(AGENT, name, as_of=truth["as_of"])
    words = {"equipment": {"status": h["status"]}, "work_orders": {"work_type": h["work"], "priority": PRI, "status": WSTAT}}
    for entity, t in truth["files"].items():
        d.add_file(AGENT, name, entity, folder / t["file"], len(t["rows"]))
        body = d.edit(AGENT, name, entity, t["columns"])["body"]
        values = {f: {w: next((v for v, ws in known.items() if w in [x.strip().casefold() for x in ws]), None) for w in body["values"][f]}
                  for f, known in words[entity].items()}
        m = d.edit(AGENT, name, entity, t["columns"], {f: {"order": ORDER[h["dates"]]} for f in body["dates"]}, values)
        d.approve(PERSON, name, entity, m["digest"])


def expected(truth):
    """What the vendor should hold, by ID, and what should happen to each row. The vendor's own cost limit is added here."""
    want, fate = {}, {}
    for entity, t in truth["files"].items():
        want[entity], fate[entity], refused = {}, {}, set()
        for n, r in t["rows"].items():
            v = r["values"]
            over = v and any(v.get(c) and float(v[c]) > MAX_COST for c in ("purchase_cost", "total_cost"))
            orphan = v and entity == "work_orders" and v["asset_tag"] not in want["equipment"]
            fate[entity][int(n)] = "held" if r["expect"] == "hold" or over or orphan else "loaded or merged"
            if v and not over and not orphan:
                want[entity][v["asset_tag" if entity == "equipment" else "wo_number"]] = v
            elif v:
                refused.add(n)
    return want, fate


def in_vendor(db, install, pid):
    """This project's records, straight from the vendor's database."""
    con = sqlite3.connect(db, timeout=30)
    out = {"equipment": [], "work_orders": []}
    for i, entity, key, fields in con.execute("SELECT id,entity,external_id,fields FROM records WHERE source LIKE ? ORDER BY id", (f"desk-{install}:{pid}:%",)):
        out[entity].append((i, key, json.loads(fields)))
    con.close()
    return out


def others(db, prefix):
    con = sqlite3.connect(db, timeout=30)
    rows = con.execute("SELECT * FROM records WHERE source IS NULL OR source NOT LIKE ? ORDER BY id", (prefix + "%",)).fetchall()
    con.close()
    return rows


def ever_created(db):
    con = sqlite3.connect(db, timeout=30)
    n = con.execute("SELECT seq FROM sqlite_sequence WHERE name='records'").fetchone()[0]
    con.close()
    return n


def same(want, have):
    """Exactly the same fields with exactly the same values: a missing field isn't an empty one, and 1 isn't "1"."""
    return json.dumps(want, sort_keys=True) == json.dumps(have, sort_keys=True)


def compare(want, have):
    out = Counter(duplicates=0, missing=0, extra=0, changed=0)
    for entity, keys in want.items():
        got = {}
        for _, key, fields in have[entity]:
            got.setdefault(key, []).append(fields)
        out["duplicates"] += sum(len(x) - 1 for x in got.values())
        out["missing"] += len(keys.keys() - got.keys())
        out["extra"] += len(got.keys() - keys.keys())
        out["changed"] += sum(not same(v, got[k][0]) for k, v in keys.items() if k in got)
    return dict(out)


class Killer:
    """Run workers one after another and kill each after a few requests, until the work is done."""

    def __init__(self, folder, env, r):
        self.folder, self.env, self.r, self.out = folder, env, r, folder.parent / "workers.txt"

    def requests(self):
        try:
            with open(self.folder / "requests.jsonl", "rb") as f:
                return sum(1 for _ in f)
        except FileNotFoundError:
            return 0

    def run(self, d, retry, kills, least, most):
        """Returns (workers killed, times a person had to press load again)."""
        killed = pressed = 0
        while True:
            seen, limit = self.requests(), self.r.randint(least, most)
            with open(self.out, "a", encoding="utf-8") as log:
                w = subprocess.Popen([sys.executable, "-m", "desk.worker", str(self.folder), "--lease", str(LEASE)], cwd=ROOT, env=self.env, stdout=log, stderr=log)
                try:
                    while w.poll() is None:
                        if killed < kills and self.requests() - seen >= limit:
                            time.sleep(self.r.random() * 0.05)
                            w.kill()
                            killed += w.wait() != 0
                            break
                        time.sleep(0.01)
                finally:
                    if w.poll() is None:
                        w.kill()
                    w.wait()
            if not jobs.waiting(d.con):
                if not d.con.execute("SELECT 1 FROM jobs WHERE state='failed'").fetchone():
                    return killed, pressed
                pressed += 1
                if pressed > 5:
                    why = d.con.execute("SELECT error FROM jobs WHERE state='failed'").fetchone()[0]
                    raise SystemExit(f"the load keeps failing: {why}")
                retry()


def damage(db, install, pid, r, each):
    """Drop, change and double some work orders in the vendor's database. Returns {(what, ID)}."""
    con, done = sqlite3.connect(db, timeout=30), set()
    rows = con.execute("SELECT id,external_id,fields FROM records WHERE entity='work_orders' AND source LIKE ? ORDER BY id", (f"desk-{install}:{pid}:%",)).fetchall()
    for i, (rec, key, fields) in enumerate(r.sample(rows, each * 3)):
        what = ("missing", "different", "extra")[i % 3]
        if what == "missing":
            con.execute("DELETE FROM records WHERE id=?", (rec,))
        elif what == "different":
            f, how = json.loads(fields), i // 3 % 4
            if how == 0:
                f[r.choice(["description", "opened_at", "status"])] = "x"
            elif how == 1:  # an empty field goes missing
                del f[r.choice([k for k, v in f.items() if v is None] or ["priority"])]
            elif how == 2:
                f["unexpected"] = None
            else:  # the same text, as another type
                k = r.choice([k for k, v in f.items() if v is not None])
                f[k] = str(f[k]) if not isinstance(f[k], str) else [f[k]]
            con.execute("UPDATE records SET fields=? WHERE id=?", (json.dumps(f), rec))
        else:
            con.execute("INSERT INTO records(entity,external_id,source,version,ref,fields) SELECT entity,external_id,source,version,ref,fields FROM records WHERE id=?", (rec,))
        done.add((what, key))
    con.commit()
    con.close()
    return done


def token_seen(token, *places):
    files = [f for p in places for f in ([p] if p.is_file() else p.rglob("*")) if f.is_file()]
    return sum(f.read_bytes().count(token.encode()) for f in files)


def run(folder, rows, seed, small):
    r, token, data, db = random.Random(seed), secrets.token_hex(16), folder / "data", folder / "vendor.db"
    rate, hang, timeout, kills = (100, 1.0, 0.7, 3) if small else (20, 2.0, 1.5, 40)
    faults = {k: v * 2 for k, v in FAULTS.items()} if small else FAULTS  # few requests, so make each likelier to fail
    (folder / "faults.json").write_text(json.dumps(faults))
    env = {**os.environ, "STANDIN_TOKEN": token, "DESK_TARGET_TOKEN": token, "DESK_TARGET_TIMEOUT": str(timeout), "PYTHONDONTWRITEBYTECODE": "1"}
    errors = open(folder / "vendor.txt", "w")
    api = subprocess.Popen([sys.executable, "-m", "standin", "--db", str(db), "--rate", str(rate), "--faults", str(folder / "faults.json"), "--seed", str(seed),
                            "--hang", str(hang), "--max-cost", str(MAX_COST)], cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=errors, text=True)
    d = None
    try:
        env["DESK_TARGET_URL"] = api.stdout.readline().split()[-1]
        os.environ.update({k: env[k] for k in ("DESK_TARGET_URL", "DESK_TARGET_TOKEN", "DESK_TARGET_TIMEOUT")})
        con = sqlite3.connect(db, timeout=30)
        con.executemany("INSERT INTO records(entity,external_id,source,version,fields) VALUES('equipment',?,'someone else',1,?)",
                        [(f"OTHER-{i}", json.dumps({"description": f"Not ours {i}"})) for i in range(SOMEONE_ELSES)])
        con.commit()
        con.close()

        d, truths = Desk(data), {}
        n_eq = rows // 10
        for i, name in enumerate(("blue_ridge", "st_brennan")):
            made, h = make(name, n_eq, rows // 2 - n_eq, seed + i)
            save(folder, name, made, h)
            truths[name] = json.loads((folder / name / "truth.json").read_text())
            prepare(d, name, folder / name, HOSPITALS[name], truths[name])
        pid = {n: d.project(n)["id"] for n in truths}
        install, killer = d.target.install, Killer(data, env, r)
        want = {n: expected(t) for n, t in truths.items()}
        total = sum(len(x) for _, fate in want.values() for x in fate.values())
        right = sum(len(x) for w, _ in want.values() for x in w.values())
        least, most = (2, 6) if small else (3, 25)

        # 1. load
        for n in truths:
            d.start_load(AGENT, n)
        began = time.monotonic()
        killed, pressed = killer.run(d, lambda: [d.start_load(AGENT, n) for n in truths if d.con.execute(
            "SELECT 1 FROM jobs WHERE project_id=? AND state='failed'", (pid[n],)).fetchone()], kills, least, most)
        took = time.monotonic() - began
        after = Counter()
        for n, (w, _) in want.items():
            after.update(compare(w, in_vendor(db, install, pid[n])))
        surplus = ever_created(db) - SOMEONE_ELSES - right
        wrong_fate, ends = 0, Counter()
        for n, (_, fate) in want.items():
            for f in d.files(d.project(n)):
                got = {x["row_no"]: x["outcome"] for x in d.con.execute("SELECT row_no,outcome FROM outcomes WHERE file_id=?", (f["id"],))}
                ends.update(got.values())
                wrong_fate += len(got.keys() ^ fate[f["entity"]].keys()) + sum(got.get(k) not in v.split(" or ") for k, v in fate[f["entity"]].items())
        numbers = [d.run_numbers(d.project(n)) for n in truths]
        outcomes = Counter(json.loads(line)["outcome"] for line in open(data / "requests.jsonl", encoding="utf-8"))
        held = Counter()
        for x in numbers:
            held.update(x["held_by_reason"])

        # 2. damage, then see whether the report names every damaged record
        victim = "blue_ridge"
        hurt = damage(db, install, pid[victim], r, 5 if small else 50)
        rep = d.report(victim)
        said = {(x["what"], x["id"]) for x in rep["differences"]}
        try:
            d.sign_off(PERSON, victim, rep["digest"])
            refused = False
        except Refused:
            refused = True

        # 3. repair
        d.start_load(AGENT, victim, again=True)
        repair_kills, p2 = killer.run(d, lambda: d.start_load(AGENT, victim), 1 if small else 5, least, most)
        fixed = compare(want[victim][0], in_vendor(db, install, pid[victim]))

        # 4. undo
        before = others(db, f"desk-{install}:{pid[victim]}:")
        d.undo_load(PERSON, victim)
        undo_kills, p3 = killer.run(d, lambda: d.undo_load(PERSON, victim), 1 if small else 3, least, most)
        left = sum(map(len, in_vendor(db, install, pid[victim]).values()))
        disturbed = len(set(before) ^ set(others(db, f"desk-{install}:{pid[victim]}:")))
        d.close()
        d = None
        leaks = token_seen(token, data, killer.out, folder / "vendor.txt")
    finally:
        if d:
            d.close()
        api.kill()
        api.wait()
        api.stdout.close()
        errors.close()
    checks = [("source rows", total, small or total >= 10000), ("workers killed during the load", killed, killed >= (2 if small else 10)),
              ("duplicate records", after["duplicates"], after["duplicates"] == 0), ("records created beyond one per loaded row", surplus, surplus == 0),
              ("missing", after["missing"], after["missing"] == 0), ("shouldn't be there", after["extra"], after["extra"] == 0),
              ("silently changed", after["changed"], after["changed"] == 0), ("rows not accounted for as the truth says", wrong_fate, wrong_fate == 0),
              ("damaged records missed or misnamed", len(hurt ^ said), hurt == said), ("sign-off refused while damaged", refused, refused),
              ("problems left after the repair", sum(fixed.values()), not any(fixed.values())), ("records left after the undo", left, left == 0),
              ("other records disturbed by the undo", disturbed, disturbed == 0), ("token found in files or output", leaks, leaks == 0)]
    return {"passed": all(ok for *_, ok in checks), "seed": seed, "python": platform.python_version(), "system": platform.system(),
            "checks": [{"name": a, "value": b, "ok": bool(ok)} for a, b, ok in checks],
            "load": {"seconds": round(took, 1), "source_rows_per_second": round(total / took, 1), "records_created": right, "rows": dict(ends), "held_by_reason": dict(held),
                     "requests": sum(outcomes.values()), "requests_by_outcome": dict(outcomes.most_common()), "steps_repeated": sum(x["steps_repeated"] for x in numbers),
                     "load_again_pressed": pressed},
            "after": {"damaged": len(hurt), "kills_during_repair": repair_kills, "kills_during_undo": undo_kills, "load_again_pressed": p2 + p3},
            "settings": {"requests_per_second_allowed": rate, "client_timeout_s": timeout, "lease_s": LEASE, "vendor_max_cost": MAX_COST, "fault_chance_per_request": faults}}


if __name__ == "__main__":
    a = argparse.ArgumentParser(prog="python -m evals.chaos", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    a.add_argument("--small", action="store_true", help="a quick version for CI")
    a.add_argument("--rows", type=int, help="source rows over both projects (default 20000, or 600 with --small)")
    a.add_argument("--seed", type=int, default=20261222)
    a.add_argument("--out", help="also save the result here")
    a.add_argument("--keep", help="work in this empty folder and keep it, instead of a temporary one")
    x = a.parse_args()
    if x.keep:
        Path(x.keep).mkdir(parents=True)
        result = run(Path(x.keep).resolve(), x.rows or (600 if x.small else 20000), x.seed, x.small)
    else:
        with tempfile.TemporaryDirectory(prefix="desk-chaos-", ignore_cleanup_errors=True) as tmp:
            result = run(Path(tmp), x.rows or (600 if x.small else 20000), x.seed, x.small)
    text = json.dumps(result, indent=1)
    print(text)
    if x.out:
        Path(x.out).write_text(text + "\n", encoding="utf-8")
    sys.exit(0 if result["passed"] else 1)
