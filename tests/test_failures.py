"""Failures found in review and by the full failure test. Each finding has a test here that failed before its fix. A few tests are extra cover."""
import http.client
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

from desk import http_target, jobs, web, worker  # noqa: E402
from desk.core import Desk, Refused  # noqa: E402
from desk.http_target import HttpTarget  # noqa: E402
from desk.target import StaleWrite, Stopped, Unavailable  # noqa: E402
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


class LateWorker(Http):
    def replaced(self):
        """A newer worker loads the same chunk, and then everything is undone."""
        other = Desk(self.d.folder)
        try:
            other.target.put_chunk(1, "equipment:2", 6, [ROW])
            other.target.remove_project(1, 9, ["equipment"])
        finally:
            other.close()
        self.assertEqual(self.held(), {})

    def test_an_old_create_is_not_sent_after_undo(self):
        """The worker stops after saving the request and before sending it, for longer than the vendor remembers keys."""
        t, deliver = self.d.target, self.d.target._deliver

        def late(*a, **kw):
            t._deliver = deliver
            t.con.execute("UPDATE outbox SET at=at-?", (http_target.KEY_LIFE + 60,))
            self.replaced()
            self.vendor.store.con.execute("DELETE FROM answers")
            return deliver(*a, **kw)
        t._deliver = late
        with self.assertRaises(StaleWrite):
            t.put_chunk(1, "equipment:2", 5, [ROW])
        self.assertEqual(self.held(), {})

    def test_an_old_create_already_past_the_last_check_gets_the_first_answer(self):
        # Extra cover: this already worked.
        waiting = [1]

        def late(t, *request):
            if waiting:
                waiting.clear()
                self.replaced()
            return ONCE(t, *request)
        with answers(late), self.assertRaises(StaleWrite):
            self.d.target.put_chunk(1, "equipment:2", 5, [ROW])
        self.assertEqual((self.held(), self.ever_created()), ({}, 1))

    def test_a_request_too_old_to_trust_its_key_is_not_sent(self):
        t, deliver = self.d.target, self.d.target._deliver

        def late(*a, **kw):
            t._deliver = deliver
            t.con.execute("UPDATE outbox SET at=at-?", (http_target.KEY_LIFE + 60,))
            with mock.patch.object(http_target.time, "time", lambda real=time.time: real() + http_target.KEY_LIFE + 60):
                return deliver(*a, **kw)
        t._deliver = late
        with self.assertRaises(Unavailable):
            t.put_chunk(1, "equipment:2", 5, [ROW])
        self.assertEqual((self.writes(), len(self.outbox())), (0, 1))
        self.assertEqual(t.put_chunk(1, "equipment:2", 6, [ROW]), {})
        self.assertEqual((self.ever_created(), self.outbox()), (1, []))

    def outbox(self):
        return self.d.target.con.execute("SELECT * FROM outbox").fetchall()

    def test_undo_waits_until_an_old_write_is_settled(self):
        t = self.d.target
        with mock.patch.object(HttpTarget, "tries", 1):
            for end in ("/batch", "/lookup"):
                self.vendor.next = ["error_before_commit"]
                if not self.outbox():
                    with self.assertRaises(Unavailable):
                        t.put_chunk(1, "equipment:2", 5, [ROW])
                    t.con.execute("UPDATE outbox SET at=at-?", (http_target.KEY_LIFE + 60,))
                with answers(lambda *a: (503, None, b"{}"), end), self.assertRaises(Unavailable):
                    t.remove_project(1, 9, ["equipment"])
                self.assertEqual(len(self.outbox()), 1, "nothing may be forgotten while its result is unknown")
        self.vendor.next = []
        t.remove_project(1, 9, ["equipment"])
        self.assertEqual((self.held(), self.outbox()), ({}, []))

    def test_two_workers_overlap_and_the_paused_one_finishes_late(self):
        self.ready(EQUIPMENT, ORDERS)
        self.d.start_load(BOT, "H")
        paused, go, old = threading.Event(), threading.Event(), []

        def late(t, *request):
            if threading.current_thread() in old and not paused.is_set():
                paused.set()
                go.wait(60)
            return ONCE(t, *request)
        with mock.patch.object(worker, "Heartbeat", lambda *a: nullcontext()), answers(late):
            old.append(threading.Thread(target=worker.work, args=(self.d.folder, "old", 1.0)))
            old[0].start()
            try:
                self.assertTrue(paused.wait(30))
                worker.work(self.d.folder, "new")
                self.assertEqual((self.ever_created(), self.failing()), (5, []))
                self.assertTrue(old[0].is_alive(), "the old worker must still be in the middle of its request")
            finally:
                go.set()
                old[0].join(60)
        self.assertFalse(old[0].is_alive())
        self.assertEqual((self.ever_created(), self.failing()), (5, []))
        self.assertEqual({r["state"] for r in self.d._all("SELECT state FROM jobs")}, {"done"})
        self.assertGreater(self.d.report("H")["run"]["steps_repeated"], 0)


