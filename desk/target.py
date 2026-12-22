"""Where records are loaded to. `open_target` picks one.

Target is a practice system in a local file, used unless a web address is set.
It is a separate database on purpose: like a real system, it can't share a
transaction with the queue. It accepts one chunk at a time, replaces that chunk
whole, and refuses a token older than the last one it saw for the chunk.
HttpTarget, in http_target.py, has the same methods and talks to a vendor's API.
"""
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path


class StaleWrite(Exception):
    pass


class TargetError(Exception):
    """The new system couldn't do it. The message is safe to show: no token and no customer values."""


class Unavailable(TargetError):
    """It may work later, so the job is tried again, but not before the time the vendor gave, if it gave one."""

    def __init__(self, message, not_before=0):
        super().__init__(message)
        self.not_before = not_before


class Stopped(TargetError):
    """Trying again won't help until a person changes something."""


def differing(want, have):
    """Names of the fields that aren't exactly the same: a missing field isn't an empty one, 1 isn't "1", and an extra field counts."""
    def text(fields, k):
        return json.dumps(fields[k], sort_keys=True) if k in fields else None
    return [k for k in [*want, *(k for k in have if k not in want)] if text(want, k) != text(have, k)]


def open_target(folder):
    """The folder remembers its address, so a new terminal can't quietly load somewhere else."""
    folder, url = Path(folder), os.environ.get("DESK_TARGET_URL", "").strip().rstrip("/")
    ledger, local = folder / "http_target.db", folder / "target.db"
    if not url and not ledger.exists():
        return Target(local)
    if not ledger.exists() and local.exists():
        with closing(Target(local)) as t:
            if t.con.execute("SELECT 1 FROM records LIMIT 1").fetchone():
                raise ValueError("this data folder already loaded into the local practice system; use a new folder for a web address")
    from .http_target import HttpTarget
    return HttpTarget(folder, url, os.environ.get("DESK_TARGET_TOKEN", ""), float(os.environ.get("DESK_TARGET_TIMEOUT") or 30))


class Target:
    remote, where, run, recording = False, "a practice system on this computer", None, True

    def __init__(self, path):
        self.con = sqlite3.connect(path, timeout=30, isolation_level=None)
        self.con.row_factory = sqlite3.Row
        self.con.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS records(project_id INTEGER, entity TEXT, key TEXT, file_id INTEGER, row_no INTEGER,
          chunk TEXT, data TEXT, PRIMARY KEY(project_id,entity,key));
        CREATE INDEX IF NOT EXISTS by_chunk ON records(project_id,chunk);
        CREATE TABLE IF NOT EXISTS fences(project_id INTEGER, chunk TEXT, token INTEGER, PRIMARY KEY(project_id,chunk));
        """)

    def close(self):
        self.con.close()

    def put_chunk(self, project_id, chunk, token, rows):
        """Make the chunk hold exactly these rows. Returns {row number: (field, code, reason)} for refused rows."""
        c = self.con
        c.execute("BEGIN IMMEDIATE")
        try:
            # '*' is the fence for the whole project, raised when a load is undone.
            seen = c.execute("SELECT MAX(token) FROM fences WHERE project_id=? AND chunk IN (?,'*')", (project_id, chunk)).fetchone()[0]
            if seen and token < seen:
                raise StaleWrite(f"{chunk}: token {token} is older than {seen}")
            c.execute("INSERT INTO fences VALUES(?,?,?) ON CONFLICT DO UPDATE SET token=excluded.token", (project_id, chunk, token))
            c.execute("DELETE FROM records WHERE project_id=? AND chunk=?", (project_id, chunk))
            # A corrected ID may still sit in another chunk that hasn't been redone yet, so replace by ID.
            c.executemany("INSERT OR REPLACE INTO records VALUES(?,?,?,?,?,?,?)",
                          [(project_id, r["entity"], r["key"], r["file_id"], r["row_no"], chunk,
                            json.dumps(r["data"], sort_keys=True)) for r in rows])
            c.execute("COMMIT")
            return {}
        except BaseException:
            c.execute("ROLLBACK")
            raise

    def read(self, project_id, entity):
        """Everything the new system holds: this project's records, and the IDs of records it didn't create."""
        return self.records(project_id, entity), set()

    def removals(self, project_id, entity, keep, stored):
        """Which of the stored records a load that keeps these IDs would remove."""
        return [r for r in stored if r["key"] not in keep]

    def records(self, project_id, entity=None):
        q, a = "SELECT * FROM records WHERE project_id=?", [project_id]
        if entity:
            q, a = q + " AND entity=?", a + [entity]
        return [{**dict(r), "data": json.loads(r["data"])} for r in self.con.execute(q + " ORDER BY entity,key", a)]

    def keys(self, project_id, entity):
        return {r["key"] for r in self.con.execute("SELECT key FROM records WHERE project_id=? AND entity=?", (project_id, entity))}

    def remove_project(self, project_id, token, order=()):
        """Undo a load. Raising the project fence stops a late worker from putting rows back."""
        c = self.con
        c.execute("BEGIN IMMEDIATE")
        try:
            n = c.execute("DELETE FROM records WHERE project_id=?", (project_id,)).rowcount
            c.execute("INSERT INTO fences VALUES(?,'*',?) ON CONFLICT DO UPDATE SET token=excluded.token", (project_id, token))
            c.execute("COMMIT")
            return n
        except BaseException:
            c.execute("ROLLBACK")
            raise
