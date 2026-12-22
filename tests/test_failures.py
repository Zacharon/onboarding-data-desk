"""Failures found in review: each test here failed before its fix."""
import json
import os
import re
import sqlite3
import sys
import threading
import time
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_desk  # noqa: E402
from test_desk import ANN, BOT  # noqa: E402
from test_http_target import EQUIPMENT, ORDERS, Http  # noqa: E402

from desk import http_target, jobs, worker  # noqa: E402
from desk.core import Desk, Refused  # noqa: E402
from desk.http_target import HttpTarget  # noqa: E402
from desk.target import StaleWrite, Unavailable  # noqa: E402
from evals import chaos  # noqa: E402

ROW = {"entity": "equipment", "key": "A", "file_id": 1, "row_no": 2, "data": {"description": "new"}}
ONCE = HttpTarget._once


def once(self):
    """Run what is waiting, and don't come back for jobs that have to wait."""
    with mock.patch.object(jobs, "waiting", lambda con: False):
        worker.work(self.d.folder)


def answers(fake, path_end="/batch"):
    """Answer requests of one kind with fake(target, path, body, key) and leave the rest alone."""
    return mock.patch.object(HttpTarget, "_once", lambda t, path, body, key: fake(t, path, body, key) if path.endswith(path_end) else ONCE(t, path, body, key))


class Stopping(Http):
    def test_a_worker_that_lost_its_job_cannot_stop_the_project(self):
        self.ready(EQUIPMENT, ORDERS)
        self.d.start_load(BOT, "H")
        a = jobs.claim(self.d.con, "a", 30)
        self.d.con.execute("UPDATE jobs SET lease_until=0 WHERE id=?", (a["id"],))
        b = jobs.claim(self.d.con, "b", 30)
        self.assertEqual(a["id"], b["id"])
        before = [tuple(r) for r in self.d._all("SELECT id,state,error FROM jobs ORDER BY id")]
        with self.assertRaises(jobs.LostLease):
            jobs.stop(self.d.con, a, "refused the token")
        self.assertEqual([tuple(r) for r in self.d._all("SELECT id,state,error FROM jobs ORDER BY id")], before)
        jobs.stop(self.d.con, b, "refused the token")
        self.assertEqual({r["state"] for r in self.d._all("SELECT state FROM jobs WHERE error LIKE 'refused%'")}, {"failed"})

    def test_the_worker_lets_go_when_its_token_is_refused_late(self):
        self.ready(EQUIPMENT, ORDERS)
        self.d.start_load(BOT, "H")

        def refused(desk, job, pause=None):
            desk.con.execute("UPDATE jobs SET token=token+1,lease_until=? WHERE id=?", (time.time() + 60, job["id"]))
            raise http_target.Stopped("the new system refused the token")
        with mock.patch.object(Desk, "run_job", refused):
            once(self)
        self.assertNotIn("failed", {r["state"] for r in self.d._all("SELECT state FROM jobs")})


if __name__ == "__main__":
    unittest.main()