class ExactReport(Http):
    def test_missing_extra_and_retyped_fields_are_differences(self):
        self.ready(EQUIPMENT)
        self.load()
        digest = self.d.report("H")["digest"]
        held = self.held()
        nullable = next(k for k, v in self.stored()["B"].items() if v is None)

        def edit(key, fn):
            fields = dict(self.stored()[key])
            fn(fields)
            self.vendor.store.con.execute("UPDATE records SET fields=? WHERE id=?", (json.dumps(fields), held[key]["id"]))
        edit("A", lambda f: f.update(surprise="x"))
        edit("B", lambda f: f.pop(nullable))
        edit("C", lambda f: f.update(purchase_cost=str(f["purchase_cost"]) if not isinstance(f["purchase_cost"], str) else float(f["purchase_cost"])))
        report = self.d.report("H")
        self.assertFalse(report["go"])
        page = json.dumps(report, default=str)
        for name in ("surprise", nullable, "purchase_cost"):
            self.assertIn(name, page)
        with self.assertRaises(Refused):
            self.d.sign_off(ANN, "H", digest)
        self.d.start_load(BOT, "H", again=True)
        worker.work(self.d.folder)
        self.assertEqual(self.failing(), [])

    def test_a_link_that_is_not_text_is_a_broken_link(self):
        self.ready(EQUIPMENT, ORDERS)
        for wrong in (["A"], {"id": "A"}, 1):
            with self.subTest(wrong):
                self.d.start_load(BOT, "H", again=True)
                worker.work(self.d.folder)
                self.assertEqual(self.failing(), [])
                fields = {**self.stored("work_orders")["W1"], "asset_tag": wrong}
                self.vendor.store.con.execute("UPDATE records SET fields=? WHERE id=?", (json.dumps(fields), self.held("work_orders")["W1"]["id"]))
                report = self.d.report("H")
                self.assertIn(("different", "W1", ["asset_tag"]), [(x["what"], x["id"], x["fields"]) for x in report["differences"]])
                self.assertIn("work_orders: every asset_tag points to a loaded record", self.failing())
                with self.assertRaises(Refused):
                    self.d.sign_off(ANN, "H", report["digest"])

    def test_the_chaos_check_is_as_strict(self):
        self.assertTrue(chaos.same({"a": 1, "b": None}, {"b": None, "a": 1}))
        for have in ({"a": "1", "b": None}, {"a": 1}, {"a": 1, "b": None, "c": None}, {"a": 1.0, "b": None}, {"a": True, "b": None}):
            self.assertFalse(chaos.same({"a": 1, "b": None}, have), have)


class SigningOff(test_desk.Base):
    def test_a_repair_queued_after_the_report_was_read_stops_the_signature(self):
        for finish in (False, True):
            with self.subTest(finished=finish):
                name = f"H{finish}"
                self.ready([["A", "Pump", "", "", ""]], [["W", "A", "2025-01-05", "", "Open"]], name=name)
                self.load(name)
                real, digest = self.d.report, self.d.report(name)["digest"]

                def report(project):
                    out, other = real(project), Desk(self.d.folder)
                    other.start_load(BOT, name, again=True)
                    if finish:
                        worker.work(self.d.folder)
                    other.close()
                    return out
                with mock.patch.object(self.d, "report", report), self.assertRaises(Refused):
                    self.d.sign_off(ANN, name, digest)
                self.assertEqual(self.d._all("SELECT * FROM signoffs"), [])
                worker.work(self.d.folder)
                self.d.sign_off(ANN, name, self.d.report(name)["digest"])
                self.d.con.execute("DELETE FROM signoffs")


