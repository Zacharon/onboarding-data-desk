import csv
import http.client
import json
import os
import random
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from datetime import date
from html.parser import HTMLParser
from io import StringIO
from pathlib import Path
from unittest import mock
from urllib.parse import quote, urlencode

from desk import clean, jobs, mapping, worker
from desk.__main__ import TRIAL, main, prepare_trial, try_it
from desk.core import Agent, Desk, Person, Refused
from desk.readers import BadFile, read_table
from desk.target import StaleWrite
from desk.web import App

ROOT = Path(__file__).resolve().parent.parent
ANN, BOT = Person("Ann"), Agent("bot")
TODAY = date(2026, 12, 1)
EQ = ["Tag", "Name", "Installed", "Cost", "Status"]
EQ_MAP = {"asset_tag": "Tag", "description": "Name", "install_date": "Installed", "purchase_cost": "Cost", "status": "Status"}
WO = ["WO", "Tag", "Opened", "Closed", "Status"]
WO_MAP = {"wo_number": "WO", "asset_tag": "Tag", "opened_at": "Opened", "completed_at": "Closed", "status": "Status"}


def write(path, header, rows, **kw):
    with open(path, "w", newline="", encoding=kw.get("enc", "utf-8")) as f:
        csv.writer(f, delimiter=kw.get("delim", ",")).writerows([header, *rows])
    return path


def unsynced(*a, real=sqlite3.connect, **kw):
    """A database that does not wait for the disk. Only a power cut could tell the difference, and no test cuts the power."""
    con = real(*a, **kw)
    con.execute("PRAGMA synchronous=OFF")
    return con


class Base(unittest.TestCase):
    def setUp(self):
        quick = mock.patch("sqlite3.connect", unsynced)
        quick.start()
        self.addCleanup(quick.stop)
        t = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(t.cleanup)
        self.dir = Path(t.name)
        self.d = Desk(self.dir / "data")
        self.addCleanup(self.d.close)

    def ready(self, eq, wo=None, name="H", **edit):
        d = self.d
        d.create(BOT, name, as_of="2026-12-01")
        d.add_file(BOT, name, "equipment", write(self.dir / f"{name}e.csv", EQ, eq))
        d.approve(ANN, name, "equipment", d.edit(BOT, name, "equipment", EQ_MAP, **edit)["digest"])
        if wo is not None:
            d.add_file(BOT, name, "work_orders", write(self.dir / f"{name}w.csv", WO, wo))
            d.approve(ANN, name, "work_orders", d.edit(BOT, name, "work_orders", WO_MAP)["digest"])

    def load(self, name="H"):
        self.d.start_load(BOT, name)
        worker.work(self.d.folder)

    def stored(self, entity="equipment"):
        return {r["key"]: r["data"] for r in self.d.target.records(1, entity)}

    def codes(self):
        return {(x["row_no"], x["field"]): x["code"] for x in self.d.problems("H")}


