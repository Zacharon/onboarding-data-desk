import json
import os
import subprocess
import sys
import threading
import time
import unittest
from contextlib import redirect_stdout
from email.utils import formatdate
from io import StringIO
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_desk  # noqa: E402
from test_desk import ANN, BOT, ROOT  # noqa: E402

from desk import __main__ as cli  # noqa: E402
from desk import http_target, worker  # noqa: E402
from desk.core import Desk, Refused  # noqa: E402
from desk.http_target import HttpTarget  # noqa: E402
from desk.target import StaleWrite, Stopped, Target, Unavailable  # noqa: E402
from standin.api import FAULTS, StandIn  # noqa: E402

FAKE = "-".join(["made", "up", "for", "tests"])
EQUIPMENT = [["A", "Pump", "2020-01-02", "5", "Active"], ["B", "Bed", "", "", "Active"], ["C", "Fan", "", "70", "Active"]]
ORDERS = [["W1", "A", "2025-01-05", "", "Open"], ["W2", "B", "2025-01-06", "", "Open"]]


class Http(test_desk.Base):
    """Each test gets its own stand-in vendor. Waits between tries are recorded, not slept."""

    def setUp(self):
        self.waits = []
        self.vendor = StandIn(":memory:", FAKE, hang=2.5)
        self.addCleanup(self.vendor.store.con.close)
        threading.Thread(target=self.vendor.server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(self.vendor.server.server_close)
        self.addCleanup(self.vendor.server.shutdown)
        for p in (mock.patch.dict(os.environ, {"DESK_TARGET_URL": self.vendor.url, "DESK_TARGET_TOKEN": FAKE, "DESK_TARGET_TIMEOUT": "20"}),
                  mock.patch.object(HttpTarget, "sleep", staticmethod(self.waits.append))):
            p.start()
            self.addCleanup(p.stop)
        super().setUp()

    def held(self, entity="equipment"):
        return {r["external_id"]: r for r in self.vendor.store.rows(entity)}

    def hold_late_write(self):
        """Keep a late write at the vendor. Calling the result lets it land and waits until it has."""
        go, landed, batch = threading.Event(), threading.Event(), self.vendor.batch

        def held(entity, key, body, fault):
            if fault != "late_commit":
                return batch(entity, key, body, fault)
            go.wait(60)
            try:
                return batch(entity, key, body, fault)
            finally:
                landed.set()

        def land():
            self.assertFalse(landed.is_set(), "the write landed too early to prove anything")
            go.set()
            self.assertTrue(landed.wait(30), "the write never landed")
        self.vendor.hang, self.vendor.batch = 0, held
        self.addCleanup(go.set)
        return land

    def ever_created(self):
        """How many records the vendor ever made. It never reuses a number, so a duplicate that was later removed still shows."""
        row = self.vendor.store.con.execute("SELECT seq FROM sqlite_sequence WHERE name='records'").fetchone()
        return row[0] if row else 0

    def failing(self, name="H"):
        """Failing checks. Tests that load equipment alone are not marked down for the missing second file."""
        return [c["name"] for c in self.d.report(name)["checks"] if not c["ok"] and c["name"] != "Every expected file was added"]

    def writes(self):
        return sum(call == "batch" for call, _ in self.vendor.seen)


class Loading(Http):
    def test_a_load_is_read_back_over_every_page_and_signed(self):
        self.vendor.page = 40
        n = 130
        self.ready([[f"T{i}", "x", "", "9", ""] for i in range(n)], [[f"W{i}", f"T{i}", "2025-01-05", "", "Open"] for i in range(n)])
        self.load()
        self.assertEqual([len(self.held(e)) for e in ("equipment", "work_orders")], [n, n])
        self.assertEqual(self.ever_created(), 2 * n)
        self.assertEqual(self.failing(), [])
        self.assertGreater(sum(call == "page" for call, _ in self.vendor.seen), 6)
        self.d.sign_off(ANN, "H", self.d.report("H")["digest"])
        self.assertEqual(self.d.report("H")["signed_off"]["by"], "Ann")

    def test_every_loud_fault_ends_with_each_record_made_once(self):
        for i, fault in enumerate(f for f in FAULTS if not f.startswith("silent")):
            with self.subTest(fault), mock.patch.dict(os.environ, {"DESK_TARGET_TIMEOUT": "1" if "timeout" in fault or "late" in fault else "20"}):
                before, name = self.ever_created(), f"H{i}"
                self.ready([[f"{i}{t}", *r] for t, *r in EQUIPMENT], name=name)
                land = self.hold_late_write() if fault == "late_commit" else None
                self.vendor.next = [fault]
                self.load(name)
                self.assertEqual(self.vendor.next, [], "the fault was never used")
                if land:
                    land()  # the write the caller gave up on
                self.assertEqual(self.ever_created() - before, 3)
                self.assertEqual(self.failing(name), [])

    def test_the_vendors_wait_is_respected_as_seconds_or_a_date(self):
        for after, least in (("7", 7), (formatdate(time.time() + 60, usegmt=True), 50)):
            self.waits.clear()
            self.d.target.con.execute("DELETE FROM about WHERE name='next_allowed'")  # no time passes here, so the last wait would still count
            self.vendor.retry_after, self.vendor.next_read = after, ["rate_limit"]
            self.d.target.read(1, "equipment")
            self.assertEqual(len(self.waits), 1)
            self.assertGreaterEqual(self.waits[0], least)

    def test_tries_and_waits_are_bounded_and_spread_out(self):
        self.vendor.next_read = ["error_before_commit"] * 50
        with self.assertRaises(Unavailable):
            self.d.target.read(1, "equipment")
        self.assertEqual(50 - len(self.vendor.next_read), http_target.TRIES)
        self.assertEqual(len(self.waits), http_target.TRIES - 1)
        for i, w in enumerate(self.waits, 1):
            self.assertTrue(0.25 * 2 ** i * 0.5 <= w <= min(8, 0.25 * 2 ** i), self.waits)
        self.assertTrue(any(w < 0.99 * min(8, 0.25 * 2 ** i) for i, w in enumerate(self.waits, 1)), "waits need some chance in them, or every worker comes back at once")
        self.waits.clear()
        self.vendor.next_read, self.vendor.retry_after = ["rate_limit"], 100_000
        with self.assertRaises(Unavailable):
            self.d.target.read(1, "equipment")
        self.assertEqual(self.waits, [], "a wait of a day belongs to the operator, not to one request")

    def test_an_expired_token_stops_at_once_and_is_never_shown(self):
        self.ready(EQUIPMENT, ORDERS)
        self.vendor.expired, said = True, StringIO()
        with redirect_stdout(said):
            self.load()
        self.assertEqual(len(self.vendor.seen), 1, "a refused token must not be tried again")
        self.assertEqual({r["state"] for r in self.d._all("SELECT state FROM jobs WHERE kind!='index'")}, {"failed"})
        why = self.d._one("SELECT error FROM jobs WHERE state='failed'")["error"]
        self.assertIn("refused the token", why)
        self.assertIn("refused the token", said.getvalue())
        self.vendor.expired = False
        self.load()
        self.assertEqual(self.failing(), [])
        self.assertEqual(self.ever_created(), 5)
        kept = b"".join(p.read_bytes() for p in self.d.folder.iterdir())
        self.assertIn(b"token_refused", kept)
        self.assertNotIn(FAKE.encode(), kept)
        self.assertNotIn(FAKE, said.getvalue())

    def test_a_reason_that_repeats_the_token_is_cleaned(self):
        self.assertEqual(self.d.target._clean(f"Key {FAKE}\n is  wrong."), "Key [token] is wrong")

    def test_a_refused_row_is_held_with_the_vendors_reason_and_the_rest_load(self):
        self.vendor.max_cost = 60
        self.ready(EQUIPMENT, [*ORDERS, ["W3", "C", "2025-01-07", "", "Open"]])
        self.load()
        self.assertEqual(sorted(self.held()), ["A", "B"])
        self.assertEqual(self.codes(), {(4, "purchase_cost"): "vendor_rejected", (4, "asset_tag"): "no_match"})
        x = next(x for x in self.d.problems("H") if x["code"] == "vendor_rejected")
        self.assertIn("purchase_cost can't be more than 60", x["message"])
        self.assertEqual(x["raw"], "70.00")
        r = self.d.report("H")
        self.assertFalse(r["go"])
        self.assertIn("3 rows = 2 loaded + 0 merged + 1 held + 0 skipped", [c["detail"] for c in r["checks"]])
        self.assertEqual(r["run"]["held_by_reason"], {"vendor_rejected": 1, "no_match": 1})
        self.d.decide(ANN, "H", "equipment", [4], "purchase_cost", "set", "Pat confirmed", "55")
        self.load()
        self.assertEqual(self.failing(), [])
        self.assertEqual(self.ever_created(), 6)

    def test_a_row_that_is_refused_later_leaves_nothing_behind(self):
        self.ready(EQUIPMENT)
        self.load()
        self.d.approve(ANN, "H", "equipment", self.d.edit(BOT, "H", "equipment", {**test_desk.EQ_MAP, "description": None})["digest"])
        self.vendor.max_cost = 60
        self.load()
        self.assertEqual(sorted(self.held()), ["A", "B"])
        self.assertEqual(self.codes(), {(4, "purchase_cost"): "vendor_rejected"})

    def test_skipped_equipment_goes_after_the_work_orders_that_used_it(self):
        self.ready(EQUIPMENT[:2], ORDERS)
        self.load()
        self.d.approve(ANN, "H", "equipment", self.d.edit(BOT, "H", "equipment", {**test_desk.EQ_MAP, "asset_tag": "Name", "description": "Tag"})["digest"])
        self.load()
        self.assertEqual((sorted(self.held()), self.held("work_orders")), (["BED", "PUMP"], {}))

    def test_someone_elses_record_is_never_changed(self):
        theirs = self.vendor.store.add("equipment", "A", {"description": "Theirs"})
        self.ready(EQUIPMENT)
        self.load()
        self.assertEqual(self.codes(), {(2, "asset_tag"): "already_there"})
        self.assertEqual([(r["id"], r["fields"]) for r in self.vendor.store.rows("equipment", "external_id='A'")], [(theirs, {"description": "Theirs"})])

    def test_a_record_changed_between_reading_and_writing_is_looked_at_again(self):
        self.ready(EQUIPMENT)
        self.load()
        rec, real, once = self.held()["A"]["id"], HttpTarget._lookup, []
        self.vendor.store.change(rec, description="edited once")

        def look(target, *a):
            found = real(target, *a)
            if not once:
                once.append(self.vendor.store.change(rec, description="edited again"))
            return found
        with mock.patch.object(HttpTarget, "_lookup", look):
            self.d.start_load(BOT, "H", again=True)
            worker.work(self.d.folder)
        self.assertEqual(self.held()["A"]["fields"]["description"], "Pump")
        self.assertEqual(self.ever_created(), 3)


class Recovery(Http):
    def test_a_worker_killed_after_the_vendor_saved_but_before_it_heard(self):
        self.ready(EQUIPMENT, ORDERS)
        self.d.start_load(BOT, "H")
        self.vendor.hang, self.vendor.next = 30, ["timeout_after_commit"]
        p = subprocess.Popen([sys.executable, "-m", "desk.worker", str(self.d.folder), "--lease", "1"], cwd=ROOT, stdout=subprocess.DEVNULL)
        try:
            end = time.time() + 60
            while self.ever_created() < 3 and time.time() < end:
                time.sleep(0.05)
        finally:
            p.kill()
            p.wait(timeout=30)
        self.assertEqual(self.ever_created(), 3)
        self.assertEqual(self.d.target.con.execute("SELECT COUNT(*) FROM outbox").fetchone()[0], 1, "the answer must not have arrived")
        worker.work(self.d.folder)
        self.assertEqual(self.ever_created(), 5)
        self.assertEqual(self.failing(), [])
        self.assertGreater(self.d.report("H")["run"]["steps_repeated"], 0)

    def test_a_request_still_on_its_way_when_the_next_worker_starts(self):
        """Looking the ID up isn't enough here: the vendor hasn't saved the record yet, and will."""
        self.ready(EQUIPMENT)
        land, self.vendor.next = self.hold_late_write(), ["late_commit"]
        with mock.patch.dict(os.environ, {"DESK_TARGET_TIMEOUT": "1"}), mock.patch.object(HttpTarget, "tries", 1), mock.patch.object(worker.jobs, "MAX_ATTEMPTS", 1):
            self.load()
        self.assertEqual(self.ever_created(), 0)
        self.load()
        land()
        self.assertEqual(self.ever_created(), 3)
        self.assertEqual(self.failing(), [])

    def test_an_old_request_is_looked_up_instead_of_sent_again(self):
        """Vendors forget idempotency keys. After that, sending the same create again would make a second record."""
        self.ready(EQUIPMENT)
        self.vendor.next = ["drop_after_commit"] * 6
        with mock.patch.object(worker.jobs, "MAX_ATTEMPTS", 1):
            self.load()
        self.assertEqual(self.ever_created(), 3)
        self.vendor.store.con.execute("DELETE FROM answers")
        self.d.target.con.execute("UPDATE outbox SET at=at-?", (http_target.KEY_LIFE + 60,))
        self.load()
        self.assertEqual(self.ever_created(), 3)
        self.assertEqual(self.failing(), [])

    def test_a_duplicate_that_does_get_made_is_removed(self):
        """The guarantee depends on the vendor keeping keys. If it forgets early, the extra copy is found and taken out."""
        self.ready(EQUIPMENT)
        self.vendor.next = ["drop_after_commit"] * 6
        with mock.patch.object(worker.jobs, "MAX_ATTEMPTS", 1):
            self.load()
        self.vendor.store.con.execute("DELETE FROM answers")
        self.load()
        self.assertEqual((self.ever_created(), len(self.vendor.store.rows("equipment"))), (6, 3))
        self.assertEqual(self.failing(), [])

    def test_a_worker_that_wakes_up_late_sends_nothing(self):
        t = self.d.target
        row = {"entity": "equipment", "key": "A", "file_id": 1, "row_no": 2, "data": {"description": "new"}}
        t.put_chunk(1, "equipment:2", 5, [row])
        sent = self.writes()
        with self.assertRaises(StaleWrite):
            t.put_chunk(1, "equipment:2", 4, [{**row, "data": {"description": "old"}}])
        t.remove_project(1, 9, ["equipment"])
        self.assertEqual(self.held(), {})
        sent = self.writes()
        for late in (lambda: t.put_chunk(1, "equipment:2", 8, [row]), lambda: t.tidy(1, 8, ["equipment"])):
            with self.assertRaises(StaleWrite):
                late()
        self.assertEqual((self.writes(), self.held()), (sent, {}))


class Reconciling(Http):
    def refuse(self, check, *differences):
        r = self.d.report("H")
        self.assertIn(check, [c["name"] for c in r["checks"] if not c["ok"]])
        self.assertEqual([(x["what"], x["id"], x["fields"]) for x in r["differences"]], list(differences))
        with self.assertRaises(Refused):
            self.d.sign_off(ANN, "H", r["digest"])

    def repair(self):
        self.d.start_load(BOT, "H", again=True)
        worker.work(self.d.folder)
        self.assertEqual(self.failing(), [])
        self.d.sign_off(ANN, "H", self.d.report("H")["digest"])

    def test_a_record_the_vendor_said_it_saved_but_did_not(self):
        self.ready(EQUIPMENT, ORDERS)
        self.vendor.next = ["silent_drop"]
        self.load()
        self.refuse("equipment: the new system holds exactly the loaded rows", ("missing", "A", []))
        self.repair()

    def test_a_value_the_vendor_changed_without_saying(self):
        self.ready(EQUIPMENT, ORDERS)
        self.vendor.next = ["silent_change"]
        self.load()
        self.refuse("equipment: stored values match the source", ("different", "A", ["description"]))
        self.repair()

    def test_a_record_lost_or_edited_after_sign_off(self):
        self.ready(EQUIPMENT, ORDERS)
        self.load()
        self.d.sign_off(ANN, "H", self.d.report("H")["digest"])
        self.vendor.store.change(self.held()["B"]["id"], purchase_cost="not a number")
        self.vendor.store.remove(self.held("work_orders")["W2"]["id"])
        self.assertIsNone(self.d.report("H")["signed_off"])
        self.refuse("work_orders: the new system holds exactly the loaded rows", ("different", "B", ["purchase_cost"]), ("missing", "W2", []))
        self.repair()

    def test_an_extra_copy_and_a_shared_id(self):
        self.ready(EQUIPMENT, ORDERS)
        self.load()
        a = self.held()["A"]
        self.vendor.store.add("equipment", "A", a["fields"], a["source"])
        self.refuse("equipment: the new system holds exactly the loaded rows", ("extra", "A", []))
        self.repair()
        self.vendor.store.add("equipment", "C", {})
        self.assertEqual(self.failing(), ["equipment: no ID is also used by a record this load didn't create"])

    def test_a_row_that_no_longer_adds_up(self):
        self.ready(EQUIPMENT, ORDERS)
        self.load()
        self.d.con.execute("DELETE FROM outcomes WHERE row_no=3")
        self.refuse("equipment: every source row is accounted for", ("extra", "B", []), ("extra", "W2", []))


class Preview(Http):
    def counts(self):
        r = self.d.preview("H")
        return [tuple(f[k] for k in ("create", "update", "remove", "unchanged", "held")) for f in r["files"]]

    def test_it_says_what_will_happen_and_writes_nothing(self):
        self.vendor.store.add("equipment", "C", {})
        self.ready(EQUIPMENT, [*ORDERS, ["W3", "Q", "2025-01-05", "", "Open"]])
        self.assertEqual(self.counts(), [(2, 0, 0, 0, 1), (2, 0, 0, 0, 1)])
        self.assertEqual([f["held_by_reason"] for f in self.d.preview("H")["files"]], [{"already_there": 1}, {"no_match": 1}])
        self.assertEqual((self.writes(), self.ever_created()), (0, 1))
        self.load()
        self.assertEqual(self.counts(), [(0, 0, 0, 2, 1), (0, 0, 0, 2, 1)])
        self.vendor.store.change(self.held()["A"]["id"], description="edited")
        self.vendor.store.remove(self.held("work_orders")["W2"]["id"])
        f = self.d.edit(BOT, "H", "work_orders", {**test_desk.WO_MAP, "status": None, "description": "Status"})
        self.d.approve(ANN, "H", "work_orders", f["digest"])
        sent = self.writes()
        self.assertEqual(self.counts(), [(0, 1, 0, 1, 1), (1, 1, 0, 0, 1)])
        self.assertEqual(self.d.preview("H")["files"][0]["examples"]["update"], [{"id": "A", "row": 2, "fields": ["description"]}])
        self.d.decide(ANN, "H", "work_orders", [4], None, "skip", "not ours")
        self.d.approve(ANN, "H", "equipment", self.d.edit(BOT, "H", "equipment", {**test_desk.EQ_MAP, "asset_tag": "Name", "description": "Tag"})["digest"])
        self.assertEqual(self.counts(), [(3, 0, 2, 0, 0), (0, 0, 1, 0, 2)])
        self.assertEqual(self.writes(), sent)

    def test_it_works_for_the_local_practice_system_too(self):
        with mock.patch.dict(os.environ, {"DESK_TARGET_URL": ""}):
            self.d = Desk(self.dir / "local")
            self.addCleanup(self.d.close)
            self.ready(EQUIPMENT)
            self.assertEqual(self.counts(), [(3, 0, 0, 0, 0)])
            self.assertEqual(self.stored(), {})
            self.load()
            self.assertEqual(self.counts(), [(0, 0, 0, 3, 0)])


class Undo(Http):
    def undo(self):
        self.d.undo_load(ANN, "H")
        worker.work(self.d.folder)

    def test_only_this_loads_records_are_removed(self):
        s = self.vendor.store
        others = [s.add("equipment", "A", {"n": 1}), s.add("equipment", "Z", {"n": 2}, "desk-someoneelse:1:1:2"), s.add("work_orders", "W9", {"asset_tag": "Z"})]
        self.ready(EQUIPMENT, ORDERS)
        self.load()
        self.assertGreater(len(s.rows("equipment")), 2)
        self.vendor.next = ["silent_drop", "drop_after_commit"]
        self.undo()
        self.assertEqual([r["id"] for e in ("equipment", "work_orders") for r in s.rows(e)], others)
        self.assertEqual([(r["version"], r["fields"]) for r in s.rows("equipment")], [(1, {"n": 1}), (1, {"n": 2})])
        self.assertIn("undid load", [r["action"] for r in self.d._all("SELECT action FROM log")])
        self.load()
        self.assertEqual(len(self.held("work_orders")), 2, "it can be loaded again: W2 and the vendor's own W9")

    def test_an_undo_that_is_blocked_says_so_and_can_be_finished(self):
        self.ready(EQUIPMENT)
        self.load()
        theirs = self.vendor.store.add("work_orders", "W9", {"asset_tag": "A"})
        self.undo()
        self.assertEqual(sorted(self.held()), ["A"])
        self.assertIn("can't be removed (in_use)", self.d._one("SELECT error FROM jobs WHERE state='failed'")["error"])
        self.vendor.store.remove(theirs)
        self.undo()  # the page's "Finish taking the records out"
        self.assertEqual(self.held(), {})
        self.assertFalse(self.d._one("SELECT 1 FROM jobs WHERE state!='done'"))


class Records(Http):
    def test_numbers_match_the_vendors_own_count_and_the_log_has_no_customer_values(self):
        self.vendor.max_cost = 60
        self.ready([["TAG-ZEBRA", "Quokka pump", "", "5", "Active"], ["TAG-HERON", "Quokka bed", "", "8675.25", "Active"]])
        self.vendor.next, self.vendor.next_read, self.vendor.retry_after = ["rate_limit", "error_after_commit"], ["drop_before_commit"], 3
        self.load()
        n, sent = self.d.run_numbers(self.d.project("H")), len(self.vendor.seen)
        self.assertEqual((n["requests"], n["retries"], n["rate_limit_waits"], n["rows"]), (sent, 3, 1, 2))
        self.assertGreaterEqual(n["rate_limit_seconds"], 3)
        self.assertGreater(n["rows_per_second"], 0)
        text = (self.d.folder / "requests.jsonl").read_text(encoding="utf-8")
        lines = [json.loads(x) for x in text.splitlines()]
        self.assertEqual(len(lines), sent)
        self.assertEqual([x["outcome"] for x in lines if x["call"] == "batch"], ["rate_limited", "server_error", "ok"])
        self.assertEqual({x["key"] for x in lines if x["call"] == "batch"}, {next(x["key"] for x in lines if x["key"])}, "a retry keeps its key")
        self.assertEqual((lines[-1]["created"], lines[-1]["rejected:over_limit"]), (1, 1))
        self.assertEqual({x["run"] for x in lines}, {n["run"]})
        for word in ("zebra", "heron", "quokka", "8675.25"):
            self.assertNotIn(word, text.lower())


class Settings(Http):
    def test_an_address_or_token_that_is_not_safe_is_refused(self):
        for url in ("http://vendor.example", "https://user:pw@vendor.example", "https://vendor.example?key=1", "ftp://x", "vendor.example"):
            with self.assertRaises(ValueError) as x:
                HttpTarget(self.dir, url, FAKE)
            self.assertNotIn("pw", str(x.exception).replace("password", ""))
        with self.assertRaises(ValueError) as x:
            HttpTarget(self.dir, "https://vendor.example", FAKE + "\nX-Other: 1")
        self.assertNotIn(FAKE, str(x.exception))
        self.assertFalse((self.dir / "http_target.db").exists())

    def test_a_folder_keeps_its_address(self):
        with mock.patch.dict(os.environ, {"DESK_TARGET_URL": ""}):
            d = Desk(self.d.folder)
            self.assertEqual(d.target.where, self.vendor.url)
            d.close()
        with mock.patch.dict(os.environ, {"DESK_TARGET_URL": "https://elsewhere.example"}), self.assertRaises(ValueError):
            Desk(self.d.folder)
        with mock.patch.dict(os.environ, {"DESK_TARGET_URL": ""}):
            self.d = Desk(self.dir / "local")
            self.addCleanup(self.d.close)
            self.assertIsInstance(self.d.target, Target)
            self.ready(EQUIPMENT)
            self.load()
        with self.assertRaises(ValueError):
            Desk(self.dir / "local")

    def test_no_token_stops_before_anything_is_sent(self):
        with mock.patch.dict(os.environ, {"DESK_TARGET_TOKEN": ""}):
            t = HttpTarget(self.d.folder, self.vendor.url)
            self.addCleanup(t.close)
            with self.assertRaises(Stopped):
                t.read(1, "equipment")
        self.assertEqual(self.vendor.seen, [])

    def test_the_trial_never_uses_a_real_system(self):
        seen = {}

        class Fake:
            link = server = None

            def __init__(self, folder, *_):
                d = Desk(folder)
                seen["target"] = type(d.target)
                d.close()
                self.server = mock.Mock()
                self.server.serve_forever.side_effect = KeyboardInterrupt

            def start_worker(self):
                pass
        with mock.patch("desk.web.App", Fake), redirect_stdout(StringIO()):
            cli.main(["try", "--no-browser"])
        self.assertIs(seen["target"], Target)


class Pages(Http):
    ask = test_desk.Web.ask

    def setUp(self):
        super().setUp()
        test_desk.Web.start(self)

    def wait(self):
        for _ in range(600):
            if not self.d._one("SELECT 1 FROM jobs WHERE state IN ('queued','running')"):
                return
            time.sleep(0.05)
        self.fail("the work never finished")

    def test_preview_load_repair_and_undo_by_hand(self):
        self.ready(EQUIPMENT, ORDERS)
        self.assertIn("/p/H/preview", self.ask("GET", "/p/H")[1])
        page = self.ask("GET", "/p/H/preview")[1]
        self.assertIn("<tr><td>Create<td>3", page)
        self.assertIn("Nothing was written", page)
        self.vendor.next = ["silent_change"]
        self.ask("POST", "/p/H/load", {})
        self.wait()
        page = self.ask("GET", "/p/H/report")[1]
        self.assertIn("Records that don’t match", page)
        self.assertIn("How the last load went", page)
        self.assertNotIn("Ready to go live", page)
        self.ask("POST", "/p/H/load", {"again": "yes"})
        self.wait()
        self.assertIn("Ready to go live", self.ask("GET", "/p/H/report")[1])
        self.ask("POST", "/p/H/report/undo", {"sure": "yes"})
        self.wait()
        self.assertEqual(self.held(), {})

    def test_an_expired_token_is_explained_and_not_shown(self):
        self.ready(EQUIPMENT, ORDERS)
        self.vendor.expired = True
        code, page, _ = self.ask("GET", "/p/H/preview")
        self.assertEqual(code, 503)
        self.assertIn("refused the token", page)
        with redirect_stdout(StringIO()):
            self.ask("POST", "/p/H/load", {})
            self.wait()
        page += self.ask("GET", "/p/H")[1]
        self.assertIn("A step failed", page)
        self.assertNotIn(FAKE, page)


if __name__ == "__main__":
    unittest.main()