class VendorWords(Http):
    def test_a_token_that_looks_like_a_code_is_never_kept(self):
        token = "madeupfortests"
        self.vendor.token = token
        with mock.patch.dict(os.environ, {"DESK_TARGET_TOKEN": token}):
            self.d.close()
            self.d = Desk(self.d.folder)
            self.addCleanup(self.d.close)
            self.ready(EQUIPMENT)
            error = {"code": token, "field": token, "message": f"no {token} here"}

            def rows(t, path, body, key):
                n = len(json.loads(body)["operations"])
                return 200, None, json.dumps({"results": [{"status": "error", "error": error}] * n}).encode()
            replies = [lambda *a: (400, None, json.dumps({"error": error}).encode()), rows,
                       lambda t, path, body, key: (200, None, json.dumps({"results": [{"status": token}] * len(json.loads(body)["operations"])}).encode())]
            test_desk.Web.start(self)
            pages = ""
            for reply in replies:
                with answers(reply), mock.patch.object(jobs, "MAX_ATTEMPTS", 1):
                    self.d.start_load(BOT, "H", again=True) if self.d._all("SELECT * FROM jobs") else self.d.start_load(BOT, "H")
                    once(self)
                pages += test_desk.Web.ask(self, "GET", "/p/H")[1] + json.dumps(self.d.problems("H"), default=str)
            self.d.con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            self.assertNotIn(token, pages)
            for f in self.d.folder.rglob("*"):
                if f.is_file():
                    self.assertNotIn(token.encode(), f.read_bytes(), f.name)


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


class Waiting(Http):
    def test_nothing_is_sent_before_the_time_the_vendor_gave(self):
        self.ready(EQUIPMENT, ORDERS)
        self.d.start_load(BOT, "H")
        sent = []

        def limited(t, *request):
            sent.append(request)
            return 429, "3600", b"{}"
        with mock.patch.object(HttpTarget, "_once", limited):
            once(self)
            self.assertEqual(len(sent), 1)
            queued = [r["run_after"] for r in self.d._all("SELECT run_after FROM jobs WHERE state='queued'")]
            self.assertTrue(queued and min(queued) > time.time() + 3500, queued)
            other = Desk(self.d.folder)  # the time outlives the worker that heard it
            with self.assertRaises(Unavailable):
                other.target.read(1, "equipment")
            other.close()
            self.assertEqual((len(sent), self.waits), (1, []))
        with mock.patch.object(HttpTarget, "_once", limited), mock.patch.object(http_target.time, "time", lambda real=time.time: real() + 3700):
            with self.assertRaises(Unavailable):
                self.d.target.read(1, "equipment")
        self.assertEqual(len(sent), 2)

    def test_repeated_failures_are_named_even_with_a_time_to_wait(self):
        with mock.patch.object(HttpTarget, "_once", lambda *a: (503, "1", b"{}")), self.assertRaises(Unavailable) as e:
            self.d.target.read(1, "equipment")
        self.assertIn("isn't answering properly", str(e.exception))
        self.assertGreater(e.exception.not_before, time.time())

    def test_the_page_says_when_a_load_will_go_on(self):
        self.ready(EQUIPMENT, ORDERS)
        self.d.start_load(BOT, "H")
        with mock.patch.object(HttpTarget, "_once", lambda *a: (429, "3600", b"{}")):
            once(self)
        with mock.patch("desk.worker.work"):
            test_desk.Web.start(self)
        self.assertRegex(test_desk.Web.ask(self, "GET", "/p/H")[1], r"asked us to wait until 20\d\d-\d\d-\d\d \d\d:\d\d UTC")

    def test_a_refusal_that_is_not_json_is_final(self):
        t = self.d.target
        for status in (400, 404, 422):
            with self.subTest(status):
                n, row = [], {**ROW, "key": f"K{status}"}
                with answers(lambda *a: n.append(1) or (status, None, b"<html>no</html>")), self.assertRaises(http_target.RefusedRequest):
                    t.put_chunk(status, "equipment:2", 5, [row])
                self.assertEqual(len(n), 1)
                self.assertEqual(t.con.execute("SELECT COUNT(*) FROM outbox WHERE project_id=?", (status,)).fetchone()[0], 1, "something in between answered, so the write stays open")
                self.assertEqual(t.put_chunk(status, "equipment:2", 6, [row]), {})

    def test_an_ok_that_is_not_an_object_is_tried_again(self):
        for i, raw in enumerate((b"[]", b"<html>", b"null")):
            with self.subTest(raw):
                n = []
                with answers(lambda t, *request: (200, None, raw) if not n.append(1) and len(n) == 1 else ONCE(t, *request)):
                    self.assertEqual(self.d.target.put_chunk(i + 1, "equipment:2", 5, [{**ROW, "key": f"K{i}"}]), {})
                self.assertEqual((len(n), self.ever_created()), (2, i + 1))


