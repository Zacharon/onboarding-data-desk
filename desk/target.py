"""Stand-in for the new system the customer is moving into.

It is a separate database on purpose: like a real system, it can't share a
transaction with the queue. It accepts one chunk at a time, replaces that chunk
whole, and refuses a token older than the last one it saw for the chunk.
"""
import json
import sqlite3


class StaleWrite(Exception):
    pass


class Target:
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

    def put_chunk(self, project_id, chunk, token, rows):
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
        except BaseException:
            c.execute("ROLLBACK")
            raise

    def records(self, project_id, entity=None):
        q, a = "SELECT * FROM records WHERE project_id=?", [project_id]
        if entity:
            q, a = q + " AND entity=?", a + [entity]
        return [{**dict(r), "data": json.loads(r["data"])} for r in self.con.execute(q + " ORDER BY entity,key", a)]

    def keys(self, project_id, entity):
        return {r["key"] for r in self.con.execute("SELECT key FROM records WHERE project_id=? AND entity=?", (project_id, entity))}

    def remove_project(self, project_id, token):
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