class Cleaning(unittest.TestCase):
    def date(self, text, **rule):
        return clean.clean(text, {"type": "date"}, TODAY, rule or None)

    def test_dates_that_can_be_read(self):
        for text, rule, want in [("2024-03-05", {}, "2024-03-05"), ("2024/03/05", {}, "2024-03-05"), ("20240305", {}, "2024-03-05"), ("2024-03-05T10:00:00", {}, "2024-03-05"), ("3/5/2024", {"order": "mdy"}, "2024-03-05"),
                                 ("3/5/2024", {"order": "dmy"}, "2024-05-03"), ("05-Mar-2024", {}, "2024-03-05"), ("March 5, 2024", {}, "2024-03-05"),
                                 ("3/5/98", {"order": "mdy"}, "1998-03-05"), ("45356", {"excel_serial": True}, "2024-03-05"), ("25/12/2023", {"order": "hold"}, "2023-12-25")]:
            self.assertEqual(self.date(text, **rule), want, text)

    def test_dates_that_must_be_refused(self):
        for text, rule, code in [("3/5/2024", {"order": "hold"}, "ambiguous_date"), ("3/5/2024", {}, "ambiguous_date"), ("2/30/2024", {"order": "mdy"}, "bad_date"),
                                 ("25/12/2023", {"order": "mdy"}, "bad_date"), ("2018", {}, "partial_date"), ("June 2015", {}, "partial_date"), ("45356", {}, "bad_date"),
                                 ("soon", {}, "bad_date"), ("0024-01-01", {}, "bad_date")]:
            with self.assertRaises(clean.Problem, msg=text) as c:
                self.date(text, **rule)
            self.assertEqual(c.exception.code, code, text)

    def test_amounts_numbers_and_ids(self):
        ok = [("$1,234.50", "money", "1234.50"), ("12", "money", "12.00"), ("Quarterly", "int", 3), ("2 years", "int", 24), ("1.5 hrs", "number", "1.5"), (" ab-1\u00a0", "id", "AB-1"), ("0012", "id", "0012"), ("'0012", "id", "0012"), ('="0012"', "id", "0012"), ("Pump &amp; Motor", "text", "Pump & Motor"), ("Caf\u00e9", "text", "Caf\u00e9"), ("O'Brien", "text", "O'Brien"), ("12.0", "id", "12")]
        for raw, kind, want in ok:
            self.assertEqual(clean.clean(raw, {"type": kind}, TODAY), want, raw)
        for raw, kind in [("1.234,50", "money"), ("$5k", "money"), ("(50)", "money"), ("1,23", "money"), ("Bi-Annual", "int"), ("NaN.0", "number"), ("Infinity", "number"), ("1.2E+11", "id")]:
            with self.assertRaises(clean.Problem, msg=raw):
                clean.clean(raw, {"type": kind}, TODAY)

    def test_cells_that_look_fine_but_are_not(self):
        for raw, kind, code in [("1,5 hrs", "number", "bad_number"), ("$1.234", "money", "bad_amount"), ("#REF!", "text", "broken_cell"), ("Caf\ufffd", "text", "broken_cell"),
                                ("2026-03-12 00:00:00", "id", "broken_cell"), ("2026-03-12 00:00:00", "text", "broken_cell"), ('"', "text", "ditto"), ("Total", "id", "footer_row"),
                                ("(250 rows affected)", "id", "footer_row"), ("Caf\u00c3\u00a9", "text", "broken_cell"), ("=1+1", "text", "broken_cell")]:
            with self.assertRaises(clean.Problem, msg=raw) as c:
                clean.clean(raw, {"type": kind}, TODAY)
            self.assertEqual(c.exception.code, code, raw)
        for text, code in [("2024-03-05 or maybe April", "bad_date"), ("3/5/2024 10:00 est.", "bad_date"), ("1/1/1900", "placeholder_date"), ("1970-01-01", "placeholder_date"), ("3/5/30", "ambiguous_date")]:
            with self.assertRaises(clean.Problem, msg=text) as c:
                self.date(text, order="mdy")
            self.assertEqual(c.exception.code, code, text)
        self.assertEqual(clean.clean("19.989999999999998", {"type": "money"}, TODAY), "19.99")
        self.assertEqual(self.date("3/5/2024 10:00:00 PM", order="mdy"), "2024-03-05")
        self.assertEqual(self.date("1970-01-01", confirmed=True), "1970-01-01")

    def test_half_converted_dates_are_held(self):
        rule = clean.infer_date_rule(["2024-03-04 00:00:00", "2024-05-06 00:00:00", "45293", "25/12/2023"])
        self.assertTrue(rule["swapped"])
        with self.assertRaises(clean.Problem):
            self.date("2024-03-04 00:00:00", **rule)
        self.assertEqual(self.date("25/12/2023", **rule), "2023-12-25")
        self.assertFalse(clean.infer_date_rule(["2024-03-04", "2024-05-06", "2024-05-16", "25/12/2023"])["swapped"])

    def test_a_chosen_meaning_applies_to_the_word_as_written(self):
        spec = {"type": "enum", "values": ["active"]}
        words = {**mapping.suggest_values(spec, ["Up &amp; running"]), "up &amp; running": "active"}
        self.assertEqual(clean.clean("Up &amp; Running", spec, TODAY, None, words), "active")

    def test_date_order_comes_from_the_whole_column(self):
        self.assertEqual(clean.infer_date_rule(["1/2/2024", "1/13/2024"])["order"], "mdy")
        self.assertEqual(clean.infer_date_rule(["1/2/2024", "13/1/2024"])["order"], "dmy")
        self.assertEqual(clean.infer_date_rule(["1/13/2024", "13/1/2024"])["order"], "hold")
        self.assertIsNone(clean.infer_date_rule(["1/2/2024"])["order"])


class Reading(Base):
    def test_title_lines_delimiter_and_old_encoding(self):
        p = self.dir / "x.csv"
        p.write_bytes("Café export\n\nTag;Name\n1;Pump é\n;\n2;Bed\n".encode("cp1252"))
        header, rows = read_table(p)
        self.assertEqual(header, ["Tag", "Name"])
        self.assertEqual(rows, [(4, {"Tag": "1", "Name": "Pump é"}), (6, {"Tag": "2", "Name": "Bed"})])

    def test_bad_shapes_are_refused(self):
        for text in ["A,A\n1,2\n", "A,B\n1,2,3\n", "just one thing\n", "A,B,C\n1,broken\nline,3\n", 'A,B\n1,"5" pipe"\n']:
            p = self.dir / "b.csv"
            p.write_text(text)
            with self.assertRaises(BadFile, msg=text):
                read_table(p)


    def test_utf16_and_commas_in_a_tab_file(self):
        p = self.dir / "u.txt"
        p.write_bytes("Tag\tName\nA1\tx, y, z\nA2\ta, b, c\n".encode("utf-16"))
        self.assertEqual(read_table(p), (["Tag", "Name"], [(2, {"Tag": "A1", "Name": "x, y, z"}), (3, {"Tag": "A2", "Name": "a, b, c"})]))

    def book(self, rows, change=None):
        from openpyxl import Workbook
        w, p = Workbook(), self.dir / "b.xlsx"
        for r in rows:
            w.active.append(r)
        if change:
            change(w)
        w.save(p)
        return p

    def test_excel_is_read_the_way_it_looks(self):
        def formats(w):
            s = w.active
            s["A2"].number_format, s["A3"].number_format, s["A4"].number_format = "00000", '"HP-"000', "0.00"
        got = read_table(self.book([["Tag", "Name"], [7, "x"], [12, 1234567890123456], [5, True]], formats))[1]
        self.assertEqual([list(r.values()) for _, r in got], [["00007", "x"], ["HP-012", "1.23457e+15"], ["5", "True"]])

    def test_excel_files_that_would_lose_data_are_refused(self):
        rows = [["Tag", "Name"], ["A1", "x"], ["A2", "y"]]
        for change, said in [(lambda w: w.create_sheet("More").append(["A3"]), "2 sheets"), (lambda w: w.active.merge_cells("B2:B3"), "merged"),
                             (lambda w: w.active.__setitem__("B2", "=1+2"), "no saved result")]:
            with self.assertRaisesRegex(BadFile, said):
                read_table(self.book(rows, change))
        bad = self.dir / "bad.xlsx"
        bad.write_bytes(b"not a workbook")
        with self.assertRaisesRegex(BadFile, "can't be read"):
            read_table(bad)