class DryRun(Http):
    def kept(self):
        """Everything this app stores, as text."""
        out = {}
        for f in self.d.folder.rglob("*"):
            if f.suffix == ".db":
                con = sqlite3.connect(f)
                out[f.name] = list(con.iterdump())
                con.close()
            elif f.is_file() and not re.search(r"-(wal|shm)$", f.name):
                out[f.name] = f.read_bytes()
        return out

    def test_a_dry_run_changes_nothing_here_or_there(self):
        self.ready(EQUIPMENT)
        for loaded in (False, True):
            if loaded:
                self.load()
            before = self.kept()
            self.vendor.next_read = ["rate_limit", "error_before_commit"]
            self.d.preview("H")
            with mock.patch.object(HttpTarget, "_once", lambda *a: (429, "3600", b"{}")), self.assertRaises(Unavailable):
                self.d.preview("H")
            after = self.kept()
            for name in before:
                self.assertEqual(before[name], after[name], name)
            self.assertEqual(set(before), set(after))

    def test_a_dry_run_names_exactly_what_repair_removes(self):
        self.ready(EQUIPMENT)
        self.load()
        tag, a = self.d.target._tag(1), self.held()["A"]
        fields = json.dumps(self.stored()["A"])
        self.vendor.store.con.execute("INSERT INTO records(entity,external_id,source,version,fields) VALUES('equipment','A',?,1,?)", (a["source"], fields))
        self.vendor.store.con.execute("INSERT INTO records(entity,external_id,source,version,fields) VALUES('equipment','Z',?,1,?)", (tag + "1:99", fields))
        there = {r["id"]: r["external_id"] for r in self.vendor.store.rows("equipment")}
        files = self.d.preview("H")["files"]
        planned = [r["id"] for f in files for r in f["examples"]["remove"]]
        self.assertEqual(sum(f["remove"] for f in files), len(planned))
        self.d.start_load(BOT, "H", again=True)
        worker.work(self.d.folder)
        left = {r["id"] for r in self.vendor.store.rows("equipment")}
        self.assertEqual(planned, ["A"])
        self.assertEqual(sorted(planned), sorted(k for i, k in there.items() if i not in left))
        self.assertIn("Z", self.held())


class UndoWords(Http):
    def test_undo_says_it_takes_out_the_whole_project(self):
        self.ready(EQUIPMENT)
        self.load()
        self.vendor.store.change(self.held()["A"]["id"], description="x")
        self.d.start_load(BOT, "H", again=True)
        worker.work(self.d.folder)
        test_desk.Web.start(self)
        page = test_desk.Web.ask(self, "GET", "/p/H/report")[1]
        for words in ("every record this project created", "all its loads and repairs", "earlier values"):
            self.assertIn(words, page)
        self.d.undo_load(ANN, "H")
        worker.work(self.d.folder)
        self.assertEqual(self.held(), {})
        self.assertEqual("every record removed, from all loads and repairs", self.d._all("SELECT * FROM log ORDER BY rowid DESC")[0]["detail"])



class UnfinishedUndo(Http):
    """A failed undo has taken some records out. Only finishing it may come next."""

    def blocked(self):
        self.ready([*EQUIPMENT, ["D", "Cart", "", "a lot", "Active"]])
        self.load()
        self.assertEqual(sorted(self.held()), ["A", "B", "C"])
        theirs = self.vendor.store.add("work_orders", "W9", {"asset_tag": "A"})
        self.d.undo_load(ANN, "H")
        worker.work(self.d.folder)
        self.assertEqual(sorted(self.held()), ["A"])
        self.vendor.store.remove(theirs)
        return self.ever_created()

    def page(self, method="GET", path="/p/H", fields=None):
        if not hasattr(self, "app"):
            with mock.patch("desk.worker.work"):
                test_desk.Web.start(self)
        return test_desk.Web.ask(self, method, path, fields)

    def test_a_changed_decision_cannot_turn_it_into_a_load(self):
        made = self.blocked()
        self.d.decide(ANN, "H", "equipment", [5], None, "skip", "not theirs")
        for again in (False, True):
            with self.assertRaisesRegex(Refused, "still being taken out"):
                self.d.start_load(BOT, "H", again=again)
        body = self.page()[1]
        self.assertIn("Finish taking the records out", body)
        self.assertNotIn("Load again", body)
        with mock.patch("desk.worker.work"):
            self.page("POST", "/p/H/report/undo", {"sure": "yes"})
        worker.work(self.d.folder)
        self.assertEqual((self.held(), self.ever_created()), ({}, made))
        self.assertFalse(self.d._one("SELECT 1 FROM jobs WHERE state!='done'"))

    def test_it_can_be_finished_when_a_mapping_waits_for_approval(self):
        self.blocked()
        self.d.con.execute("UPDATE mappings SET approved_by=NULL")
        self.assertIn("Finish taking the records out", self.page()[1])
        self.d.undo_load(ANN, "H")
        worker.work(self.d.folder)
        self.assertEqual(self.held(), {})


