"""Sending to Atlas CMMS. Every test here runs against a stub (standin/atlas.py), not against the product."""
import http.client
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from io import BytesIO, StringIO
from pathlib import Path
from unittest import mock
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_desk  # noqa: E402
from test_desk import ANN, BOT  # noqa: E402

from desk import atlas, delivery, jobs, mapping, worker  # noqa: E402
from desk.__main__ import SAMPLE, main, prepare_trial  # noqa: E402
from desk.atlas import Atlas  # noqa: E402
from desk.core import Desk, Refused, packs  # noqa: E402
from desk.delivery import Delivery  # noqa: E402
from desk.target import Stopped, Unavailable  # noqa: E402
from desk.web import App  # noqa: E402
from evals import atlas_run  # noqa: E402
from standin.atlas import AtlasStub  # noqa: E402

FAKE = "-".join(["made", "up", "for", "tests"])
EQUIPMENT = [["A", "Pump & hose", "2020-01-02", "5", "Active"], ["B", "Bed", "", "", "Active"], ["C", "Fan", "", "70", "Active"]]
ORDERS = [["W1", "A", "2025-01-05", "2025-01-09", "Closed"], ["W2", "B", "2025-01-06", "", "Open"]]
FULL = {"equipment": (["Tag", "Name", "Site", "Installed", "Cost", "Status"], {"asset_tag": "Tag", "description": "Name", "site": "Site", "install_date": "Installed", "purchase_cost": "Cost", "status": "Status"}),
        "work_orders": (["WO", "Tag", "Problem", "Opened", "Closed", "Status", "Priority"], {"wo_number": "WO", "asset_tag": "Tag", "description": "Problem", "opened_at": "Opened", "completed_at": "Closed", "status": "Status", "priority": "Priority"})}