class Mapping(unittest.TestCase):
    F = {"asset_tag": {"type": "id", "about": ""}, "model": {"type": "text", "about": ""}}
    C = [{"name": "Tag", "samples": []}, {"name": "Model", "samples": []}]

    def test_model_can_only_choose_real_columns_once(self):
        got = mapping.parse_answer('Sure! {"asset_tag":"Tag","model":"Tag","evil":"DROP TABLE"}', self.F, self.C)
        self.assertEqual(got, {"asset_tag": "Tag", "model": None})
        self.assertEqual(mapping.parse_answer('{"asset_tag":"Invented"}', self.F, self.C), {"asset_tag": None, "model": None})
        with self.assertRaises(ValueError):
            mapping.parse_answer("I can't help with that", self.F, self.C)

    def test_disagreement_is_marked(self):
        got = mapping.combine({"asset_tag": "Tag", "model": None}, {"asset_tag": "Tag", "model": "Model"})
        self.assertEqual([got["asset_tag"]["check"], got["model"]["check"], got["model"]["column"]], [False, True, "Model"])


class Rules(Base):
    GOOD = ["A-1", "Pump", "1/13/2020", "$5.00", "Active"]

    def test_only_a_person_can_decide(self):
        d = self.d
        d.create(BOT, "H", as_of="2026-12-01")
        d.add_file(BOT, "H", "equipment", write(self.dir / "e.csv", EQ, [self.GOOD, ["", "x", "", "", ""]]))
        m = d.edit(BOT, "H", "equipment", EQ_MAP)
        for call in (lambda: d.approve(BOT, "H", "equipment", m["digest"]), lambda: d.decide(BOT, "H", "equipment", [3], "asset_tag", "skip", "r"),
                     lambda: d.sign_off(BOT, "H", "x"), lambda: d.undo_load(BOT, "H")):
            with self.assertRaisesRegex(Refused, "only a person"):
                call()

    def test_approval_covers_exactly_what_was_seen(self):
        d = self.d
        self.ready([self.GOOD])
        old = d.latest(1)["digest"]
        d.edit(BOT, "H", "equipment", {**EQ_MAP, "description": None})
        with self.assertRaisesRegex(Refused, "changed since"):
            d.approve(ANN, "H", "equipment", old)
        with self.assertRaisesRegex(Refused, "isn't approved"):
            d.start_load(BOT, "H")

    def test_undecided_dates_and_missing_key_block_approval(self):
        d = self.d
        d.create(BOT, "H")
        d.add_file(BOT, "H", "equipment", write(self.dir / "e.csv", EQ, [["1", "x", "1/2/2020", "", ""]]))
        with self.assertRaisesRegex(Refused, "day-first or month-first"):
            d.approve(ANN, "H", "equipment", d.edit(BOT, "H", "equipment", EQ_MAP)["digest"])
        with self.assertRaisesRegex(Refused, "no column"):
            d.approve(ANN, "H", "equipment", d.edit(BOT, "H", "equipment", {"description": "Name"})["digest"])

    def test_repeats_merge_and_conflicts_hold(self):
        self.ready([self.GOOD, [" a-1", "Pump", "01/13/2020", "5", "active"], ["B", "x", "", "", ""], ["B", "y", "", "", ""]])
        self.load()
        self.assertEqual(set(self.stored()), {"A-1"})
        self.assertEqual(self.codes(), {(4, "asset_tag"): "conflicting_duplicate", (5, "asset_tag"): "conflicting_duplicate"})
        self.d.decide(ANN, "H", "equipment", [5], None, "skip", "old copy")
        self.load()
        self.assertEqual(self.stored()["B"]["description"], "x")

    def test_full_path_to_sign_off_and_undo(self):
        self.ready([self.GOOD, ["007", "Bed", "", "", "Loaner"]],
                   [["W1", "A-1", "1/13/2025", "1/14/2025", "Closed"], ["W2", "7", "1/15/2025", "", "Open"], ["W3", "A-1", "1/15/2025", "1/14/2025", "Closed"]])
        self.load()
        self.assertEqual(self.codes(), {(3, "status"): "unknown_value", (3, "asset_tag"): "no_match", (4, "completed_at"): "wrong_order"})
        d = self.d
        self.assertFalse(d.report("H")["go"])
        with self.assertRaisesRegex(Refused, "still fail"):
            d.sign_off(ANN, "H", d.report("H")["digest"])
        d.decide(ANN, "H", "equipment", [3], "status", "set", "customer confirmed", "active")
        d.decide(ANN, "H", "work_orders", [4], "completed_at", "blank", "customer doesn't know")
        self.load()
        hint = [x["hint"] for x in d.problems("H")]
        self.assertEqual(hint, ["007"])
        d.decide(ANN, "H", "work_orders", [3], "asset_tag", "set", "zeros lost in Excel", "007")
        self.assertFalse(d.report("H")["go"], "a decision that isn't loaded yet must not pass")
        self.load()
        r = d.report("H")
        self.assertTrue(r["go"], [c for c in r["checks"] if not c["ok"]])
        self.assertEqual(self.stored("work_orders")["W2"]["asset_tag"], "007")
        d.sign_off(ANN, "H", r["digest"])
        self.assertTrue(d.report("H")["signed_off"])
        d.target.con.execute("UPDATE records SET data=replace(data,'Pump','Pomp')")
        r = d.report("H")
        self.assertFalse(r["go"])
        self.assertIsNone(r["signed_off"], "changing the data must void the sign-off")
        self.assertEqual(d.undo_load(ANN, "H"), 5)
        self.assertEqual(d.target.records(1), [])
        self.assertFalse(d.report("H")["go"])
        self.load()
        self.assertTrue(d.report("H")["go"])

    def test_lost_and_extra_records_are_noticed(self):
        self.ready([self.GOOD], [["W1", "A-1", "1/13/2025", "", "Open"]])
        self.load()
        self.assertTrue(self.d.report("H")["go"])
        self.d.target.con.execute("DELETE FROM records WHERE entity='equipment'")
        names = [c["name"] for c in self.d.report("H")["checks"] if not c["ok"]]
        self.assertIn("equipment: the new system holds exactly the loaded rows", names)
        self.assertIn("work_orders: every asset_tag points to a loaded record", names)

    def test_a_decision_can_swap_two_ids(self):
        rows = [[f"T{i}", "x", "", "", "?x" if i in (0, 399) else ""] for i in range(400)]
        self.ready(rows)
        self.load()
        for n in (2, 401):
            self.d.decide(ANN, "H", "equipment", [n], "status", "blank", "r")
        self.load()
        self.d.con.executemany("INSERT INTO decisions(file_id,row_no,field,col,action,value,reason,by,at) VALUES(1,?,'asset_tag','Tag','set',?,'swap','Ann','')", [(2, "T399"), (401, "T0")])
        self.load()
        self.assertEqual(len(self.stored()), 400)
        self.assertEqual([r["row_no"] for r in self.d.target.records(1) if r["key"] in ("T0", "T399")], [401, 2])

    def test_rows_that_are_not_items_are_held(self):
        self.ready([["ICU WING", "", "", "", ""], self.GOOD, EQ, ["Total", "", "", "5", ""]])
        self.load()
        self.assertEqual(set(self.stored()), {"A-1"})
        self.assertEqual({n: c for (n, f), c in self.codes().items() if f == "asset_tag"}, {2: "heading_row", 4: "repeated_header", 5: "footer_row"})

    def test_a_unit_in_the_column_name_is_not_ignored(self):
        d, cols = self.d, {"asset_tag": "Tag", "pm_interval_months": "PM Interval (weeks)", "purchase_cost": "Cost (CAD)"}
        d.create(BOT, "H")
        d.add_file(BOT, "H", "equipment", write(self.dir / "e.csv", list(cols.values()), [["A", "26", "$5"], ["B", "6 months", ""]]))
        m = d.edit(BOT, "H", "equipment", cols)
        self.assertEqual(sum("will be held" in n for n in m["body"]["notes"]), 2)
        d.approve(ANN, "H", "equipment", m["digest"])
        self.load()
        self.assertEqual(self.stored()["B"]["pm_interval_months"], 6)
        self.assertEqual(set(self.codes().values()), {"unclear_unit"})

    def test_repeats_that_differ_in_an_unmoved_column_are_held(self):
        d = self.d
        d.create(BOT, "H")
        d.add_file(BOT, "H", "equipment", write(self.dir / "e.csv", ["Tag", "Name", "Plate"], [["A", "Pump", "P1"], ["A", "Pump", "P2"], ["B", "Bed", "P3"], ["B", "Bed", "p3 "]]))
        d.approve(ANN, "H", "equipment", d.edit(BOT, "H", "equipment", {"asset_tag": "Tag", "description": "Name"})["digest"])
        self.load()
        self.assertEqual(set(self.stored()), {"B"})
        self.assertIn("differ in Plate", d.problems("H")[0]["message"])

    def test_an_answer_lapses_when_its_column_changes_and_can_be_taken_back(self):
        d = self.d
        d.create(BOT, "H", as_of="2026-12-01")
        d.add_file(BOT, "H", "equipment", write(self.dir / "e.csv", ["Tag", "Bad", "Good"], [["A", "soon", "2020-01-02"]]))

        def use(col):
            d.approve(ANN, "H", "equipment", d.edit(BOT, "H", "equipment", {"asset_tag": "Tag", "install_date": col})["digest"])
        use("Bad")
        self.load()
        d.decide(ANN, "H", "equipment", [2], "install_date", "blank", "r")
        use("Good")
        with self.assertRaisesRegex(Refused, "load again first"):
            d.decide(ANN, "H", "equipment", [2], "install_date", "blank", "r")
        self.load()
        self.assertEqual(self.stored()["A"]["install_date"], "2020-01-02")
        use("Bad")
        self.load()
        self.assertIsNone(self.stored()["A"]["install_date"])
        with self.assertRaisesRegex(Refused, "only a person"):
            d.take_back(BOT, "H", d.decisions("H")[0]["id"])
        d.take_back(ANN, "H", d.decisions("H")[0]["id"])
        self.assertEqual(d.decisions("H"), [])
        self.load()
        self.assertEqual(self.codes(), {(2, "install_date"): "bad_date"})

    def test_extra_copies_and_stray_records_fail_the_report(self):
        self.ready([self.GOOD], [["W1", "A-1", "1/13/2025", "", "Open"]])
        self.load()
        con = self.d.target.con
        con.execute("INSERT INTO records SELECT project_id,entity,'COPY',file_id,row_no,chunk,data FROM records WHERE entity='equipment'")
        self.assertFalse(self.d.report("H")["go"])
        con.execute("UPDATE records SET row_no=99 WHERE key='COPY'")
        self.assertFalse(self.d.report("H")["go"])

    def test_samples_stay_home_unless_asked(self):
        d = self.d
        d.create(BOT, "H")
        d.add_file(BOT, "H", "equipment", write(self.dir / "e.csv", EQ, [["SECRET-9", "x", "", "", ""]]))
        seen = []

        def ask(prompt, model, schema):
            seen.append(prompt)
            return "{}"
        d.suggest(BOT, "H", "equipment", "m", ask=ask)
        d.suggest(BOT, "H", "equipment", "m", send_samples=True, ask=ask)
        self.assertEqual(["SECRET-9" in p for p in seen], [False, True])

        def down(*_):
            raise OSError("offline")
        m = d.suggest(BOT, "H", "equipment", "m", ask=down)
        self.assertEqual(m["suggester"], "rules")
        self.assertIn("no usable answer", m["body"]["notes"][-1])