class TooBig(Http):
    """Something between here and the vendor refuses large requests with a page of HTML."""

    def limit(self, size, path_end=""):
        self.sizes = []

        def fake(t, path, body, key):
            if body is not None and path.endswith(path_end):
                self.sizes.append(len(body))
                if len(body) > size:
                    return 413, None, b"<html>too large</html>"
            return ONCE(t, path, body, key)
        return mock.patch.object(HttpTarget, "_once", fake)

    def rows(self, n, **more):
        return [{**ROW, "key": f"K{i:03}", "row_no": i + 2, "data": {"description": "new"}, **more} for i in range(n)]

    def outbox(self):
        return self.d.target.con.execute("SELECT COUNT(*) FROM outbox").fetchone()[0]

    def an_hour_passes(self):
        self.d.target.con.execute("UPDATE outbox SET unknown=unknown-? WHERE unknown>0", (http_target.LATE + 60,))

    def first_try(self, does, status=413, answer=b"<html>"):
        """The first write does something and its answer is lost. The second one is refused. The rest go through."""
        n = []

        def fake(t, *request):
            n.append(request)
            if len(n) == 1:
                does(t, *request)
                raise TimeoutError
            return (status, None, answer) if len(n) == 2 else ONCE(t, *request)
        return answers(fake)

    def test_a_first_try_that_lands_late_does_not_make_copies(self):
        t, late = self.d.target, []
        with self.first_try(lambda t, *request: late.append(request)):
            with self.assertRaises(Unavailable) as x:
                t.put_chunk(1, "equipment:2", 5, self.rows(2))
            self.assertGreater(x.exception.not_before, time.time() + 3000)
            self.assertEqual(self.outbox(), 1)
            ONCE(t, *late[0])
            self.assertEqual(t.put_chunk(1, "equipment:2", 6, self.rows(2)), {})
        self.assertEqual((len(self.held()), self.ever_created(), self.outbox()), (2, 2, 0))

    def test_a_refusal_after_a_lost_try_does_not_let_go_of_it_either(self):
        t, late = self.d.target, []
        with self.first_try(lambda t, *request: late.append(request), 400, b'{"error":{"code":"bad_request"}}'):
            with self.assertRaises(Stopped):
                t.put_chunk(1, "equipment:2", 5, self.rows(2))
            self.assertEqual(self.outbox(), 1)
            ONCE(t, *late[0])
            self.assertEqual(t.put_chunk(1, "equipment:2", 6, self.rows(2)), {})
        self.assertEqual((len(self.held()), self.ever_created(), self.outbox()), (2, 2, 0))

    def test_a_first_try_that_never_lands_holds_the_load_up_for_an_hour_at_most(self):
        t = self.d.target
        with self.first_try(lambda *_: None), self.assertRaises(Unavailable):
            t.put_chunk(1, "equipment:2", 5, self.rows(10))
        with self.limit(700):
            with self.assertRaises(Unavailable):
                t.put_chunk(1, "equipment:2", 6, self.rows(10))
            self.an_hour_passes()
            self.assertEqual(t.put_chunk(1, "equipment:2", 7, self.rows(10)), {})
        self.assertEqual((len(self.held()), self.ever_created(), self.outbox()), (10, 10, 0))

    def worker_after_a_lost_try(self, lands):
        """A real worker and its job queue. The first try gets no answer, and the retries are refused. The hour is cut to 1.5 seconds."""
        self.ready(EQUIPMENT, ORDERS)
        sent = []

        def fake(t, *request):
            sent.append((time.time(), request))
            if len(sent) == 1:
                raise TimeoutError
            if len(sent) == 3 and lands:
                ONCE(t, *sent[0][1])
            return (413, None, b"<html>") if request == sent[0][1] else ONCE(t, *request)
        with mock.patch.object(http_target, "LATE", 1.5), answers(fake):
            self.load()
        self.assertGreater(sent[2][0] - sent[0][0], 1.4)
        self.assertEqual((sorted(self.held()), sorted(self.held("work_orders"))), (["A", "B", "C"], ["W1", "W2"]))
        self.assertEqual((self.ever_created(), self.outbox()), (5, 0))
        self.assertTrue(self.d.report("H")["go"])

    def test_a_worker_goes_on_by_itself_when_the_first_try_landed_late(self):
        self.worker_after_a_lost_try(True)

    def test_a_worker_goes_on_by_itself_when_the_first_try_never_landed(self):
        self.worker_after_a_lost_try(False)

    def test_one_record_of_a_lost_try_does_not_prove_that_the_rest_will_not_come(self):
        """A vendor that saves a batch record by record has saved one of them when the app looks."""
        t, sent = self.d.target, []

        def save(t, some):
            path, body, key = sent[0]
            for i in some:
                ONCE(t, path, json.dumps({"operations": [json.loads(body)["operations"][i]]}), f"{key}-{i}")

        def fake(t, *request):
            sent.append(request)
            if len(sent) == 1:
                save(t, [0])
                raise TimeoutError
            return (413, None, b"<html>") if request == sent[0] else ONCE(t, *request)
        with answers(fake):
            for token in (5, 6):
                with self.assertRaises(Unavailable):
                    t.put_chunk(1, "equipment:2", token, self.rows(4))
            save(t, [1, 2, 3])
            self.assertEqual(t.put_chunk(1, "equipment:2", 7, self.rows(4)), {})
        self.assertEqual((len(self.held()), self.ever_created(), self.outbox()), (4, 4, 0))

    def test_part_of_a_lost_try_is_kept_when_the_rest_never_comes(self):
        t, n = self.d.target, []

        def fake(t, path, body, key):
            n.append(body)
            if len(n) == 1:
                ONCE(t, path, json.dumps({"operations": json.loads(body)["operations"][:1]}), "part")
                raise TimeoutError
            return (413, None, b"<html>") if body == n[0] else ONCE(t, path, body, key)
        with answers(fake):
            with self.assertRaises(Unavailable):
                t.put_chunk(1, "equipment:2", 5, self.rows(4))
            self.an_hour_passes()
            self.assertEqual(t.put_chunk(1, "equipment:2", 6, self.rows(4)), {})
        self.assertEqual((len(self.held()), self.ever_created(), self.outbox()), (4, 4, 0))

    def test_a_page_from_something_in_between_is_no_proof_that_the_vendor_did_nothing(self):
        t, sent = self.d.target, []

        def fake(t, *request):
            sent.append(request)
            return (404, None, b"<html>") if len(sent) == 1 else (400, None, b'{"error":{"code":"bad_request"}}') if len(sent) == 2 else ONCE(t, *request)
        with answers(fake):
            for token in (5, 6):
                with self.assertRaises(Stopped):
                    t.put_chunk(1, "equipment:2", token, self.rows(2))
            self.assertEqual(self.outbox(), 1)
            ONCE(t, *sent[0])
            self.assertEqual(t.put_chunk(1, "equipment:2", 7, self.rows(2)), {})
        self.assertEqual((len(self.held()), self.ever_created(), self.outbox()), (2, 2, 0))

    def test_a_rate_limit_before_it_is_no_reason_to_wait(self):
        n = []

        def fake(t, *request):
            n.append(1)
            return (429, "1", b"{}") if len(n) == 1 else (413, None, b"<html>") if len(n) == 2 else ONCE(t, *request)
        with answers(fake):
            self.assertEqual(self.d.target.put_chunk(1, "equipment:2", 5, self.rows(4)), {})
        self.assertEqual((self.ever_created(), self.outbox()), (4, 0))

    def test_a_saved_update_is_not_held_as_too_large_and_then_deleted(self):
        t = self.d.target
        t.put_chunk(1, "equipment:2", 5, self.rows(1))
        with self.first_try(ONCE):
            self.assertEqual(t.put_chunk(1, "equipment:2", 6, self.rows(1, data={"description": "newer"})), {})
        self.assertEqual(t.tidy(1, 7, ["equipment"]), 0)
        self.assertEqual([r["fields"]["description"] for r in self.held().values()], ["newer"])
        self.assertEqual(self.outbox(), 0)

    def test_taking_records_out_goes_on_after_a_refusal(self):
        """One record has a new ID at the vendor, so the pages were read. They are out of date after the first try."""
        t = self.d.target
        t.put_chunk(1, "equipment:2", 5, self.rows(6))
        self.vendor.store.con.execute("UPDATE records SET external_id='renamed' WHERE external_id='K000'")
        with self.first_try(ONCE):
            t.remove_project(1, 9, ["equipment"])
        self.assertEqual((self.held(), self.outbox()), ({}, 0))

    def test_a_load_goes_on_in_smaller_requests(self):
        t = self.d.target
        with self.limit(700):
            self.assertEqual(t.put_chunk(1, "equipment:2", 5, self.rows(100)), {})
            self.assertEqual((len(self.held()), self.ever_created(), self.outbox()), (100, 100, 0))
            self.assertLess(sum(s > 700 for s in self.sizes), 20, "it should remember the size that worked")
            self.assertEqual(t.remove_project(1, 9, ["equipment"]), 100)
        self.assertEqual(self.held(), {})

    def test_a_request_saved_by_an_earlier_worker_is_not_sent_for_ever(self):
        t = self.d.target
        with mock.patch.object(HttpTarget, "_once", mock.Mock(side_effect=KeyboardInterrupt)), self.assertRaises(KeyboardInterrupt):
            t._send(1, "equipment:2", 5, "equipment", [{"op": "create", "external_id": r["key"], "source": f"{t._tag(1)}1:{r['row_no']}", "fields": r["data"]} for r in self.rows(40)])
        self.assertEqual(self.outbox(), 1)
        with self.limit(700):
            with self.assertRaises(Unavailable):  # that worker may have stopped after sending it
                t.put_chunk(1, "equipment:2", 6, self.rows(40))
            self.an_hour_passes()
            self.assertEqual(t.put_chunk(1, "equipment:2", 7, self.rows(40)), {})
        self.assertEqual((len(self.held()), self.ever_created(), self.outbox()), (40, 40, 0))

    def test_what_the_vendor_did_save_is_adopted_and_not_made_twice(self):
        """The vendor saved the first try and the answer was lost. The second try is refused on the way."""
        t, n = self.d.target, []

        def fake(t, path, body, key):
            n.append(1)
            if len(n) == 1:
                ONCE(t, path, body, key)
                raise ConnectionResetError
            return (413, None, b"<html>") if len(n) == 2 else ONCE(t, path, body, key)
        with answers(fake):
            self.assertEqual(t.put_chunk(1, "equipment:2", 5, self.rows(10)), {})
        self.assertEqual((len(self.held()), self.ever_created(), self.outbox()), (10, 10, 0))

    def test_one_row_that_is_too_large_is_held_and_the_rest_load(self):
        rows = self.rows(8)
        rows[3]["data"] = {"description": "x" * 2000}
        with self.limit(900, "/batch"):
            refused = self.d.target.put_chunk(1, "equipment:2", 5, rows)
        self.assertEqual({k: v[1] for k, v in refused.items()}, {5: "too_big"})
        self.assertEqual((len(self.held()), self.outbox()), (7, 0))
        self.assertIn("too_big", web.CODES)


