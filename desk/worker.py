"""Run queued jobs until there's nothing left.

usage: python -m desk.worker <data folder> [--name w1] [--lease 30] [--keep-running]
"""
import argparse
import os
import sqlite3
import threading
import time

from . import jobs
from .core import Desk
from .target import StaleWrite, Stopped


class Heartbeat:
    """Renew the lease on a second connection while the job runs."""

    def __init__(self, folder, job, lease):
        self.folder, self.job, self.lease, self.stop = folder, job, lease, threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True)

    def run(self):
        con = sqlite3.connect(self.folder / "desk.db", timeout=30, isolation_level=None)
        con.row_factory = sqlite3.Row
        while not self.stop.wait(self.lease / 3):
            try:
                jobs.renew(con, self.job, self.lease)
            except jobs.LostLease:
                break
            except sqlite3.OperationalError:
                continue
        con.close()

    def __enter__(self):
        self.thread.start()

    def __exit__(self, *_):
        self.stop.set()
        self.thread.join()


def work(folder, name="worker", lease=30.0, keep_running=False, pause=0.0):
    desk, done = Desk(folder), 0
    try:
        while True:
            job = jobs.claim(desk.con, name, lease)
            if job is None:
                if not keep_running and not jobs.waiting(desk.con):
                    return done
                time.sleep(0.1)
                continue
            try:
                with Heartbeat(desk.folder, job, lease):
                    desk.run_job(job, (lambda: time.sleep(pause)) if pause else None)
                done += 1
            except (jobs.LostLease, StaleWrite) as e:
                print(f"{name}: let go of job {job['id']}: {e}", flush=True)
            except Stopped as e:
                try:
                    jobs.stop(desk.con, job, e)
                    print(f"{name}: stopped: {e}", flush=True)
                except jobs.LostLease as lost:
                    print(f"{name}: let go of job {job['id']}: {lost}", flush=True)
            except Exception as e:
                jobs.fail(desk.con, job, f"{type(e).__name__}: {e}", getattr(e, "not_before", 0))
                print(f"{name}: job {job['id']} failed: {type(e).__name__}: {e}", flush=True)
    finally:
        desk.close()


if __name__ == "__main__":
    a = argparse.ArgumentParser()
    a.add_argument("folder")
    a.add_argument("--name", default=f"w{os.getpid()}")
    a.add_argument("--lease", type=float, default=30)
    a.add_argument("--keep-running", action="store_true")
    a.add_argument("--pause", type=float, default=0, help="seconds to wait between writing and finishing; only for crash tests")
    x = a.parse_args()
    print(f"{x.name}: finished {work(x.folder, x.name, x.lease, x.keep_running, x.pause)} jobs", flush=True)