class Queue(Base):
    def start(self, n=400):
        self.ready([[f"T{i}", "x", "", "", ""] for i in range(n)])
        self.d.start_load(BOT, "H")
        self.d.run_job(jobs.claim(self.d.con, "idx"))

    def test_asking_twice_queues_once(self):
        self.ready([["1", "x", "", "", ""]])
        self.d.start_load(BOT, "H")
        n = self.d.con.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        with self.assertRaisesRegex(Refused, "already running"):
            self.d.start_load(BOT, "H")
        worker.work(self.d.folder)
        self.d.start_load(BOT, "H")
        self.assertEqual(self.d.con.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], n)

    def test_late_worker_cannot_overwrite_newer_work(self):
        self.start()
        late = jobs.claim(self.d.con, "late", lease=0.0)
        time.sleep(0.02)
        new = jobs.claim(self.d.con, "new", lease=60)
        self.assertEqual(late["id"], new["id"])
        self.assertGreater(new["token"], late["token"])
        self.d.run_job(new)
        before = self.d.target.records(1)
        with self.assertRaises(StaleWrite):
            self.d.run_job(late)
        with self.assertRaises(jobs.LostLease):
            jobs.finish(self.d.con, late)
        self.assertEqual(self.d.target.records(1), before)

    def test_without_the_token_check_the_late_write_lands(self):
        """Proves the test above can fail: the same late write gets through once the fence is removed."""
        self.start()
        late = jobs.claim(self.d.con, "late", lease=0.0)
        time.sleep(0.02)
        self.d.run_job(jobs.claim(self.d.con, "new", lease=60))
        self.d.target.con.execute("DELETE FROM fences")
        self.d.target.put_chunk(1, "equipment:2", late["token"], [])
        self.assertEqual(self.d.target.records(1), [])

    def test_undo_beats_a_worker_that_was_mid_job(self):
        self.start()
        job = jobs.claim(self.d.con, "slow", lease=60)
        self.d.undo_load(ANN, "H")
        with self.assertRaises(StaleWrite):
            self.d.run_job(job)
        self.assertEqual(self.d.target.records(1), [])

    def test_a_lease_starts_after_the_wait_for_the_database(self):
        self.start()
        other = sqlite3.connect(self.d.folder / "desk.db", isolation_level=None, check_same_thread=False)
        self.addCleanup(other.close)

        def lease_left(take):
            other.execute("BEGIN IMMEDIATE")
            free = threading.Timer(1.5, other.execute, ("COMMIT",))
            free.start()
            job = take()
            free.join()
            until = self.d.con.execute("SELECT lease_until FROM jobs WHERE state='running'").fetchone()[0]
            return job, until - time.time()
        job, left = lease_left(lambda: jobs.claim(self.d.con, "w", 1.5))
        self.assertGreater(left, 0, "the lease ran out before the work began")
        _, left = lease_left(lambda: jobs.renew(self.d.con, job, 1.5))
        self.assertGreater(left, 0, "a renewed lease had already run out")

    def test_failed_job_stops_the_line_and_can_be_retried(self):
        self.start()
        job = jobs.claim(self.d.con, "w")
        self.d.con.execute("UPDATE jobs SET attempts=5 WHERE id=?", (job["id"],))
        jobs.fail(self.d.con, {**job, "attempts": 5}, "target is down")
        self.assertFalse(self.d.report("H")["go"])
        worker.work(self.d.folder)
        self.d.start_load(BOT, "H")
        worker.work(self.d.folder)
        self.assertEqual(len(self.stored()), 400)

    def test_one_failed_project_does_not_strand_another(self):
        self.ready([["A", "x", "", "", ""]], name="H")
        self.ready([["B", "y", "", "", ""]], name="Two")
        self.d.start_load(BOT, "H")
        self.d.start_load(BOT, "Two")
        con = self.d.con
        con.execute("UPDATE jobs SET state='failed' WHERE project_id=1 AND kind='index'")
        con.execute("UPDATE jobs SET run_after=? WHERE project_id=2 AND kind='index'", (time.time() + 0.5,))
        worker.work(self.d.folder)
        self.assertEqual({r[0] for r in con.execute("SELECT state FROM jobs WHERE project_id=2")}, {"done"})

    def test_killing_workers_loses_and_repeats_nothing(self):
        n = 1000
        self.ready([[f"T{i}", "x", "", "", ""] for i in range(n)], [[f"W{i}", f"T{i % n}", "2025-01-05", "", "Open"] for i in range(n)])
        self.d.start_load(BOT, "H")
        r, live, kills, end = random.Random(1), {}, 0, time.time() + 90

        def spawn():
            name = f"w{len(live) + kills}-{kills}"
            live[name] = subprocess.Popen([sys.executable, "-m", "desk.worker", str(self.d.folder), "--name", name, "--lease", "1", "--pause", "0.15"],
                                          cwd=ROOT, stdout=subprocess.DEVNULL)
        for _ in range(3):
            spawn()
        # Kill whoever holds a job, at a random moment. The queue gives up on a job after five tries, so hit each one twice at most: a slow disk can cost it a lease too.
        while kills < 6 and time.time() < end and self.d.con.execute("SELECT 1 FROM jobs WHERE state!='done'").fetchone():
            held = self.d.con.execute("SELECT worker FROM jobs WHERE state='running' AND attempts<=2").fetchall()
            victim = next((w for (w,) in held if w in live), None)
            if victim is None:
                time.sleep(0.01)
                continue
            time.sleep(r.uniform(0, 0.25))
            p = live.pop(victim)
            p.kill()
            p.wait(timeout=30)
            kills += 1
            spawn()
        for p in live.values():
            p.wait(timeout=90)
        worker.work(self.d.folder)
        self.assertEqual([tuple(x) for x in self.d.con.execute("SELECT kind,attempts,error FROM jobs WHERE state!='done'")], [])
        retried = self.d.con.execute("SELECT COUNT(*) FROM jobs WHERE attempts>1").fetchone()[0]
        self.assertGreater(kills, 3)
        self.assertGreater(retried, 0, "no job was interrupted, so this run proved nothing")
        rep = self.d.report("H")
        self.assertEqual([c for c in rep["checks"] if not c["ok"]], [])
        self.assertEqual([len(self.d.target.records(1, e)) for e in ("equipment", "work_orders")], [n, n])


