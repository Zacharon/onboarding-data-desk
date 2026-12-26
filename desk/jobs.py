"""A small durable job queue on SQLite.

A worker holds a job under a lease. If it dies or stalls, the lease runs out and
another worker takes the job with a higher token. Every write carries the token,
so a worker that wakes up late can't overwrite newer work.
"""
import json
import random
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs(
 id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL,
 dedupe TEXT NOT NULL UNIQUE, stage INTEGER NOT NULL, state TEXT NOT NULL DEFAULT 'queued',
 token INTEGER NOT NULL DEFAULT 0, worker TEXT, lease_until REAL NOT NULL DEFAULT 0,
 run_after REAL NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0, error TEXT);
CREATE TABLE IF NOT EXISTS token_seq(one INTEGER PRIMARY KEY CHECK(one=1), value INTEGER NOT NULL);
INSERT OR IGNORE INTO token_seq VALUES(1,0);
"""
MAX_ATTEMPTS = 5


class LostLease(Exception):
    pass


def enqueue(con, project_id, kind, payload, dedupe, stage):
    con.execute("INSERT OR IGNORE INTO jobs(project_id,kind,payload,dedupe,stage) VALUES(?,?,?,?,?)",
                (project_id, kind, json.dumps(payload, sort_keys=True), dedupe, stage))


def claim(con, worker, lease=30.0, now=None):
    """Take the next job whose earlier stages are finished, or None."""
    con.execute("BEGIN IMMEDIATE")
    try:
        now = time.time() if now is None else now  # after the wait for the lock, or the lease could be over before it starts
        con.execute("UPDATE jobs SET state='failed', error=COALESCE(error,'worker stopped responding') "
                    "WHERE state='running' AND lease_until<? AND attempts>=?", (now, MAX_ATTEMPTS))
        row = con.execute(
            "SELECT * FROM jobs j WHERE (state='queued' AND run_after<=? OR state='running' AND lease_until<?) "
            "AND NOT EXISTS(SELECT 1 FROM jobs e WHERE e.project_id=j.project_id AND e.stage<j.stage "
            "AND e.state IN ('queued','running','failed')) ORDER BY stage,id LIMIT 1", (now, now)).fetchone()
        if row is None:
            con.execute("COMMIT")
            return None
        con.execute("UPDATE token_seq SET value=value+1")
        token = con.execute("SELECT value FROM token_seq").fetchone()[0]
        con.execute("UPDATE jobs SET state='running',token=?,worker=?,lease_until=?,attempts=attempts+1 WHERE id=?",
                    (token, worker, now + lease, row["id"]))
        con.execute("COMMIT")
    except BaseException:
        con.execute("ROLLBACK")
        raise
    return {**dict(row), "token": token, "payload": json.loads(row["payload"]), "attempts": row["attempts"] + 1}


def waiting(con):
    """True while some job can still run, now or after its retry wait. Work behind a failed step can't."""
    return con.execute("SELECT 1 FROM jobs j WHERE state='running' OR state='queued' AND NOT EXISTS("
                       "SELECT 1 FROM jobs e WHERE e.project_id=j.project_id AND e.stage<j.stage AND e.state='failed')").fetchone() is not None


def check(con, job):
    row = con.execute("SELECT state,token FROM jobs WHERE id=?", (job["id"],)).fetchone()
    if row is None or row["state"] != "running" or row["token"] != job["token"]:
        raise LostLease(f"job {job['id']} was taken over")


def renew(con, job, lease=30.0):
    con.execute("BEGIN IMMEDIATE")  # wait for the lock first, then read the clock
    try:
        n = con.execute("UPDATE jobs SET lease_until=? WHERE id=? AND token=? AND state='running'",
                        (time.time() + lease, job["id"], job["token"])).rowcount
    finally:
        con.execute("COMMIT")
    if not n:
        raise LostLease(f"job {job['id']} was taken over")


def finish(con, job, write=None, done=True):
    """Save results and mark the job done in one transaction, or do neither. Only the worker that still holds the job can."""
    con.execute("BEGIN IMMEDIATE")
    try:
        check(con, job)
        if write:
            write()
        if done:
            con.execute("UPDATE jobs SET state='done',error=NULL WHERE id=?", (job["id"],))
        con.execute("COMMIT")
    except BaseException:
        con.execute("ROLLBACK")
        raise


def fail(con, job, error, not_before=0):
    """Retry later with growing, randomised waits; stop after MAX_ATTEMPTS. Returns what is written down about it."""
    last = job["attempts"] >= MAX_ATTEMPTS
    said = str(error)[:400] + (f". That was the last of {MAX_ATTEMPTS} tries, so it doesn't go on by itself" if last else "")
    wait = min(60, 2 ** job["attempts"]) * random.uniform(0.5, 1.0)
    con.execute("UPDATE jobs SET state=?,run_after=?,error=? WHERE id=? AND token=? AND state='running'",
                ("failed" if last else "queued", max(time.time() + wait, not_before), said, job["id"], job["token"]))
    if not_before:  # the vendor asked everyone to wait, so the project's other steps wait too
        con.execute("UPDATE jobs SET run_after=MAX(run_after,?) WHERE project_id=? AND state='queued'", (not_before, job["project_id"]))
    return said


def stop(con, job, error):
    """Stop the whole project at once: a person has to act first, and more tries could lock the account."""
    finish(con, job, lambda: con.execute("UPDATE jobs SET state='failed',error=? WHERE project_id=? AND (state='queued' OR id=?)",
                                         (str(error)[:500], job["project_id"], job["id"])), done=False)