class SharedWait(Http):
    """A wait the vendor asks for holds for every worker, however the answer arrives."""

    def saved(self):
        row = self.d.target.con.execute("SELECT value FROM about WHERE name='next_allowed'").fetchone()
        return float(row[0]) if row else 0

    def test_a_wait_counts_even_when_the_rest_of_the_answer_is_lost(self):
        class Short:
            status, headers = 429, {"Retry-After": "40"}

            def read(self):
                raise http.client.IncompleteRead(b"{")
        real, n = http.client.HTTPConnection.getresponse, []
        with mock.patch.object(http.client.HTTPConnection, "getresponse", lambda c: real(c) if n.append(1) or len(n) > 1 else Short()):
            self.d.target.read(1, "equipment")
        self.assertEqual(len(self.waits), 1)
        self.assertGreaterEqual(self.waits[0], 40)

    def test_the_wait_is_saved_before_the_rest_of_the_answer_is_read(self):
        """The rest can take a while, and another worker may ask in the meantime."""
        test, seen = self, []

        class Slow:
            status, headers = 429, {"Retry-After": "40"}

            def read(self):
                seen.append(test.saved() - time.time())
                return b"{}"
        real, n = http.client.HTTPConnection.getresponse, []
        with mock.patch.object(http.client.HTTPConnection, "getresponse", lambda c: real(c) if n.append(1) or len(n) > 1 else Slow()):
            self.d.target.read(1, "equipment")
        self.assertGreater(seen[0], 35)

    def test_a_second_worker_waits_too(self):
        other, order = Desk(self.d.folder), []
        self.addCleanup(other.close)

        def fake(t, *request):
            order.append("first" if t is self.d.target else "second")
            return (429, "60", b"{}") if len(order) == 1 else ONCE(t, *request)

        def sleep(seconds):
            if not self.waits:  # the first worker has just been told to wait
                self.waits.append(seconds)
                other.target.read(1, "equipment")
                self.assertEqual(order, ["first", "second"])
                self.assertGreater(sum(self.waits[1:]), 50, "the second worker asked without waiting")
            else:
                self.waits.append(seconds)
        with mock.patch.object(HttpTarget, "_once", fake), mock.patch.object(HttpTarget, "sleep", staticmethod(sleep)):
            self.d.target.read(1, "equipment")
        self.assertEqual(order, ["first", "second", "first"])

    def test_a_wait_given_to_another_worker_meanwhile_is_respected(self):
        """This worker is between two tries of its own when another one is told to wait."""
        n = []

        def fake(t, *request):
            n.append(1)
            if len(n) == 1:
                t.con.execute("INSERT INTO about VALUES('next_allowed',?)", (repr(time.time() + 90),))
                return 500, None, b"{}"
            return ONCE(t, *request)
        with mock.patch.object(HttpTarget, "_once", fake):
            self.d.target.read(1, "equipment")
        self.assertGreater(sum(self.waits), 80)

    def test_a_shorter_wait_never_replaces_a_longer_one(self):
        self.d.target.read(1, "equipment")
        until = time.time() + 200
        replies = [(429, "5", b"{}")]

        def fake(t, *request):
            if replies:
                t.con.execute("INSERT INTO about VALUES('next_allowed',?)", (repr(until),))
                return replies.pop()
            return ONCE(t, *request)
        with mock.patch.object(HttpTarget, "_once", fake):
            self.d.target.read(1, "equipment")
        self.assertEqual(self.saved(), until)