class Forms(HTMLParser):
    """What a browser would send for each form if the person changed nothing."""
    def __init__(self, page):
        super().__init__()
        self.all, self.name, self.first = [], None, False
        self.feed(page)

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "form":
            self.all.append((a["action"], {}))
        elif not self.all:
            return
        elif tag == "select":
            self.name, self.first = a["name"], True
        elif tag == "option" and (self.first or "selected" in a):
            self.all[-1][1][self.name], self.first = a["value"], False
        elif tag == "input" and a.get("name") and a.get("type") != "checkbox":
            self.all[-1][1][a["name"]] = a.get("value") or ""


class Web(Base):
    base = "/p/" + quote(TRIAL, safe="")

    def setUp(self):
        super().setUp()
        self.start()

    def start(self):
        self.app = App(self.d.folder, "Ann")
        threading.Thread(target=self.app.server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(self.app.server.server_close)
        self.addCleanup(self.app.server.shutdown)

    def ask(self, method, path, fields=None, cookie=True, host=None, form=True):
        c = http.client.HTTPConnection("127.0.0.1", self.app.port, timeout=20)
        head = {"Host": host or f"127.0.0.1:{self.app.port}"}
        if cookie:
            head["Cookie"] = f"desk={self.app.key}"
        body = None
        if fields is not None:
            body = urlencode({**fields, **({"form": self.app.form} if form else {})}, doseq=True)
            head["Content-Type"] = "application/x-www-form-urlencoded"
        c.request(method, path, body, head)
        r = c.getresponse()
        return r.status, r.read().decode(), r.headers

    def test_strangers_are_turned_away(self):
        self.assertEqual(self.ask("GET", "/", cookie=False)[0], 403)
        self.assertEqual(self.ask("GET", "/", host="evil.example")[0], 421)
        self.assertEqual(self.ask("POST", "/new", {"name": "X"}, form=False)[0], 403)
        self.assertEqual(self.d._all("SELECT * FROM projects"), [])

    def test_customer_text_is_never_run(self):
        bad = "<script>alert(1)</script>"
        self.d.create(BOT, bad)
        self.d.add_file(BOT, bad, "equipment", write(self.dir / "e.csv", ["Tag", bad, "Status"], [["1", bad, bad]]))
        self.d.suggest(BOT, bad, "equipment")
        from urllib.parse import quote
        for path in ("", "/map/equipment", "/report", "/held"):
            code, page, _ = self.ask("GET", f"/p/{quote(bad, safe='')}{path}")
            self.assertEqual(code, 200, path)
            self.assertNotIn("<script>alert", page, path)

    def test_approve_load_decide_and_sign_off_by_hand(self):
        d = self.d
        d.create(BOT, "H", as_of="2026-12-01")
        d.add_file(BOT, "H", "equipment", write(self.dir / "e.csv", EQ, [["A", "Pump", "2020-01-02", "5", "Loaner"]]))
        d.add_file(BOT, "H", "work_orders", write(self.dir / "w.csv", WO, [["W1", "A", "2025-01-13", "", "Open"]]))
        for ent, m in (("equipment", EQ_MAP), ("work_orders", WO_MAP)):
            seen = d.edit(BOT, "H", ent, m)["digest"]
            self.assertIn("Approve these columns", self.ask("GET", f"/p/H/map/{ent}")[1])
            f = {"seen": seen, "do": "approve", **{f"col:{k}": m.get(k, "") for k in d.pack(d.project("H"))["entities"][ent]["fields"]}}
            f |= {f"order:{k}": "mdy" for k in m if k.endswith(("_date", "_at"))}
            self.assertEqual(self.ask("POST", f"/p/H/map/{ent}/save", f)[2]["Location"], "/p/H")

        def load():
            self.ask("POST", "/p/H/load", {})
            for _ in range(200):
                if not d._one("SELECT 1 FROM jobs WHERE state!='done'"):
                    return
                time.sleep(0.05)
            self.fail("load never finished")
        load()
        self.assertIn("loaner", self.ask("GET", "/p/H/held")[1].lower())
        where = self.ask("POST", "/p/H/held/decide", {"entity": "equipment", "field": "status", "row": [2], "action": "set", "value": "active", "reason": "asked Pat"})[2]["Location"]
        self.assertIn("saved", where)
        load()
        self.assertIn("Ready to go live", self.ask("GET", "/p/H/report")[1])
        self.ask("POST", "/p/H/report/sign", {"seen": d.report("H")["digest"]})
        self.assertIn("Signed off by Ann", self.ask("GET", "/p/H/report")[1])


    def test_one_of_two_rows_with_the_same_tag_can_be_kept(self):
        self.ready([["A", "Pump", "", "", ""], ["A", "Bed", "", "", ""]])
        self.load()
        page = self.ask("GET", "/p/H/held")[1]
        self.assertEqual(page.count("type=checkbox name=row"), 2)
        self.assertIn("differ in Name", page)
        both = {"entity": "equipment", "field": "asset_tag", "row": [2, 3], "action": "set", "value": "Z", "reason": "r"}
        self.assertIn("its%20own%20ID", self.ask("POST", "/p/H/held/decide", both)[2]["Location"])
        self.ask("POST", "/p/H/held/decide", {**both, "row": [3], "action": "skip", "value": ""})
        self.load()
        self.assertEqual(self.stored()["A"]["description"], "Pump")
        self.assertIn("Take back", self.ask("GET", "/p/H/held")[1])
        self.ask("POST", "/p/H/held/undo", {"id": self.d.decisions("H")[0]["id"]})
        self.assertEqual(self.d.decisions("H"), [])

    def test_odd_requests_get_an_answer(self):
        self.ready([["A", "Pump", "", "", ""]])
        for path in ("/", "/p/H", "/p/H/map", "/p/Nope/load", "/p/H/held/undo"):
            self.assertIn(self.ask("POST", path, {"x": "1"})[0], (303, 404), path)
        for path in ("/p/H/map/nope", "/p/Nope", "/x"):
            self.assertEqual(self.ask("GET", path)[0], 404, path)

    def send(self, path, change=None, find=None):
        """In the sample project, open a page, change some answers in one of its forms and send it."""
        action, fields = next((a, f) for a, f in Forms(self.ask("GET", self.base + path)[1]).all if find is None or find(f))
        unknown = set(change or {}) - set(fields) - {"do", "row"}
        self.assertFalse(unknown, "the page has no such question")
        return self.ask("POST", action, {**fields, **(change or {})})[2]["Location"]

    def load_and_wait(self):
        self.ask("POST", self.base + "/load", {})
        for _ in range(400):
            if not self.d._one("SELECT 1 FROM jobs WHERE state!='done'"):
                return
            time.sleep(0.05)
        self.fail("load never finished")

    def test_the_five_minute_test_page_gives_the_result_it_promises(self):
        prepare_trial(self.d.folder)
        page = (ROOT / "FIVE_MINUTE_TEST.md").read_text(encoding="utf-8")
        self.assertIn("Install date", self.ask("GET", self.base + "/map/equipment")[1])
        pick = {"col:install_date": "In-Svc Dt", "val:status:loaner": "active", "do": "approve"}
        self.assertNotEqual(self.send("/map/equipment", pick), self.base, "the first approval should ask for another look")
        self.assertEqual(self.send("/map/equipment", {"do": "approve"}), self.base)
        self.assertEqual(self.send("/map/work_orders", {"do": "approve"}), self.base)
        self.load_and_wait()
        held = self.d.problems(TRIAL)
        self.assertIn(f"{len({(x['entity'], x['row_no']) for x in held})} rows held", page)
        self.assertEqual([x["raw"] for x in held if x["code"] == "no_match" and not x["hint"]], ["000044", "000045", "000049"])
        shown = self.ask("GET", self.base + "/held")[1]
        self.assertLess(shown.index("Closest match"), shown.index("<code>000044</code>"), "the five to answer come first")

        def answer(entity, field, row, **change):
            def find(f):
                return (f.get("entity"), f.get("field")) == (entity, field) and f.get("row", str(row)) == str(row)
            where = self.send("/held", {"reason": "Customer confirmed", "row": [row], **change}, find)
            self.assertIn("saved", where)
        answer("equipment", "asset_tag", 11)
        answer("equipment", "purchase_cost", 6, value="$48,000")
        answer("equipment", "install_date", 5, value="2015-06-10")
        answer("work_orders", "opened_at", 9, value="2026-02-28")
        answer("work_orders", "asset_tag", 8)
        self.load_and_wait()
        self.assertEqual(self.d.problems(TRIAL), [])
        report = self.ask("GET", self.base + "/report")[1]
        for text in ("Ready to go live", "$375,625.00", "$3,825.60"):
            self.assertIn(text, page)
            self.assertIn(text, report)
        self.assertIn("12 rows = 11 loaded + 0 merged + 0 held + 1 skipped", report)
        self.assertIn("12 rows, 11 loaded and 1 skipped", page)
        self.assertIn("12 rows = 12 loaded + 0 merged + 0 held + 0 skipped", report)

    def test_the_sample_needs_nothing_installed(self):
        code = "import sys; sys.modules['openpyxl'] = None; from desk.__main__ import prepare_trial; prepare_trial(sys.argv[1])"
        r = subprocess.run([sys.executable, "-c", code, str(self.dir / "bare")], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)


class CommandLine(Base):
    def run_cli(self, *a):
        with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
            code = main(["--data", str(self.d.folder), *a])
        return code, out.getvalue() or err.getvalue()

    def test_agent_can_prepare_but_not_approve(self):
        write(self.dir / "e.csv", EQ, [["A", "Pump", "2020-01-02", "5", "Active"]])
        self.assertEqual(self.run_cli("create", "H")[0], 0)
        self.assertEqual(json.loads(self.run_cli("add", "H", "equipment", str(self.dir / "e.csv"))[1]), {"rows": 1})
        self.assertEqual(json.loads(self.run_cli("suggest", "H", "equipment")[1])["columns"]["asset_tag"], "Tag")
        r = subprocess.run([sys.executable, "-m", "desk", "--data", str(self.d.folder), "load", "H"], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)
        self.assertIn("isn't approved", r.stderr)
        self.assertNotIn("approve ", subprocess.run([sys.executable, "-m", "desk", "--help"], cwd=ROOT, capture_output=True, text=True).stdout.split("positional")[1])


class LeftOver(unittest.TestCase):
    def practise(self, folder_context):
        app = mock.Mock(link="http://127.0.0.1:1/")
        app.server.serve_forever.side_effect = KeyboardInterrupt
        out = StringIO()
        with mock.patch("desk.web.App", return_value=app), mock.patch("tempfile.TemporaryDirectory", folder_context), \
                mock.patch.dict(os.environ), redirect_stdout(out):
            try_it(browser=False)
        return out.getvalue()

    def test_a_trial_folder_that_could_not_be_deleted_is_named(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            said = self.practise(lambda **_: nullcontext(folder))
        self.assertIn(folder, said)
        self.assertIn("You can delete it", said)

    def test_a_trial_that_cleaned_up_says_nothing_more(self):
        self.assertNotIn("You can delete it", self.practise(tempfile.TemporaryDirectory))


class OutsideReviewFixes(Base):
    def test_excel_currency_percent_and_scaled_formats_are_not_stripped(self):
        import openpyxl
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(["Asset Tag", "Purchase Cost", "PM Interval"])
        ws.append(["EQ-1", 1234.56, 0.5])
        ws.append(["EQ-2", 5000, 12])
        ws["B2"].number_format = "€#,##0.00"
        ws["C2"].number_format = "0%"
        ws["B3"].number_format = '#,##0,"K"'
        p = self.dir / "fmt.xlsx"
        wb.save(p)
        d = self.d
        d.create(BOT, "F", as_of="2026-12-18")
        d.add_file(BOT, "F", "equipment", p)
        m = d.edit(BOT, "F", "equipment", {"asset_tag": "Asset Tag", "purchase_cost": "Purchase Cost", "pm_interval_months": "PM Interval"})
        d.approve(ANN, "F", "equipment", m["digest"])
        d.start_load(BOT, "F")
        worker.work(d.folder)
        codes = {(x["row_no"], x["field"]): x["code"] for x in d.problems("F")}
        self.assertEqual(codes[(2, "purchase_cost")], "bad_amount")
        self.assertEqual(codes[(2, "pm_interval_months")], "bad_number")
        self.assertEqual(codes[(3, "purchase_cost")], "bad_amount")
        self.assertEqual(d.target.records(1, "equipment"), [])

    def test_merged_header_and_hidden_excel_rows_are_refused(self):
        import openpyxl

        from desk.readers import BadFile, read_file
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(["Asset Tag", "Site", "Description"])
        ws.append(["EQ-1", "North", "Pump 1"])
        ws.append(["EQ-2", None, "Pump 2"])
        ws.merge_cells("B1:B3")
        p1 = self.dir / "merge_hdr.xlsx"
        wb.save(p1)
        with self.assertRaisesRegex(BadFile, "merged"):
            read_file(p1)

        wb2 = openpyxl.Workbook()
        ws2 = wb2.active
        ws2.append(["Asset Tag", "Description"])
        ws2.append(["EQ-1", "Active"])
        ws2.append(["EQ-2", "Hidden"])
        ws2.row_dimensions[3].hidden = True
        p2 = self.dir / "hidden.xlsx"
        wb2.save(p2)
        with self.assertRaisesRegex(BadFile, "hidden"):
            read_file(p2)

    def test_millions_mixed_currency_and_embedded_ref_errors_are_held(self):
        d = self.d
        d.create(BOT, "U", as_of="2026-12-18")
        p = write(self.dir / "u.csv",
                  ["Asset Tag", "Purchase Cost (Millions)", "Description"],
                  [["EQ-1", "2.5", "Pump 1 (#REF!)"]])
        d.add_file(BOT, "U", "equipment", p)
        m = d.edit(BOT, "U", "equipment", {"asset_tag": "Asset Tag", "purchase_cost": "Purchase Cost (Millions)", "description": "Description"})
        d.approve(ANN, "U", "equipment", m["digest"])
        d.start_load(BOT, "U")
        worker.work(d.folder)
        codes = {(x["row_no"], x["field"]): x["code"] for x in d.problems("U")}
        self.assertEqual(codes[(2, "purchase_cost")], "unclear_unit")
        self.assertEqual(codes[(2, "description")], "broken_cell")

        d.create(BOT, "U2", as_of="2026-12-18")
        p2 = write(self.dir / "u2.csv", ["Asset Tag", "Purchase Cost (USD/CAD)"], [["EQ-1", "500"]])
        d.add_file(BOT, "U2", "equipment", p2)
        m2 = d.edit(BOT, "U2", "equipment", {"asset_tag": "Asset Tag", "purchase_cost": "Purchase Cost (USD/CAD)"})
        d.approve(ANN, "U2", "equipment", m2["digest"])
        d.start_load(BOT, "U2")
        worker.work(d.folder)
        codes2 = {(x["row_no"], x["field"]): x["code"] for x in d.problems("U2")}
        self.assertEqual(codes2[(2, "purchase_cost")], "unclear_unit")


if __name__ == "__main__":
    unittest.main()