class WithStub(test_desk.Base):
    """Each test gets its own empty stub. Waits are recorded, not slept."""

    def setUp(self):
        self.stub, self.waits = AtlasStub(FAKE, hang=0.4), []
        threading.Thread(target=self.stub.server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(self.stub.server.server_close)
        self.addCleanup(self.stub.server.shutdown)
        for p in (mock.patch.dict(os.environ, {"DESK_ATLAS_URL": self.stub.url, "DESK_ATLAS_KEY": FAKE, "DESK_ATLAS_TIMEOUT": "20"}),
                  mock.patch.object(Atlas, "sleep", staticmethod(self.waits.append))):
            p.start()
            self.addCleanup(p.stop)
        super().setUp()

    def loaded(self, eq=EQUIPMENT, wo=ORDERS, name="H"):
        self.ready(eq, wo, name)
        self.load(name)
        self.assertTrue(self.d.report(name)["go"], [c for c in self.d.report(name)["checks"] if not c["ok"]])

    def full(self, eq, wo, name="H"):
        """Files with a site, a problem text and a priority as well."""
        self.d.create(BOT, name, as_of="2026-12-01")
        for entity, rows in (("equipment", eq), ("work_orders", wo)):
            header, picks = FULL[entity]
            self.d.add_file(BOT, name, entity, test_desk.write(self.dir / f"{name}-{entity}.csv", header, rows))
            self.d.approve(ANN, name, entity, self.d.edit(BOT, name, entity, picks)["digest"])
        self.load(name)
        self.assertTrue(self.d.report(name)["go"], [c for c in self.d.report(name)["checks"] if not c["ok"]])

    @property
    def a(self):
        return Delivery(self.d)

    def approve(self, name="H"):
        self.a.approve(ANN, name, self.a.latest(name)["digest"])

    def work(self):
        """Let a worker do what it can now, without waiting for jobs that have to wait."""
        n = 0
        while job := jobs.claim(self.d.con, "t"):
            n += 1
            try:
                self.d.run_job(job)
            except Stopped as x:
                jobs.stop(self.d.con, job, x)
            except Unavailable as x:
                jobs.fail(self.d.con, job, x, x.not_before)
        return n

    def send(self, name="H"):
        self.a.prepare(BOT, name)
        self.approve(name)
        self.work()
        return self.a.latest(name)

    def imports(self, kind=None):
        return [r for k, rows, _ in self.stub.seen for r in rows if kind in (None, k)]

    def later(self, seconds):
        """Move the clock forward for this app, and let a waiting job run."""
        then = time.time() + seconds
        p = mock.patch.object(time, "time", lambda: then)
        p.start()
        self.addCleanup(p.stop)

    def titles(self):
        return sorted(r["title"] for r in self.stub.all("work-orders"))


class Format(test_desk.Base):
    """What a clean record turns into."""

    def rows(self, eq, wo=(), pack="facility"):
        blank = {e: dict.fromkeys(packs()[pack]["entities"][e]["fields"]) for e in packs()[pack]["entities"]}
        one = {"facility": ("equipment", "work_orders"), "fleet": ("vehicles", "repair_orders")}[pack]
        keys = [packs()[pack]["entities"][e]["key"] for e in one]
        stored = {e: [{"key": r[k], "row_no": n, "data": {**blank[e], **r}} for n, r in enumerate(rows, 2)] for e, k, rows in zip(one, keys, (eq, wo), strict=True)}
        return atlas.build(packs()[pack], stored, {e: f"{e}.csv" for e in one})

    def test_facts_without_a_field_are_kept_as_text_and_never_sent_as_a_wrong_date(self):
        rows, left = self.rows([{"asset_tag": "000041", "description": "Pump", "install_date": "2019-03-18", "purchase_cost": "2850.00", "status": "retired"}],
                               [{"wo_number": "W1", "asset_tag": "000041", "description": "Leak", "priority": "emergency", "status": "completed", "opened_at": "2026-01-14", "completed_at": "2026-01-16", "labor_hours": "1.5"}])
        self.assertEqual(left, [])
        self.assertEqual(rows["assets"][0]["body"], {"name": "Pump (000041)", "barCode": "000041", "acquisitionCost": 2850.0, "status": "Down", "archived": "Yes",
                                                     "additionalInfos": "Status in the old system: retired\nInstalled: 2019-03-18\nSource: equipment.csv, row 2"})
        self.assertEqual(rows["work-orders"][0]["body"], {"title": "W1: Leak", "assetName": "Pump (000041)", "priority": "High", "status": "Complete", "archived": "No",
                                                          "description": "Priority in the old system: emergency\nOpened: 2026-01-14\nCompleted: 2026-01-16\nLabor hours: 1.5\nSource: work_orders.csv, row 2"})

    def test_text_that_atlas_would_change_is_left_out_with_everything_that_points_to_it(self):
        rows, left = self.rows([{"asset_tag": "A", "description": "Valve <b>old</b>"}, {"asset_tag": "B", "description": "x" * 300}, {"asset_tag": "C", "description": "Flow <5 psi & rising"}],
                               [{"wo_number": "W1", "asset_tag": "A"}, {"wo_number": "W2", "asset_tag": "C"}])
        self.assertEqual([(x["kind"], x["id"]) for x in left], [("assets", "A"), ("assets", "B"), ("work-orders", "W1")])
        self.assertIn("web code", left[0]["why"])
        self.assertIn("longer than the 255", left[1]["why"])
        self.assertEqual([r["id"] for r in rows["assets"] + rows["work-orders"]], ["C", "W2"])
        self.assertEqual(rows["work-orders"][0]["body"]["assetName"], "Flow &lt;5 psi &amp; rising (C)", "a link has to be spelled the way Atlas stores the name")

    def test_every_word_a_pack_allows_has_a_word_in_atlas(self):
        for name, pack in packs().items():
            for kind, spec in pack["atlas"].items():
                fields = pack["entities"][spec["entity"]]["fields"]
                for field, w in spec["words"].items():
                    known = {"status": atlas.WORDS[kind], "priority": atlas.PRIORITIES, "archived": {"Yes": 1, "No": 0}}.get(field)
                    self.assertEqual(set(w["to"]), set(fields[w["from"]]["values"]), (name, kind, field))
                    self.assertTrue(known is None or {*w["to"].values(), w["blank"]} <= set(known), (name, kind, field))
                    self.assertTrue(set(w.get("note", [])) <= {*w["to"], ""}, (name, kind, field))
                for src in [*spec["fields"].values(), *(f for _, f in spec["notes"]), spec["text"], *([spec["asset"]] if "asset" in spec else [])]:
                    self.assertIn(src, fields, (name, kind))
                said = {*spec["fields"].values(), *(f for _, f in spec["notes"]), *(w["from"] for w in spec["words"].values()), spec["text"], spec.get("asset"), pack["entities"][spec["entity"]]["key"]}
                self.assertEqual(set(fields) - said, set(), f"{name} {kind}: facts that would be lost without a word")

    def test_a_file_keeps_zeros_and_things_that_look_like_dates(self):
        from openpyxl import load_workbook
        rows, _ = self.rows([{"asset_tag": "000041", "description": 'Pipe 5" & hose', "serial_number": "3-4", "purchase_cost": "2850.10"}])
        file = atlas.workbook("assets", rows["assets"])
        head, line = ([c.value for c in r] for r in load_workbook(BytesIO(file)).active.iter_rows())
        got = dict(zip(head, line, strict=True))
        self.assertEqual((got["Barcode"], got["Serial Number"], got["Acquisition cost"], got["Name"]), ("000041", "3-4", 2850.1, 'Pipe 5" & hose (000041)'))
        self.assertEqual(got["Additional Information"], "Status in the old system: not given\nSource: equipment.csv, row 2")
        self.assertEqual(atlas.workbook("assets", rows["assets"]), file, "the same rows always give the same file")


class Gate(WithStub):
    """Only a person can approve, and only what they were looking at."""

    def test_nothing_is_written_before_a_person_approves(self):
        self.loaded()
        plan = self.a.prepare(BOT, "H")
        self.assertEqual(plan["state"], "waiting for approval")
        self.assertEqual(self.work(), 0)
        with self.assertRaises(Refused):
            self.a.approve(BOT, "H", plan["digest"])
        self.assertEqual((self.stub.seen, self.work()), ([], 0))
        self.a.approve(ANN, "H", plan["digest"])
        self.work()
        self.assertEqual(self.a.latest("H")["state"], "sent")
        self.assertEqual([len(self.stub.all(k)) for k in atlas.KINDS], [0, 3, 2])

    def test_what_is_sent_is_the_approved_text_letter_for_letter(self):
        self.loaded()
        got = self.send()
        self.assertEqual([json.loads(r["text"]) for r in got["plan"]["requests"]], [rows for _, rows, _ in self.stub.seen])
        self.assertTrue(all(r["text"].isascii() for r in got["plan"]["requests"]))
        self.assertEqual(got["result"]["matched"], 5)
        self.assertEqual(got["result"]["differences"], [])

    def test_an_approval_for_older_content_is_refused(self):
        self.loaded()
        seen = self.a.prepare(BOT, "H")["digest"]
        self.stub.save("assets", [{"name": "Pump & hose (A)", "barCode": "A"}])  # somebody adds the same one in Atlas
        self.a.prepare(BOT, "H")
        with self.assertRaisesRegex(Refused, "changed since you opened it"):
            self.a.approve(ANN, "H", seen)
        self.assertEqual(self.stub.seen, [])

    def test_a_slow_preparation_does_not_undo_what_was_approved_meanwhile(self):
        self.loaded()
        real, later = self.d._tx, []

        def approve_first(commit):
            with closing(Desk(self.d.folder)) as desk:
                other = Delivery(desk)
                self.stub.save("work-orders", [{"title": "W1", "status": "Open"}])
                later.append(other.prepare(BOT, "H")["digest"])
                other.approve(ANN, "H", later[0])
            return real(commit)
        with mock.patch.object(self.d, "_tx", approve_first), self.assertRaisesRegex(Refused, "while this was being worked out"):
            self.a.prepare(BOT, "H")
        self.assertEqual((self.a.latest("H")["digest"], self.a.latest("H")["state"]), (later[0], "being sent"))
        self.work()
        self.assertEqual((self.a.latest("H")["state"], self.titles()), ("sent", ["W1", "W2"]))

    def test_changed_after_approval_needs_a_new_approval(self):
        self.loaded()
        self.a.prepare(BOT, "H")
        self.approve()
        self.d.edit(BOT, "H", "equipment", {**test_desk.EQ_MAP, "purchase_cost": None})  # a new choice of columns
        self.d.approve(ANN, "H", "equipment", self.d.latest(self.d.file(self.d.project("H"), "equipment")["id"])["digest"])
        self.work()
        now = self.a.latest("H")
        self.assertEqual((now["state"], now["current"], self.stub.seen), ("stopped", False, []))
        self.assertIn("data changed", now["error"])
        with self.assertRaisesRegex(Refused, "data changed"):
            self.approve()
        self.load()
        self.assertEqual(self.a.prepare(BOT, "H")["state"], "waiting for approval")
        self.assertEqual((self.work(), self.stub.seen), (0, []))
        self.approve()
        self.work()
        self.assertEqual([r.get("acquisitionCost") for r in self.imports("assets")], [None] * 3)

    def test_changed_between_two_requests_stops_the_rest(self):
        self.loaded()
        self.a.prepare(BOT, "H")
        self.approve()
        real = Atlas.send

        def meddle(client, *request):
            out = real(client, *request)
            self.d.edit(BOT, "H", "work_orders", {**test_desk.WO_MAP, "completed_at": None})
            self.d.approve(ANN, "H", "work_orders", self.d.latest(self.d.file(self.d.project("H"), "work_orders")["id"])["digest"])
            return out
        with mock.patch.object(Atlas, "send", meddle):
            self.work()
        self.assertEqual([k for k, _, _ in self.stub.seen], ["assets"])
        self.assertIn("data changed", self.a.latest("H")["error"])

    def test_text_changed_in_the_database_is_not_sent(self):
        self.loaded()
        self.a.prepare(BOT, "H")
        self.approve()
        con = sqlite3.connect(self.d.folder / "desk.db")
        con.execute("UPDATE deliveries SET body=REPLACE(body,'Pump','Bomb')")
        con.commit()
        con.close()
        self.work()
        self.assertEqual((self.a.latest("H")["state"], self.stub.seen), ("stopped", []))
        self.assertIn("isn't what a person approved", self.a.latest("H")["error"])

    def test_an_approval_runs_out_and_covers_one_address_and_one_account(self):
        self.loaded()
        self.a.prepare(BOT, "H")
        self.approve()
        self.stub.who["companyId"] = 2
        self.work()
        self.assertIn("another account", self.a.latest("H")["error"])
        self.stub.who["companyId"] = 1
        self.approve()
        with mock.patch.dict(os.environ, {"DESK_ATLAS_URL": self.stub.url.replace("127.0.0.1", "localhost")}):
            self.work()
        self.assertIn("another address", self.a.latest("H")["error"])
        self.approve()
        self.later(25 * 3600)
        self.work()
        self.assertIn("more than a day old", self.a.latest("H")["error"])
        self.assertEqual(self.stub.seen, [])

    def test_unanswered_rows_block_a_delivery(self):
        self.ready([["A", "Pump", "2020-01-02", "$5k", "Active"]], ORDERS[:1])
        self.load()
        with self.assertRaisesRegex(Refused, "go-live report"):
            self.a.prepare(BOT, "H")

    def test_the_command_line_can_prepare_and_check_but_not_approve(self):
        self.loaded()
        data, out = str(self.d.folder), {}
        for what in ("files", "prepare", "check"):
            text = StringIO()
            with redirect_stdout(text):
                code = main(["--data", data, "atlas", what, "H", "--out", str(self.dir / "files")])
            out[what] = (code, json.loads(text.getvalue()))
        self.assertEqual([c for c, _ in out.values()], [0, 0, 1])
        self.assertEqual(out["check"][1]["differences"][0]["what"], "missing")
        self.assertEqual(sorted(p.name for p in (self.dir / "files").iterdir()), ["2-assets.xlsx", "3-work-orders.xlsx"])
        for what in ("approve", "send"):
            with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                main(["--data", data, "atlas", what, "H"])
        self.assertEqual((worker.work(self.d.folder), self.stub.seen), (0, []))


class Sending(WithStub):
    def test_a_second_run_sends_nothing(self):
        self.loaded()
        done = self.send()
        with self.assertRaisesRegex(Refused, "already been sent"):
            self.a.approve(ANN, "H", done["digest"])
        n = len(self.stub.seen)
        again = self.a.prepare(BOT, "H")
        self.assertEqual((again["state"], again["plan"]["already_right"]), ("nothing to send", {"locations": 0, "assets": 3, "work-orders": 2}))
        with self.assertRaisesRegex(Refused, "nothing to send"):
            self.approve()
        self.assertEqual((self.work(), len(self.stub.seen)), (0, n))
        self.assertTrue(self.a.check("H")["ok"])

    def test_a_lost_answer_never_makes_a_record_twice(self):
        for fault in ("error_after_save", "drop_after_save", "timeout_after_save"):
            with self.subTest(fault), mock.patch.dict(os.environ, {"DESK_ATLAS_TIMEOUT": "0.2" if "timeout" in fault else "20"}):
                name = f"H{fault}"
                self.loaded([[f"{fault}{t}", *r] for t, *r in EQUIPMENT], [[f"{fault}{w}", f"{fault}{t}", *r] for w, t, *r in ORDERS], name)
                self.stub.next = [None, fault]
                before = len(self.stub.all("work-orders"))
                got = self.send(name)
                self.assertEqual((got["state"], got["result"]["differences"], self.stub.next), ("sent", [], []))
                self.assertEqual(len(self.stub.all("work-orders")) - before, 2)

    def test_an_interrupted_run_carries_on_without_repeating(self):
        """The worker dies right after a request went out. The next one finds the records and sends only what is left."""
        self.loaded()
        self.a.prepare(BOT, "H")
        self.approve()
        real = Atlas.send

        def die(client, *request):
            real(client, *request)
            raise KeyboardInterrupt
        job = jobs.claim(self.d.con, "first", lease=-1)
        with mock.patch.object(Atlas, "send", die), self.assertRaises(KeyboardInterrupt):
            self.d.run_job(job)
        self.assertEqual([k for k, _, _ in self.stub.seen], ["assets"])
        self.work()
        got = self.a.latest("H")
        self.assertEqual(([k for k, _, _ in self.stub.seen], got["state"], got["result"]["matched"]), (["assets", "work-orders"], "sent", 5))

    def test_a_worker_that_wakes_up_after_another_took_over_sends_nothing(self):
        """The computer sleeps right before a request goes out. By the time it wakes, somebody else has finished the job."""
        self.loaded()
        self.a.prepare(BOT, "H")
        self.approve()
        real, asleep = Atlas.send, []

        def sleep_first(client, path, *rest):
            if "work-orders" in path and not asleep:
                asleep.append(path)
                self.later(delivery.LATE + 60)
                with closing(Desk(self.d.folder)) as other:
                    other.run_job(jobs.claim(other.con, "second"))
            return real(client, path, *rest)
        with mock.patch.object(Atlas, "send", sleep_first), self.assertRaises(jobs.LostLease):
            self.d.run_job(jobs.claim(self.d.con, "first", lease=3))
        self.assertEqual((self.titles(), self.a.latest("H")["result"]["matched"]), (["W1", "W2"], 5))
        self.assertTrue(self.a.check("H")["ok"])

    def test_no_connection_means_nothing_was_sent_so_there_is_no_hour_to_wait(self):
        self.loaded()
        real = Atlas.send

        def no_line(client, *request):
            with mock.patch("http.client.HTTPConnection.connect", side_effect=ConnectionRefusedError):
                return real(client, *request)
        with mock.patch.object(Atlas, "send", no_line):
            got = self.send()
        self.assertEqual((got["state"], self.stub.seen), ("being sent", []))
        self.assertIn("nothing was sent", got["error"])
        self.later(120)
        self.work()
        self.assertEqual((self.a.latest("H")["state"], self.titles()), ("sent", ["W1", "W2"]))

    def test_a_request_that_never_arrived_waits_an_hour_and_is_sent_again_once(self):
        self.loaded()
        self.stub.next = [None, "drop_before_save"]
        got = self.send()
        self.assertEqual(got["state"], "being sent")
        self.assertIn("could still arrive", got["error"])
        self.assertEqual((self.work(), self.titles()), (0, []))
        with self.assertRaisesRegex(Refused, "still being sent"):
            self.a.prepare(BOT, "H")
        self.later(delivery.LATE + 60)
        self.work()
        self.assertEqual((self.a.latest("H")["state"], self.titles()), ("sent", ["W1", "W2"]))

    def test_a_request_that_arrives_late_is_found_and_not_sent_again(self):
        self.loaded()
        self.stub.next = [None, "late_save"]
        with mock.patch.dict(os.environ, {"DESK_ATLAS_TIMEOUT": "0.1"}):
            self.assertEqual(self.send()["state"], "being sent")
        for _ in range(200):
            if self.titles():
                break
            threading.Event().wait(0.02)
        self.later(delivery.LATE + 60)
        self.work()
        self.assertEqual((self.a.latest("H")["state"], self.titles()), ("sent", ["W1", "W2"]))

    def test_accepted_but_not_saved_is_not_called_done(self):
        self.loaded()
        self.stub.next = ["accepted_not_saved"]
        got = self.send()
        self.assertEqual(got["state"], "stopped")
        self.assertIn("accepted the assets but they aren't there", got["error"])
        self.assertIn(got["plan"]["requests"][0]["path"].split("=")[1], got["error"])
        with self.assertRaisesRegex(Refused, "could still arrive"):
            self.a.prepare(BOT, "H")
        self.approve()  # too early, so it waits for the rest of the hour
        self.work()
        self.assertEqual((self.a.latest("H")["state"], len(self.stub.seen)), ("being sent", 1))
        self.later(delivery.LATE + 60)
        self.work()
        self.assertEqual((self.a.latest("H")["state"], len(self.stub.all("assets"))), ("sent", 3))

    def test_a_save_that_shows_up_later_is_waited_for(self):
        self.loaded()
        self.stub.next = ["saved_later"]
        with mock.patch.object(Atlas, "sleep", staticmethod(lambda s: threading.Event().wait(0.05))):
            self.assertEqual(self.send()["state"], "sent")
        self.assertEqual(len(self.stub.all("assets")), 3)

    def test_a_refusal_stops_at_once_and_only_the_rest_is_tried_again(self):
        self.loaded()
        self.stub.next = [None, "refused"]
        got = self.send()
        self.assertEqual((got["state"], got["requests_done"]), ("stopped", 1))
        self.assertIn("Access Denied", got["error"])
        self.approve()
        self.work()
        self.assertEqual((self.a.latest("H")["state"], [k for k, _, _ in self.stub.seen]), ("sent", ["assets", "work-orders", "work-orders"]))
        self.assertEqual((len(self.stub.all("assets")), self.titles()), (3, ["W1", "W2"]))

    def test_too_many_requests_waits_and_carries_on(self):
        self.loaded()
        self.stub.next = ["rate_limit"]
        self.assertEqual(self.send()["state"], "being sent")
        self.later(70)
        self.work()
        self.assertEqual(self.a.latest("H")["state"], "sent")

    def test_a_record_that_reads_back_differently_is_named(self):
        for fault, field in (("changes_text", "description"), ("changes_cost", "acquisitionCost")):
            with self.subTest(fault):
                name = f"H{fault}"
                self.loaded([[f"{fault}{t}", *r] for t, *r in EQUIPMENT], [[f"{fault}{w}", f"{fault}{t}", *r] for w, t, *r in ORDERS], name)
                self.stub.next = [None, fault] if field == "description" else [fault]
                got = self.send(name)
                self.assertEqual([(x["what"], x["fields"]) for x in got["result"]["differences"]], [("different", [field])])
                self.assertEqual(got["result"]["matched"], 4)
                self.assertFalse(self.a.check(name)["ok"])

    def test_missing_doubled_and_wrongly_linked_records_are_named(self):
        self.loaded()
        self.send()
        orders, assets = self.stub.rows["work-orders"], self.stub.rows["assets"]
        first, second = sorted(orders)
        wrong = next(a for a in assets.values() if a["barCode"] == "C")
        orders[second]["asset"] = {"id": wrong["id"], "name": orders[second]["asset"]["name"]}  # the right name on another asset
        orders[99] = {**orders[first], "id": 99}
        del assets[next(i for i, a in assets.items() if a["barCode"] == "B")]
        got = self.a.check("H")
        self.assertEqual([(x["id"], x["what"], x["fields"]) for x in got["differences"]], [("B", "missing", []), ("W1", "twice", []), ("W2", "different", ["assetName"])])

    def test_a_link_with_an_and_sign_reaches_the_right_records(self):
        self.full([["A", "Pump & hose", "Main & Oak", "", "", "Active"]], [["W1", "A", "Leak", "2025-01-05", "", "Open", "High"]])
        got = self.send()
        self.assertIn(atlas.LINKED, got["plan"]["notes"])
        self.assertEqual((got["state"], got["result"]["differences"], got["result"]["with_web_codes"]), ("sent", [], 2))
        self.assertEqual(self.stub.all("work-orders")[0]["asset"]["id"], self.stub.all("assets")[0]["id"])
        self.assertEqual(self.stub.all("assets")[0]["location"]["name"], "Main &amp; Oak")

    def test_records_from_someone_else_are_left_alone(self):
        self.loaded()
        self.stub.save("assets", [{"name": "Their pump", "barCode": "A"}])
        plan = self.a.prepare(BOT, "H")["plan"]
        self.assertEqual([(x["kind"], x["id"]) for x in plan["left_out"]], [("assets", "A"), ("work-orders", "W1")])
        self.approve()
        self.work()
        self.assertEqual(next(a["name"] for a in self.stub.all("assets") if a["barCode"] == "A"), "Their pump")
        self.assertEqual(self.titles(), ["W2"])

    def test_a_record_added_in_atlas_after_the_approval_stops_the_delivery(self):
        self.loaded()
        self.a.prepare(BOT, "H")
        self.approve()
        self.stub.save("assets", [{"name": "Their fan", "barCode": "C"}])
        self.work()
        self.assertEqual((self.a.latest("H")["state"], self.stub.seen), ("stopped", []))
        self.assertIn("Atlas changed after this was prepared (C)", self.a.latest("H")["error"])

    def test_an_existing_location_is_used_and_two_with_one_name_are_refused(self):
        self.full([["A", "Pump", "Main", "", "", "Active"], ["B", "Fan", "MAIN", "", "", "Active"], ["C", "Bed", "Annex", "", "", "Active"]], [["W1", "A", "Leak", "2025-01-05", "", "Open", ""]])
        self.stub.save("locations", [{"name": "main"}])
        plan = self.a.prepare(BOT, "H")["plan"]
        self.assertEqual((plan["location_ids"], [json.loads(r["text"]) for r in plan["requests"] if r["kind"] == "locations"]), ({"Main": 1}, [[{"name": "Annex"}]]))
        self.approve()
        self.work()
        self.assertEqual(self.a.latest("H")["result"]["differences"], [])
        self.assertEqual([r["name"] for r in self.stub.all("locations")], ["main", "Annex"])
        self.stub.save("locations", [{"name": "Main"}])
        with self.assertRaisesRegex(Refused, "2 locations called Main"):
            self.a.prepare(BOT, "H")

    def test_a_location_that_became_another_one_after_the_approval_stops_the_delivery(self):
        self.stub.save("locations", [{"name": "Other Site"}, {"name": "North Yard"}])
        other, approved = self.stub.all("locations")
        self.full([["A", "Pump", "North Yard", "", "", "Active"]], [["W1", "A", "Leak", "2025-01-05", "", "Open", ""]])
        self.assertEqual(self.a.prepare(BOT, "H")["plan"]["location_ids"], {"North Yard": approved["id"]})
        self.approve()
        for names in (["North Yard", "North Yard"], ["North Yard", "Old Yard"], ["Other Site", "Old Yard"]):  # a second one, another one, none
            with self.subTest(names):
                self.stub.save("locations", [{"id": r["id"], "name": n} for r, n in zip((other, approved), names, strict=True)])
                self.work()
                self.assertEqual((self.a.latest("H")["state"], self.stub.seen), ("stopped", []))
                self.assertIn("North Yard", self.a.latest("H")["error"])
                self.approve()
        self.stub.save("locations", [{"id": other["id"], "name": "Other Site"}, {"id": approved["id"], "name": "North Yard"}])
        self.work()
        self.assertEqual(self.a.latest("H")["result"]["differences"], [])

    def test_a_record_at_another_location_with_the_right_name_is_named(self):
        self.stub.save("locations", [{"name": "Other Site"}, {"name": "North Yard"}])
        other, _ = self.stub.all("locations")
        self.full([["A", "Pump", "North Yard", "", "", "Active"]], [["W1", "A", "Leak", "2025-01-05", "", "Open", ""]])
        self.a.prepare(BOT, "H")
        self.approve()
        real = Atlas.send

        def rename_at_the_last_moment(client, path, *rest):
            self.stub.save("locations", [{"id": other["id"], "name": "North Yard"}])
            return real(client, path, *rest)
        with mock.patch.object(Atlas, "send", rename_at_the_last_moment):
            self.work()
        self.assertEqual([(x["id"], x["what"], x["fields"]) for x in self.a.latest("H")["result"]["differences"]], [("North Yard", "twice", []), ("A", "different", ["locationName"])])
        self.assertEqual([(x["id"], x["what"]) for x in self.a.check("H")["differences"]], [("North Yard", "twice"), ("A", "different")])

    def test_a_correction_replaces_the_same_records_after_a_new_approval(self):
        self.loaded()
        self.send()
        ids = {a["barCode"]: a["id"] for a in self.stub.all("assets")}
        self.d.edit(BOT, "H", "equipment", {**test_desk.EQ_MAP, "purchase_cost": None})
        self.d.approve(ANN, "H", "equipment", self.d.latest(self.d.file(self.d.project("H"), "equipment")["id"])["digest"])
        self.load()
        plan = self.a.prepare(BOT, "H")["plan"]
        self.assertEqual([i["id"] for r in plan["requests"] for i in r["items"]], ["A", "C"])
        self.assertEqual([i["was"]["acquisitionCost"] for r in plan["requests"] for i in r["items"]], [5.0, 70.0])
        self.assertIn(atlas.UPDATES, plan["notes"])
        self.approve()
        self.work()
        got = self.a.latest("H")
        self.assertEqual((got["state"], got["result"]["differences"]), ("sent", []))
        self.assertEqual({a["barCode"]: a["id"] for a in self.stub.all("assets")}, ids)

    def choose(self, entity, **picks):
        """A person changes which columns are used, and loads again."""
        self.d.approve(ANN, "H", entity, self.d.edit(BOT, "H", entity, {**FULL[entity][1], **picks})["digest"])
        self.load()

    def sent(self, got):
        return [(r["kind"], [i["id"] for i in r["items"]]) for r in got["plan"]["requests"]]

    def test_a_new_name_for_an_asset_doesnt_disturb_its_work_orders(self):
        self.full([["A", "Pump", "", "", "", "Active"], ["B", "", "", "", "", "Active"]], [["W1", "A", "Leak", "2025-01-05", "", "Open", "High"], ["W2", "B", "Noise", "2025-01-06", "", "Open", ""]])
        self.assertEqual(self.send()["result"]["differences"], [])
        self.choose("equipment", description=None)
        self.assertEqual(self.sent(self.a.prepare(BOT, "H")), [("assets", ["A"])], "the work order shows the new name by itself")
        self.choose("work_orders", priority=None)
        got = self.send()
        self.assertEqual(self.sent(got), [("assets", ["A"]), ("work-orders", ["W1"])])
        self.assertEqual((got["state"], got["error"], got["result"]["differences"]), ("sent", None, []))
        self.assertEqual([(o["priority"], o["asset"]["name"]) for o in self.stub.all("work-orders")], [("NONE", "A"), ("NONE", "B")])

    def test_a_work_order_moved_to_another_asset_is_sent_again(self):
        self.ready([["A", "Pump", "", "", "Active"], ["B", "Fan", "", "", "Active"]], [["W1", "AA", "2025-01-05", "", "Open"], ["W2", "B", "2025-01-06", "", "Open"]])
        self.load()
        self.d.decide(ANN, "H", "work_orders", [2], "asset_tag", "set", "a slip of the pen", "A")
        self.load()
        self.assertEqual([o["asset"]["name"] for o in self.send() and self.stub.all("work-orders")], ["Pump (A)", "Fan (B)"])
        self.d.take_back(ANN, "H", self.d.decisions("H")[0]["id"])
        self.load()
        self.d.decide(ANN, "H", "work_orders", [2], "asset_tag", "set", "the customer looked again", "B")
        self.load()
        got = self.send()
        self.assertEqual((self.sent(got), got["result"]["differences"]), ([("work-orders", ["W1"])], []))
        self.assertEqual([o["asset"]["name"] for o in self.stub.all("work-orders")], ["Fan (B)", "Fan (B)"])

    def test_an_asset_with_a_name_that_is_taken_is_left_out(self):
        """A work order finds its asset by name, so with two of them it could end up on somebody else's."""
        self.loaded()
        self.stub.save("assets", [{"name": "Pump & hose (A)", "barCode": "9"}])
        plan = self.a.prepare(BOT, "H")["plan"]
        self.assertEqual([(x["kind"], x["id"]) for x in plan["left_out"]], [("assets", "A"), ("work-orders", "W1")])

    def test_somebody_working_on_a_record_that_would_be_replaced_stops_it(self):
        self.loaded()
        self.send()
        self.d.edit(BOT, "H", "equipment", {**test_desk.EQ_MAP, "purchase_cost": None})
        self.d.approve(ANN, "H", "equipment", self.d.latest(self.d.file(self.d.project("H"), "equipment")["id"])["digest"])
        self.load()
        self.a.prepare(BOT, "H")
        self.approve()
        asset = next(a for a in self.stub.rows["assets"].values() if a["barCode"] == "A")
        asset.update(teams=["Night shift"], updatedAt="2026-12-01T00:00:00Z")
        n = len(self.stub.seen)
        self.work()
        self.assertEqual((self.a.latest("H")["state"], len(self.stub.seen)), ("stopped", n))
        self.assertIn("Atlas changed", self.a.latest("H")["error"])

    def test_many_records_go_in_requests_of_a_hundred(self):
        self.loaded([[f"T{i:03}", "x", "", "9", "Active"] for i in range(230)], [[f"W{i:03}", f"T{i:03}", "2025-01-05", "", "Open"] for i in range(230)])
        got = self.send()
        self.assertEqual([len(rows) for _, rows, _ in self.stub.seen], [100, 100, 30] * 2)
        self.assertEqual((got["result"]["records"], got["result"]["differences"]), (460, []))

    # ---- what a second review found ------------------------------------------------
    def approved(self):
        plan = self.a.prepare(BOT, "H")["plan"]
        self.approve()
        return plan

    def correct_orders(self):
        """The customer's data changes, so the work orders have to be corrected."""
        self.d.edit(BOT, "H", "work_orders", {**test_desk.WO_MAP, "completed_at": None})
        self.d.approve(ANN, "H", "work_orders", self.d.latest(self.d.file(self.d.project("H"), "work_orders")["id"])["digest"])
        self.load()

    def asleep_for_an_hour(self, where):
        """Run the delivery with a worker that stops right before the work orders leave, while another one finishes the job."""
        slept, real = [], getattr(*where)

        def sleep_first(*args, **kw):
            if not slept and any("/import/work-orders" in str(x) for x in args):
                slept.append(1)
                self.later(delivery.LATE + 61)
                with closing(Desk(self.d.folder)) as other:
                    other.run_job(jobs.claim(other.con, "second"))
                self.assertEqual(self.titles(), ["W1", "W2"])
            return real(*args, **kw)
        with mock.patch.object(*where, sleep_first), self.assertRaises(jobs.LostLease):
            self.d.run_job(jobs.claim(self.d.con, "first", lease=3))

    def test_a_worker_that_sleeps_after_its_last_check_still_sends_nothing(self):
        self.loaded()
        self.approved()
        real = Atlas.send

        def sleep_after(client, path, text, ready):
            def then():
                until = ready()
                if "work-orders" in path:
                    self.later(120)
                return until
            return real(client, path, text, then)
        with mock.patch.object(Atlas, "send", sleep_after):
            self.work()
        self.assertEqual((len(self.stub.all("assets")), self.titles(), self.a.latest("H")["state"]), (3, [], "being sent"))
        self.assertIn("nothing was sent", self.a.latest("H")["error"])
        self.later(400)
        self.work()
        self.assertEqual((self.titles(), self.a.latest("H")["state"]), (["W1", "W2"], "sent"))

    def test_records_sent_twice_after_all_are_not_reported_as_right(self):
        """Nothing can stop a computer that sleeps between the last look at the clock and the request. Then the report has to say so."""
        self.loaded()
        self.approved()
        self.asleep_for_an_hour((http.client.HTTPConnection, "request"))
        self.assertEqual(self.titles(), ["W1", "W1", "W2", "W2"])
        now = self.a.latest("H")
        self.assertEqual((now["state"], [(x["kind"], x["name"]) for x in now["sent_late"]]), ("check again", [("work-orders", "W1"), ("work-orders", "W2")]))
        self.assertEqual([(x["id"], x["what"]) for x in self.a.check("H")["differences"]], [("W1", "twice"), ("W2", "twice")])
        self.assertEqual(self.a.latest("H")["state"], "check again", "it stays until the extra ones are gone")
        for i in sorted(self.stub.rows["work-orders"])[2:]:
            del self.stub.rows["work-orders"][i]
        self.assertTrue(self.a.check("H")["ok"])
        self.assertEqual((self.a.latest("H")["state"], self.a.latest("H")["sent_late"]), ("sent", []))

    def test_records_somebody_else_made_meanwhile_are_not_taken_for_ours(self):
        self.loaded()
        plan = self.approved()
        self.stub.next = [None, "drop_before_save"]
        self.work()
        self.stub.save("work-orders", json.loads(plan["requests"][1]["text"]))  # a colleague types in the same ones
        theirs = [r["id"] for r in self.stub.all("work-orders")]
        self.later(delivery.LATE + 62)
        self.work()
        now = self.a.latest("H")
        self.assertEqual((now["state"], self.a._mine(self.d.project("H"), self.a.client.account(), "work-orders")), ("stopped", {}))
        self.assertIn("Atlas changed after this was prepared (W1, W2)", now["error"])
        self.correct_orders()
        before = self.stub.all("work-orders")
        plan = self.a.prepare(BOT, "H")["plan"]
        self.assertEqual(([x["id"] for x in plan["left_out"]], plan["requests"]), (["W1", "W2"], []))
        self.assertEqual((self.stub.all("work-orders"), [r["id"] for r in before]), (before, theirs))

    def test_ours_are_found_next_to_somebody_elses_with_the_same_title(self):
        self.loaded()
        plan = self.approved()
        self.stub.next = [None, "drop_after_save"]
        real = Atlas.send

        def colleague_first(client, path, *rest):
            if "work-orders" in path:
                self.stub.save("work-orders", json.loads(plan["requests"][1]["text"]))
            return real(client, path, *rest)
        with mock.patch.object(Atlas, "send", colleague_first):
            self.work()
        ours = {r["id"] for r in self.stub.all("work-orders") if r["createdBy"] == self.stub.who["id"]}
        self.assertEqual(set(self.a._mine(self.d.project("H"), self.a.client.account(), "work-orders").values()), ours)
        self.assertEqual([x["what"] for x in self.a.latest("H")["result"]["differences"]], ["twice", "twice"])

    def swap_after(self, kind, change):
        """Let a colleague change something in Atlas right after this kind was imported."""
        real = Atlas.send

        def meddle(client, path, *rest):
            out = real(client, path, *rest)
            if f"/import/{kind}?" in path:
                change()
            return out
        return mock.patch.object(Atlas, "send", meddle)

    def test_a_new_location_that_became_another_one_stops_the_delivery(self):
        for theirs in (True, False):
            with self.subTest(made_by_a_colleague=theirs):
                self.stub.rows = {k: {} for k in self.stub.rows}
                self.stub.who["companyId"] = 1 + theirs
                name = f"H{theirs}"
                self.stub.save("locations", [{"name": "Other"}], by=2 if theirs else self.stub.who["id"])
                other = self.stub.all("locations")[0]["id"]
                self.full([["A", "Pump", "North", "", "", "Active"]], [["Q", "A", "Leak", "2025-01-05", "", "Open", ""]], name)
                self.a.prepare(BOT, name)
                self.approve(name)

                def swap(other=other):
                    ours = next(r["id"] for r in self.stub.all("locations") if r["name"] == "North")
                    self.stub.save("locations", [{"id": ours, "name": "Former"}, {"id": other, "name": "North"}])
                with self.swap_after("locations", swap):
                    self.work()
                self.assertEqual((self.a.latest(name)["state"], self.stub.all("assets")), ("stopped", []))
                self.assertIn("North leads to a record that isn't from here", self.a.latest(name)["error"])

    def test_a_new_location_that_changes_places_later_stops_the_delivery_too(self):
        self.full([["A", "Pump", "North", "", "", "Active"]], [["Q", "A", "Leak", "2025-01-05", "", "Open", ""]])
        self.approved()
        real = Delivery._landed

        def swap(this, *args, **kw):
            real(this, *args, **kw)
            if not self.stub.all("assets"):
                self.stub.save("locations", [{"id": self.stub.all("locations")[0]["id"], "name": "Former"}, {"name": "North"}])
        with mock.patch.object(Delivery, "_landed", swap):
            self.work()
        self.assertEqual((self.a.latest("H")["state"], self.stub.all("assets")), ("stopped", []))
        self.assertIn("North", self.a.latest("H")["error"])

    def test_an_asset_that_became_another_one_stops_its_work_orders(self):
        self.loaded()
        self.approved()

        def swap():
            a = next(r for r in self.stub.rows["assets"].values() if r["barCode"] == "A")
            a["name"] = "Old pump"
            self.stub.save("assets", [{"name": "Pump &amp; hose (A)", "barCode": "theirs"}])
        with self.swap_after("assets", swap):
            self.work()
        self.assertEqual((self.a.latest("H")["state"], self.titles()), ("stopped", []))
        self.assertIn("Pump & hose (A)", self.a.latest("H")["error"])

    def test_the_readback_covers_records_that_were_already_right(self):
        self.loaded()
        self.send()
        self.d.edit(BOT, "H", "equipment", {**test_desk.EQ_MAP, "purchase_cost": None})
        self.d.approve(ANN, "H", "equipment", self.d.latest(self.d.file(self.d.project("H"), "equipment")["id"])["digest"])
        self.load()
        self.approved()  # A and C are corrected, B was right
        next(r for r in self.stub.rows["assets"].values() if r["barCode"] == "B")["name"] = "Different"
        self.work()
        got = self.a.latest("H")["result"]
        self.assertEqual((got["records"], got["matched"], got["differences"]), (5, 3, self.a.check("H")["differences"]))
        self.assertEqual([x["id"] for x in got["differences"]], ["B", "W2"])

    def test_the_readback_notices_a_location_that_became_another_one(self):
        self.full([["A", "Pump", "North", "", "", "Active"]], [["Q", "A", "Leak", "2025-01-05", "", "Open", ""]])
        self.approved()

        def swap():
            self.stub.save("locations", [{"id": self.stub.all("locations")[0]["id"], "name": "Former"}, {"name": "North"}])
        with self.swap_after("work-orders", swap):
            self.work()
        self.assertEqual([(x["id"], x["what"]) for x in self.a.latest("H")["result"]["differences"]], [("North", "different"), ("A", "different")])
        self.assertEqual(self.a.check("H")["differences"], self.a.latest("H")["result"]["differences"])
        got = self.send()  # the person sees which location it leads to now, and approves
        self.assertEqual((self.sent(got), got["result"]["differences"], self.a.check("H")["ok"]), ([("assets", ["A"])], [], True))

    def test_an_asset_at_the_wrong_location_with_the_right_name_is_sent_again(self):
        self.stub.save("locations", [{"name": "Other"}, {"name": "North"}])
        other, north = self.stub.all("locations")
        self.full([["A", "Pump", "North", "", "", "Active"]], [["Q", "A", "Leak", "2025-01-05", "", "Open", ""]])
        self.send()
        asset = next(iter(self.stub.rows["assets"].values()))
        asset["location"] = {**asset["location"], "id": other["id"]}
        self.stub.rows["locations"][other["id"]]["name"] = "North"
        with mock.patch.object(Atlas, "places", lambda c: {"north": [north]}):
            self.assertEqual(self.sent(self.a.prepare(BOT, "H")), [("assets", ["A"])])

    def test_a_plan_from_another_version_is_refused_before_anything_is_written(self):
        self.loaded()
        self.a.prepare(BOT, "H")
        body = json.loads(self.d._one("SELECT body FROM deliveries")["body"])
        for key in ("format", "location_ids", "locations_there"):
            body.pop(key, None)
        old = json.dumps(body, sort_keys=True)
        self.d.con.execute("UPDATE deliveries SET body=?,digest=?", (old, delivery.digest_of(old)))
        with self.assertRaisesRegex(Refused, "another version"):
            self.approve()
        project = self.d.project("H")["id"]
        self.d.con.execute("UPDATE deliveries SET approved=digest,approved_by='Ann',approved_at=?", (time.time(),))
        jobs.enqueue(self.d.con, delivery.lane(project), "atlas", {"delivery": 1, "project": project}, f"{delivery.lane(project)}:atlas:old", 1)
        self.work()
        self.assertEqual((self.a.latest("H")["state"], self.stub.seen), ("stopped", []))
        self.assertIn("another version", self.a.latest("H")["error"])
        self.assertEqual(self.send()["state"], "sent")

    # ---- what a third review found ---------------------------------------------------
    def mine(self, kind="work-orders", name="H"):
        return self.a._mine(self.d.project(name), self.a.client.account(), kind)

    def two_customers(self):
        """Two projects for the same company in Atlas, whose work orders have the same numbers."""
        self.loaded()
        self.loaded([["X", "Lift", "", "", "Active"]], [["W1", "X", "2025-02-05", "", "Open"], ["W2", "X", "2025-02-06", "", "Open"]], "K")
        for name in ("H", "K"):
            self.a.prepare(BOT, name)
            self.approve(name)

    def job(self, name):
        """The waiting delivery of one project, claimed."""
        lane = delivery.lane(self.d.project(name)["id"])
        others = [r["id"] for r in self.d.con.execute("SELECT id FROM jobs WHERE state='queued' AND project_id!=?", (lane,))]
        for i in others:
            self.d.con.execute("UPDATE jobs SET state='held back' WHERE id=?", (i,))
        job = jobs.claim(self.d.con, "t")
        for i in others:
            self.d.con.execute("UPDATE jobs SET state='queued' WHERE id=?", (i,))
        return job

    def run_one(self, name):
        job = self.job(name)
        try:
            self.d.run_job(job)
        except Stopped as x:
            jobs.stop(self.d.con, job, x)
        except Unavailable as x:
            jobs.fail(self.d.con, job, x, x.not_before)
        return self.a.latest(name)

    def test_two_projects_never_send_the_same_work_order_at_the_same_time(self):
        self.two_customers()
        real, once = Atlas.send, []

        def other_first(client, path, *rest):
            if "work-orders" in path and not once:
                once.append(1)
                self.assertEqual(self.run_one("K")["state"], "sent")
            return real(client, path, *rest)
        with mock.patch.object(Atlas, "send", other_first):
            got = self.run_one("H")
        self.assertEqual((got["state"], self.titles()), ("stopped", ["W1", "W2"]))
        self.assertIn("another project here, K,", got["error"])
        plan = self.a.prepare(BOT, "H")["plan"]
        self.assertEqual(([x["id"] for x in plan["left_out"]], plan["requests"]), (["W1", "W2"], []))

    def test_a_request_without_an_answer_keeps_its_names_for_an_hour(self):
        self.two_customers()
        self.stub.next = [None, "drop_before_save"]
        self.assertEqual(self.run_one("H")["state"], "being sent")
        got = self.run_one("K")
        self.assertEqual((got["state"], self.titles()), ("stopped", []))
        self.assertIn("another project here, H,", got["error"])
        self.later(delivery.LATE + 60)
        self.assertEqual((self.run_one("H")["state"], self.titles()), ("sent", ["W1", "W2"]))
        self.assertEqual([x["id"] for x in self.a.prepare(BOT, "K")["plan"]["left_out"]], ["W1", "W2"])

    def test_a_project_that_was_given_up_does_not_take_what_another_one_sent_since(self):
        self.two_customers()
        self.stub.next = [None, "drop_before_save"]
        self.run_one("H")
        self.run_one("K")
        self.later(delivery.LATE + 60)
        self.approve("K")
        self.assertEqual((self.run_one("K")["state"], self.titles()), ("sent", ["W1", "W2"]))
        self.assertEqual((self.run_one("H")["state"], self.mine()), ("stopped", {}))
        self.assertEqual([x["id"] for x in self.a.prepare(BOT, "H")["plan"]["left_out"]], ["W1", "W2"])
        self.assertEqual(self.titles(), ["W1", "W2"])

    def test_a_project_may_take_over_names_whose_records_were_removed(self):
        self.loaded(name="Trial run")
        self.send("Trial run")
        self.stub.rows = {k: {} for k in self.stub.rows}
        self.loaded()
        self.assertEqual((self.send()["state"], self.titles()), ("sent", ["W1", "W2"]))

    def test_the_warning_is_about_one_address(self):
        other = AtlasStub(FAKE)
        threading.Thread(target=other.server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(other.server.server_close)
        self.addCleanup(other.server.shutdown)
        self.loaded()
        with mock.patch.dict(os.environ, {"DESK_ATLAS_URL": other.url}):
            self.assertEqual(self.send()["state"], "sent")
        self.approved()
        self.asleep_for_an_hour((http.client.HTTPConnection, "request"))
        with mock.patch.dict(os.environ, {"DESK_ATLAS_URL": other.url}):
            self.assertTrue(self.a.check("H")["ok"])
        self.assertEqual(self.a.latest("H")["state"], "check again")

    def test_the_warning_outlives_a_later_delivery_and_a_new_title(self):
        self.full([["A", "Pump", "", "", "", "Active"]], [["W1", "A", "Leak", "2025-01-05", "", "Open", ""], ["W2", "A", "Noise", "2025-01-06", "", "Open", ""]])
        self.approved()
        with mock.patch.object(self, "titles", lambda: ["W1", "W2"]):
            self.asleep_for_an_hour((http.client.HTTPConnection, "request"))
        self.assertEqual(self.titles(), ["W1: Leak"] * 2 + ["W2: Noise"] * 2)
        self.d.approve(ANN, "H", "work_orders", self.d.edit(BOT, "H", "work_orders", {**FULL["work_orders"][1], "description": None})["digest"])
        self.load()
        got = self.send()
        self.assertEqual((got["result"]["differences"], self.titles()), ([], ["W1", "W1: Leak", "W2", "W2: Noise"]))
        self.assertEqual(got["state"], "check again", "the second copies are still there, under the old titles")
        found = self.a.check("H")
        self.assertEqual((found["ok"], [x["what"] for x in found["extra_copies"]]), (False, ["W1: Leak", "W2: Noise"]))
        for i in [i for i, r in self.stub.rows["work-orders"].items() if ":" in r["title"]]:
            del self.stub.rows["work-orders"][i]
        self.assertTrue(self.a.check("H")["ok"])
        self.assertEqual(self.a.latest("H")["state"], "sent")

    def test_the_extra_copies_are_named_by_their_number_in_atlas(self):
        self.loaded()
        self.approved()
        self.asleep_for_an_hour((http.client.HTTPConnection, "request"))
        ours = set(self.mine().values())
        extra = {r["title"]: r["customId"] for r in self.stub.all("work-orders") if r["id"] not in ours}
        self.assertEqual({x["what"]: x["numbers"] for x in self.a.check("H")["extra_copies"]}, {k: [v] for k, v in extra.items()})

    def test_a_repeat_that_may_still_be_on_its_way_is_not_checked_off_too_soon(self):
        self.loaded()
        self.approved()
        self.stub.next = [None, None, "drop_before_save"]
        self.asleep_for_an_hour((http.client.HTTPConnection, "request"))
        self.assertEqual(self.a.check("H")["differences"], [])
        self.assertEqual(self.a.latest("H")["state"], "check again")
        self.later(delivery.LATE + 60)
        self.a.check("H")
        self.assertEqual(self.a.latest("H")["state"], "sent")

    def test_a_worker_that_lost_its_turn_does_not_write_down_old_numbers(self):
        self.loaded()
        self.approved()
        real, once, now = Delivery._landed, [], {}

        def meanwhile(this, p, row, plan, n, *rest, **kw):
            if plan["requests"][n]["kind"] == "work-orders" and not once:
                once.append(1)
                self.later(60)
                with closing(Desk(self.d.folder)) as other:
                    other.run_job(jobs.claim(other.con, "second"))
                self.stub.rows["work-orders"].clear()
                self.assertEqual(self.send()["state"], "sent")
                now.update(self.mine())
            return real(this, p, row, plan, n, *rest, **kw)
        with mock.patch.object(Delivery, "_landed", meanwhile), self.assertRaises(jobs.LostLease):
            self.d.run_job(jobs.claim(self.d.con, "first", lease=3))
        self.assertEqual(set(now.values()), set(self.stub.rows["work-orders"]))
        self.assertEqual(self.mine(), now)

    def test_somebody_elses_edit_does_not_count_as_a_correction_that_arrived(self):
        self.loaded()
        self.send()
        self.correct_orders()
        self.approved()
        self.stub.next = ["drop_before_save"]
        self.work()
        order = next(r for r in self.stub.rows["work-orders"].values() if r["title"] == "W1")
        order.update(priority="HIGH", updatedAt="2026-12-01T00:00:00Z")
        self.later(delivery.LATE + 60)
        self.work()
        got = self.a.latest("H")
        self.assertEqual((got["state"], got["requests_done"]), ("stopped", 0))
        self.assertIn("Atlas changed after this was prepared (W1)", got["error"])
        got = self.a.prepare(BOT, "H")
        self.assertEqual(got["plan"]["requests"][0]["items"][0]["was"]["priority"], "HIGH", "the person sees what would be replaced")
        self.approve()
        self.work()
        self.assertEqual((self.a.latest("H")["state"], self.a.latest("H")["result"]["differences"], self.titles()), ("sent", [], ["W1", "W2"]))

    def test_a_correction_that_arrived_without_an_answer_is_not_sent_again(self):
        self.loaded()
        self.send()
        self.correct_orders()
        self.approved()
        self.stub.next, n = ["drop_after_save"], len(self.stub.seen)
        self.work()
        self.assertEqual((self.a.latest("H")["state"], len(self.stub.seen)), ("sent", n + 1))

    def test_a_new_record_that_was_edited_at_once_still_counts_as_ours(self):
        """Atlas saves a request whole. So the other one, which is exactly as approved, shows that both arrived."""
        self.loaded()
        self.approved()
        self.stub.next = [None, "drop_after_save"]

        def edit():
            next(r for r in self.stub.rows["work-orders"].values() if r["title"] == "W1").update(priority="HIGH")
        with self.swap_after("work-orders", edit):
            self.work()
        got = self.a.latest("H")
        self.assertEqual((got["state"], [(x["id"], x["fields"]) for x in got["result"]["differences"]]), ("sent", [("W1", ["priority"])]))
        self.assertEqual(set(self.mine()), {"W1", "W2"})

    def test_when_half_of_a_request_is_gone_the_rest_is_still_known(self):
        self.loaded()
        self.approved()
        self.stub.next = [None, "drop_after_save"]

        def remove():
            del self.stub.rows["work-orders"][next(i for i, r in self.stub.rows["work-orders"].items() if r["title"] == "W1")]
        with self.swap_after("work-orders", remove):
            self.work()
        self.assertEqual(self.a.latest("H")["state"], "stopped")
        self.assertIn("only part of one request", self.a.latest("H")["error"])
        with self.assertRaisesRegex(Refused, "could still arrive"):
            self.a.prepare(BOT, "H")
        self.later(delivery.LATE + 60)
        plan = self.a.prepare(BOT, "H")["plan"]
        self.assertEqual((plan["left_out"], [i["id"] for r in plan["requests"] for i in r["items"]], set(self.mine())), ([], ["W1"], {"W2"}))
        self.approve()
        self.work()
        self.assertEqual((self.a.latest("H")["state"], self.titles()), ("sent", ["W1", "W2"]))

    def test_a_link_that_atlas_cannot_empty_is_shown_before_the_approval(self):
        """An import with nothing in the field leaves the old category, location or asset as it was."""
        self.full([["A", "Pump", "North", "", "", "Active"], ["B", "Fan", "North", "", "", "Active"]], [["W1", "A", "Leak", "2025-01-05", "", "Open", ""], ["W2", "B", "Noise", "2025-01-06", "", "Open", ""]])
        self.assertEqual(self.send()["state"], "sent")
        self.choose("equipment", site=None)
        got = self.a.prepare(BOT, "H")
        self.assertEqual((got["state"], self.sent(got)), ("nothing to send", []))
        self.assertEqual([(x["kind"], x["id"]) for x in got["plan"]["left_out"]], [("assets", "A"), ("assets", "B")])
        self.assertIn("its location is empty in your files", got["plan"]["left_out"][0]["why"])
        for r in self.stub.rows["assets"].values():
            r["location"] = None
        got = self.a.prepare(BOT, "H")
        self.assertEqual((got["plan"]["left_out"], self.sent(got)), ([], []))
        self.assertTrue(self.a.check("H")["ok"])

    def test_an_asset_that_cannot_be_corrected_does_not_hold_up_its_work_orders(self):
        self.full([["A", "Pump", "North", "", "", "Active"]], [["W1", "A", "Leak", "2025-01-05", "", "Open", ""]])
        self.stub.next = [None, None, "refused"]
        self.assertEqual(self.send()["state"], "stopped")
        self.choose("equipment", site=None)
        got = self.send()
        self.assertEqual(([x["id"] for x in got["plan"]["left_out"]], got["state"], self.titles()), (["A"], "sent", ["W1: Leak"]))
        self.choose("equipment", site=None, description=None)
        self.assertEqual([x["id"] for x in self.a.prepare(BOT, "H")["plan"]["left_out"]], ["A", "W1"], "they would look for a name that Atlas doesn't have")
        self.choose("equipment", site=None)
        next(iter(self.stub.rows["assets"].values()))["name"] = "PUMP (A)"
        self.stub.rows["work-orders"].clear()
        self.assertEqual([x["id"] for x in self.a.prepare(BOT, "H")["plan"]["left_out"]], ["A", "W1"], "the sender looks for a name with its capitals")

    def test_a_single_new_record_that_was_edited_at_once_is_not_lost(self):
        self.loaded(wo=ORDERS[:1])
        self.approved()
        self.stub.next = [None, "drop_after_save"]

        def edit():
            next(iter(self.stub.rows["work-orders"].values())).update(priority="HIGH", updatedAt="2026-12-01T00:00:00Z")
        with self.swap_after("work-orders", edit):
            self.work()
        got = self.a.latest("H")
        self.assertEqual((got["state"], [(x["id"], x["fields"]) for x in got["result"]["differences"]]), ("sent", [("W1", ["priority"])]))
        got = self.a.prepare(BOT, "H")
        self.assertEqual((got["plan"]["left_out"], got["plan"]["requests"][0]["items"][0]["was"]["priority"]), ([], "HIGH"), "a person sees the edit before it is replaced")

    def test_another_asset_with_the_same_name_is_noticed_whenever_it_comes(self):
        self.loaded([["B", "Bed", "", "", "Active"], ["C", "", "", "70", "Active"]], ORDERS[1:])
        self.approved()
        self.stub.save("assets", [{"name": "C", "barCode": "9"}])
        self.work()
        self.assertEqual((self.a.latest("H")["state"], len(self.stub.seen)), ("stopped", 0))
        self.assertIn("another asset called C", self.a.latest("H")["error"])
        self.stub.rows["assets"].clear()
        with self.swap_after("assets", lambda: self.stub.save("assets", [{"name": "C", "barCode": "9"}])):
            self.approve()
            self.work()
        self.assertEqual([(x["id"], x["what"]) for x in self.a.latest("H")["result"]["differences"]], [("C", "twice")])
        self.assertFalse(self.a.check("H")["ok"])

    def test_the_warning_does_not_depend_on_which_account_looks(self):
        self.loaded()
        self.approved()
        self.asleep_for_an_hour((http.client.HTTPConnection, "request"))
        self.stub.who["id"] = 7
        self.assertEqual(len(self.a.check("H")["extra_copies"]), 2)
        self.assertEqual(self.a.latest("H")["state"], "check again")

    def test_it_does_not_matter_which_of_two_copies_is_removed(self):
        self.loaded()
        self.approved()
        self.asleep_for_an_hour((http.client.HTTPConnection, "request"))
        for i in self.mine().values():
            del self.stub.rows["work-orders"][i]
        got = self.a.check("H")
        self.assertEqual((got["ok"], got["extra_copies"], self.titles()), (True, [], ["W1", "W2"]))
        self.assertEqual((self.a.latest("H")["state"], set(self.mine().values())), ("sent", set(self.stub.rows["work-orders"])))
        self.assertEqual(self.a.prepare(BOT, "H")["state"], "nothing to send")

    def test_a_repeat_next_to_the_record_of_another_project_is_shown_there(self):
        self.two_customers()
        real, once = http.client.HTTPConnection.request, []

        def sleep_first(*args, **kw):
            if not once and any("/import/work-orders" in str(x) for x in args):
                once.append(1)
                self.later(delivery.LATE + 61)
                self.d.con.execute("UPDATE jobs SET lease_until=? WHERE state='running'", (time.time() + 60,))  # nobody took this one over
                self.assertEqual(self.run_one("K")["state"], "sent")
            return real(*args, **kw)
        with mock.patch.object(http.client.HTTPConnection, "request", sleep_first):
            self.assertEqual(self.run_one("H")["state"], "stopped")
        self.assertEqual((self.titles(), self.mine()), (["W1", "W1", "W2", "W2"], {}))
        self.assertEqual((self.a.latest("K")["state"], len(self.a.check("K")["extra_copies"])), ("check again", 2))

    def test_a_repeat_of_a_location_is_found_under_other_capitals(self):
        """Another project can write the same location with other capitals. Atlas takes them for one name."""
        self.full([["A", "Pump", "north", "", "", "Active"]], [["W1", "A", "Leak", "2025-01-05", "", "Open", ""]])
        self.assertEqual(self.send()["state"], "sent")
        where = (self.d.project("H")["id"], self.stub.url, "1", "locations", "North", "North", self.a.client.account()["id"], time.time())
        self.d.con.execute("INSERT INTO maybe_twice VALUES(?,?,?,?,?,?,?,?)", where)
        known = self.mine("locations")
        self.stub.save("locations", [{"name": "North"}])
        self.assertEqual([x["what"] for x in self.a.check("H")["extra_copies"]], ["North"])
        self.assertEqual((self.a.latest("H")["state"], self.mine("locations")), ("check again", known))
        del self.stub.rows["locations"][known["north"]]
        self.assertEqual((self.a.check("H")["extra_copies"], list(self.mine("locations"))), ([], ["north"]))

    def test_other_capitals_in_an_assets_name_are_put_right_before_its_work_orders(self):
        self.loaded([["A", "Pump", "", "", "Active"]], ORDERS[:1])
        self.stub.next = [None, "refused"]
        self.assertEqual(self.send()["state"], "stopped")
        next(iter(self.stub.rows["assets"].values()))["name"] = "PUMP (A)"
        got = self.a.prepare(BOT, "H")
        self.assertEqual([(x["id"], x["was"]["name"]) for x in got["plan"]["requests"][0]["items"]], [("A", "PUMP (A)")])
        self.approve()
        self.work()
        self.assertEqual((self.a.latest("H")["state"], self.a.check("H")["ok"], len(self.titles())), ("sent", True, 1))

    def test_after_the_last_try_it_says_that_it_stopped(self):
        self.loaded()
        self.approved()
        self.stub.next = [None, "drop_before_save"]
        self.d.con.execute("UPDATE jobs SET attempts=4 WHERE state='queued'")
        self.work()
        got = self.a.latest("H")
        self.assertEqual(got["state"], "stopped")
        self.assertRegex(got["error"], "isn't sent again before .* UTC. That was the last of 5 tries, so it doesn't go on by itself")


class Address(unittest.TestCase):
    def test_a_key_never_crosses_the_network_in_the_open(self):
        for url, kw in [("http://atlas.example/api", {"key": "k"}), ("https://a:b@atlas.example/api", {"key": "k"}), ("https://atlas.example/api?x=1", {"key": "k"}),
                        ("ftp://atlas.example", {"key": "k"}), ("https://atlas.example/api", {}), ("https://atlas.example/api", {"session": "s"}), ("https://atlas.example/api", {"key": "k\nX: y"})]:
            with self.subTest(url, **kw), self.assertRaises(ValueError):
                Atlas(url, **kw)
        Atlas("https://atlas.example/api", key="k")
        Atlas("http://localhost:8080", session="s")

    def test_the_key_is_not_repeated_from_an_answer(self):
        self.assertNotIn(FAKE, Atlas("http://localhost", key=FAKE)._say({"message": f"bad key {FAKE}"}))


class Page(WithStub):
    """What a person sees and presses, over HTTP."""

    def setUp(self):
        super().setUp()
        self.app = App(self.d.folder, "Ann")
        threading.Thread(target=self.app.server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(self.app.server.server_close)
        self.addCleanup(self.app.server.shutdown)

    def ask(self, path, fields=None):
        c = http.client.HTTPConnection("127.0.0.1", self.app.port, timeout=20)
        body = None if fields is None else urlencode({**fields, "form": self.app.form})
        c.request("GET" if body is None else "POST", path, body, {"Cookie": f"desk={self.app.key}", "Content-Type": "application/x-www-form-urlencoded"})
        r = c.getresponse()
        return r.status, r.read(), r.headers

    def see(self, path="/p/H/atlas"):
        code, page, _ = self.ask(path)
        self.assertEqual(code, 200)
        return page.decode()

    def test_a_person_reads_everything_approves_and_sees_the_result(self):
        self.full([["A", "Pump & hose", "Main", "2020-01-02", "5", "Active"], ["B", "Bed", "Main", "", "", "Active"]], [["W1", "A", "Leak at joint", "2025-01-05", "2025-01-09", "Closed", "STAT"]])
        self.assertIn("Prepare what would be sent", self.see())
        self.assertEqual(self.ask("/p/H/atlas/prepare", {})[0], 303)
        page = self.see()
        import html
        shown = html.unescape(page)
        for r in self.a.latest("H")["plan"]["requests"]:
            self.assertIn(r["text"], shown, "the exact text of every request has to be on the page")
            self.assertIn(self.stub.url + r["path"], shown)
        for text in ("Approve and send 4 records", "stub@not-atlas.example", "Completed On is left empty", "Leak at joint"):
            self.assertIn(text, shown)
        seen = re.search(r"name=seen value=(\w+)", page)[1]
        _, _, head = self.ask("/p/H/atlas/approve", {"seen": seen})
        self.assertIn("tick%20the%20box", head["Location"])
        _, _, head = self.ask("/p/H/atlas/approve", {"seen": "0" * 64, "read": "yes"})
        self.assertIn("changed%20since%20you%20opened", head["Location"])
        self.assertEqual(self.stub.seen, [])
        self.assertEqual(self.ask("/p/H/atlas/approve", {"seen": seen, "read": "yes"})[2]["Location"], "/p/H/atlas")
        for _ in range(500):
            if self.a.latest("H")["state"] == "sent":
                break
            threading.Event().wait(0.02)
        page = self.see()
        self.assertIn("4 of 4 records are in Atlas as approved", page)
        self.assertIn("Approved by Ann", page)
        self.assertNotIn("Approve and send", page)

    def test_a_request_that_was_sent_again_is_on_the_page_until_a_comparison_is_right(self):
        self.loaded()
        self.send()
        project = self.d.project("H")["id"]
        self.d.con.execute("INSERT INTO maybe_twice VALUES(?,?,'1','work-orders','W1','W1',1,?)", (project, self.stub.url, time.time()))
        page = self.see()
        self.assertIn("may be in Atlas twice", page)
        self.assertIn("work orders <code>W1</code>", page)
        self.assertIn(self.stub.url, page)
        self.assertIn("atlas check", page)
        self.assertIn("5 of 5 records were in Atlas as approved", page)
        self.assertNotIn("Approve and send", page)
        self.assertTrue(self.a.check("H")["ok"])
        page = self.see()
        self.assertNotIn("may be in Atlas twice", page)
        self.assertIn("5 of 5 records are in Atlas as approved", page)

    def test_customer_text_is_never_run_and_what_is_left_out_is_named(self):
        self.loaded([["A", "<script>alert(1)</script>", "", "", "Active"], ["B", "Fan", "", "", "Active"]], [["W2", "B", "2025-01-06", "", "Open"]])
        self.ask("/p/H/atlas/prepare", {})
        page = self.see()
        self.assertNotIn("<script>alert", page)
        self.assertIn("web code", page)
        self.assertIn("Left out", page)

    def test_the_files_can_be_saved_without_an_address(self):
        self.loaded()
        with mock.patch.dict(os.environ, {"DESK_ATLAS_URL": ""}):
            code, data, head = self.ask("/p/H/atlas/file/2-assets.xlsx")
            self.assertEqual((code, data[:2], head["Content-Disposition"]), (200, b"PK", 'attachment; filename="2-assets.xlsx"'))
            self.assertEqual(self.ask("/p/H/atlas/file/passwords.txt")[0], 404)
            self.assertIn("DESK_ATLAS_URL", self.ask("/p/H/atlas/prepare", {})[2]["Location"])
        self.assertEqual(self.stub.seen, [])


class WholeRun(unittest.TestCase):
    def test_messy_files_of_every_pack_reach_the_stub(self):
        """The same run that docs/ATLAS.md reports for a real copy, here against the stub."""
        env = {k: v for k, v in os.environ.items() if not k.startswith("DESK_")}
        r = subprocess.run([sys.executable, "-X", "utf8", "-B", "-m", "evals.atlas_run"], cwd=SAMPLE.parent, env=env, capture_output=True, text=True, encoding="utf-8", timeout=300)
        self.assertEqual(r.returncode, 0, r.stdout[-3000:] + r.stderr[-3000:])
        self.assertIn("NOT the product", r.stdout)

    def test_a_stub_that_is_given_as_an_address_is_not_called_the_product(self):
        stub = AtlasStub(FAKE, hang=0.4)
        threading.Thread(target=stub.server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(stub.server.server_close)
        self.addCleanup(stub.server.shutdown)
        self.assertIn("NOT the product", atlas_run.name_of(Atlas(stub.url, key=FAKE)))
        with mock.patch.object(Atlas, "_read", lambda *_: {"id": 1, "companyId": 1}):
            self.assertEqual(atlas_run.name_of(Atlas("http://localhost:1", key=FAKE)), "a copy of Atlas CMMS at http://localhost:1")

    def test_every_pack_has_a_run(self):
        self.assertEqual(set(atlas_run.CUSTOMER), set(packs()))


class Fleet(WithStub):
    """The second business, added as data."""

    def test_the_rules_find_every_column_of_the_sample(self):
        for name, pack in packs().items():
            d = Desk(self.dir / name)
            self.addCleanup(d.close)
            project = prepare_trial(self.dir / name, name)
            for entity in pack["entities"]:
                got = d.latest(d.file(d.project(project), entity)["id"])["body"]
                empty = [f for f, c in got["columns"].items() if c is None]
                self.assertEqual(empty, ["install_date"] if entity == "equipment" else [], (name, entity))
                self.assertEqual([c for c in json.loads(d.file(d.project(project), entity)["columns"]) if c not in got["columns"].values()], ["In-Svc Dt"] if entity == "equipment" else [])

    def test_words_of_the_trade_are_known(self):
        fields = packs()["fleet"]["entities"]["repair_orders"]["fields"]
        self.assertEqual(mapping.suggest_values(fields["repair_type"], ["PM A", "Road Call", "Tires", "Alignment"]), {"pm a": "preventive", "road call": "repair", "tires": "tires", "alignment": None})

    def test_a_pack_can_be_chosen_on_the_command_line(self):
        with redirect_stdout(StringIO()):
            self.assertEqual(main(["--data", str(self.dir / "cli"), "create", "F", "--pack", "fleet"]), 0)
            self.assertEqual(main(["--data", str(self.dir / "cli"), "add", "F", "vehicles", str(SAMPLE / "vehicles.csv"), "--expected-rows", "10"]), 0)


if __name__ == "__main__":
    unittest.main()