class LostClaim(Http):
    def test_a_worker_whose_job_was_taken_over_sends_nothing(self):
        """It stops after saving the request, for longer than its lease. The next worker has the job but hasn't written yet."""
        self.ready(EQUIPMENT)
        self.d.start_load(BOT, "H")
        self.d.run_job(jobs.claim(self.d.con, "index"))
        job, t = jobs.claim(self.d.con, "first"), self.d.target
        deliver, second = t._deliver, {}

        def late(*a):
            self.d.con.execute("UPDATE jobs SET lease_until=0 WHERE id=?", (job["id"],))
            second.update(jobs.claim(self.d.con, "second"))
            return deliver(*a)
        with mock.patch.object(t, "_deliver", late), self.assertRaises(jobs.LostLease):
            self.d.run_job(job)
        self.assertEqual((second["id"], self.writes(), self.held()), (job["id"], 0, {}))
        self.d.run_job(second)
        self.assertEqual((len(self.held()), self.ever_created()), (3, 3))


class Renamed(Http):
    def test_a_record_the_vendor_renamed_is_removed_as_the_preview_said(self):
        self.ready(EQUIPMENT)
        self.load()
        con = self.vendor.store.con
        con.execute("UPDATE records SET external_id='Z',version=version+1 WHERE external_id='A'")
        con.commit()
        self.d.approve(ANN, "H", "equipment", self.d.edit(BOT, "H", "equipment", {**test_desk.EQ_MAP, "asset_tag": "Name", "description": "Tag"})["digest"])
        said = self.d.preview("H")
        self.assertIn("Z", json.dumps(said))
        self.load()
        self.assertEqual(sorted(self.held()), ["BED", "FAN", "PUMP"])
        self.assertEqual(self.failing(), [])


if __name__ == "__main__":
    unittest.main()
