"""Make three fictional hospitals' messy exports, plus the truth for every row.

usage: python -m evals.make_hospital <out folder> [equipment rows] [work order rows]

Each clean record is made first, then written the way that hospital's old system
would export it, then some rows are damaged on purpose. truth.json says what
should happen to each source row: load with these exact values, hold, or merge.
"""
import csv
import json
import random
import sys
from datetime import date, timedelta
from pathlib import Path

AS_OF = date(2026, 12, 1)
KINDS = [("Infusion Pump", "Baxter", "Sigma Spectrum"), ("Patient Monitor", "Philips", "IntelliVue MX450"), ("Defibrillator", "Zoll", "R Series"),
         ("Ventilator", "Draeger", "Evita V500"), ("Air Handler", "Trane", "CSAA"), ("Boiler", "Cleaver-Brooks", "CBEX-2W"),
         ("Autoclave", "Steris", "AMSCO 400"), ("Emergency Generator", "Caterpillar", "C32"), ("Fire Door", "Ceco", "Colorstyle"), ("Bed", "Hillrom", "Centrella")]
DEPTS = ["ICU", "Emergency", "Surgery", "Radiology", "Facilities", "Labor & Delivery", "Pharmacy"]
PROBLEMS = ["Annual PM", "Battery won't hold charge", "Alarm sounding", "Leaking at valve", "Display cracked", "Door won't latch", "Filter change"]
E = ["asset_tag", "description", "category", "manufacturer", "model", "serial_number", "department", "site", "room", "install_date",
     "purchase_cost", "pm_interval_months", "last_pm_date", "status"]
W = ["wo_number", "asset_tag", "description", "work_type", "priority", "status", "opened_at", "completed_at", "technician", "labor_hours", "total_cost", "site"]

HOSPITALS = {
    "blue_ridge": dict(
        tag=lambda i: f"{i + 41:06d}", dates="mdy", ext="csv", enc="cp1252", delim=",",
        eq=["Tag #", "Equip Desc", "Device Category", "Mfr", "Model No.", "S/N", "Owning Dept", "Bldg", "Rm", "In-Svc Dt", "Acq Cost", "PM Freq", "Last PM", "Stat"],
        wo=["WO#", "Tag #", "Problem Reported", "Type", "Pri", "WO Stat", "Dt Opened", "Dt Closed", "Tech", "Lbr Hrs", "Total $", "Bldg"],
        status={"active": ["Active", "In Use", "active "], "out_of_service": ["OOS", "Down"], "retired": ["Retired", "Disposed"]},
        work={"repair": ["CM", "Repair"], "preventive": ["PM"], "inspection": ["Inspection"], "other": ["Misc"]}),
    "st_brennan": dict(  # two old systems merged into one export, so both date orders appear
        tag=lambda i: f"SB-{i + 1001}", dates="mixed", ext="csv", enc="utf-8", delim=";",
        eq=["AssetNumber", "AssetName", "AssetClass", "Make", "Model", "SerialNo", "CostCenterName", "Facility", "Location_Detail", "DateInstalled", "PurchasePrice", "PMInterval", "LastServiced", "AssetStatus"],
        wo=["TicketID", "AssetNumber", "RequestDetails", "JobType", "Urgency", "State", "RequestedOn", "CompletedOn", "AssignedTech", "HoursWorked", "TicketCost", "Facility"],
        status={"active": ["OPERATIONAL", "In Service"], "out_of_service": ["OUT OF SERVICE", "Awaiting Parts"], "retired": ["DECOMMISSIONED", "Surplus"]},
        work={"repair": ["CORRECTIVE MAINTENANCE"], "preventive": ["PREVENTATIVE MAINTENANCE", "Scheduled"], "inspection": ["SAFETY INSPECTION"], "other": ["PROJECT"]}),
    "harbor_point": dict(  # Excel export with a title block and spreadsheet day numbers
        tag=lambda i: f"HP{i % 7}-{i + 300:05d}", dates="serial", ext="xlsx", enc=None, delim=None,
        eq=["Control Number", "Item", "Type", "Manufacturer", "Model", "Serial", "Department", "Campus", "Room", "Installed", "Original Cost", "Maintenance Interval", "Last Maintenance", "Condition"],
        wo=["Job Number", "Control Number", "Complaint", "Maintenance Type", "Severity", "Status", "Reported", "Finished", "Mechanic", "Hours", "Amount", "Campus"],
        status={"active": ["active", "Deployed"], "out_of_service": ["broken"], "retired": ["salvaged", "retired"]},
        work={"repair": ["repair", "breakdown"], "preventive": ["scheduled"], "inspection": ["inspection"], "other": ["other"]}),
}
PRI = {"emergency": ["Emergency", "STAT"], "high": ["High", "Urgent"], "normal": ["Routine", "Normal"], "low": ["Low"]}
WSTAT = {"open": ["Open", "New"], "in_progress": ["In Progress", "WIP"], "completed": ["Closed", "Completed"], "cancelled": ["Cancelled", "Void"]}


class Writer:
    def __init__(self, r, h):
        self.r, self.h = r, h

    def day(self, iso):
        """Return (text, could a careful reader tell what day it is?)"""
        if iso is None:
            return self.r.choice(["", "", "N/A"]), True
        d = date.fromisoformat(iso)
        if self.h["dates"] == "serial":
            return str((d - date(1899, 12, 30)).days), True
        if self.h["dates"] == "mdy":
            return self.r.choice([f"{d.month}/{d.day}/{d.year}", f"{d:%m/%d/%Y}", f"{d:%m/%d/%y}"]), True
        text = self.r.choice([f"{d:%m/%d/%Y}", f"{d:%d/%m/%Y}", f"{d:%d-%b-%Y}"])
        return text, not text[2:3] == "/" or d.day > 12 or d.day == d.month

    def money(self, v):
        if v is None:
            return ""
        return self.r.choice([v, f"${float(v):,.2f}", f"{float(v):,.2f} "])

    def text(self, v):
        if v is None:
            return self.r.choice(["", "N/A", "-"])
        return self.r.choice([v, v, f" {v}", f"{v}  ", v.replace(" ", "\u00a0", 1)])


def make(name, n_eq, n_wo, seed):
    r, h = random.Random(seed), HOSPITALS[name]
    w = Writer(r, h)

    def some_day(a, b):
        return a + timedelta(days=r.randrange((b - a).days + 1))

    def maybe(v, p=0.9):
        return v if r.random() < p else None
    eq = []
    for i in range(n_eq):
        kind, make_, model = r.choice(KINDS)
        inst = some_day(date(1998, 1, 1), date(2026, 6, 1))
        eq.append(dict(asset_tag=h["tag"](i), description=f"{kind} {r.choice('ABCDEFGH')}{r.randrange(1, 40)}", category=kind, manufacturer=make_, model=model,
                       serial_number=maybe(f"{make_[:2].upper()}{r.randrange(10**6, 10**7)}"), department=r.choice(DEPTS), site=r.choice(["Main", "East Tower", "Annex"]),
                       room=maybe(f"{r.randrange(1, 6)}{r.randrange(10, 60)}"), install_date=inst.isoformat(), purchase_cost=maybe(f"{r.randrange(20000, 9000000) / 100:.2f}"),
                       pm_interval_months=r.choice([3, 6, 12, 24, None]), last_pm_date=maybe(some_day(max(inst, date(2024, 1, 1)), AS_OF).isoformat(), 0.8),
                       status=r.choices(["active", "out_of_service", "retired"], [88, 5, 7])[0]))
    tags, wo = [e["asset_tag"] for e in eq], []
    for i in range(n_wo):
        op = some_day(date(2023, 1, 1), AS_OF)
        st = r.choices(["open", "in_progress", "completed", "cancelled"], [8, 7, 80, 5])[0]
        fin = min(op + timedelta(days=r.randrange(0, 45)), AS_OF).isoformat() if st == "completed" else None
        wo.append(dict(wo_number=f"{name[:2].upper()}{200000 + i}", asset_tag=r.choice(tags), description=r.choice(PROBLEMS), work_type=r.choice(list(h["work"])),
                       priority=r.choice(list(PRI)), status=st, opened_at=op.isoformat(), completed_at=fin, technician=maybe(f"Tech {r.randrange(1, 15)}"),
                       labor_hours=f"{r.randrange(1, 60) / 4:g}" if fin else None, total_cost=maybe(f"{r.randrange(1000, 400000) / 100:.2f}") if fin else None,
                       site=r.choice(["Main", "East Tower", "Annex"])))

    def render(rec, names, kinds):
        cells, clear = {}, True
        for f, col in names.items():
            v = rec[f]
            if f.endswith("_date") or f.endswith("_at"):
                cells[col], ok = w.day(v)
                clear &= ok
            elif f in ("purchase_cost", "total_cost"):
                cells[col] = w.money(v)
            elif f == "pm_interval_months":
                cells[col] = "" if v is None else r.choice([str(v), f"{v} months"] + {3: ["Quarterly"], 12: ["Annual"], 6: ["Semi-Annual"]}.get(v, []))
            elif f in kinds:
                cells[col] = r.choice(kinds[f][v])
            elif f == "asset_tag":
                cells[col] = r.choice([v, v, v.lower(), f" {v}"])
            elif f in ("labor_hours", "wo_number"):
                cells[col] = v or ""
            else:
                cells[col] = w.text(v)
        return cells, clear

    ecol, wcol = dict(zip(E, h["eq"], strict=True)), dict(zip(W, h["wo"], strict=True))
    erows, wrows, held_tags = [], [], set()

    def put(rows, cells, expect, why, values=None):
        rows.append(dict(cells=cells, expect=expect, why=why, values=values))
    faults = r.sample(range(n_eq), n_eq // 10)
    faultpos = {i: n % 9 for n, i in enumerate(faults)}
    for i, e in enumerate(eq):
        cells, clear = render(e, ecol, {"status": h["status"]})
        k = faultpos.get(i)
        why = None
        if k == 0:
            cells[ecol["asset_tag"]], why = r.choice(["", "N/A", "TBD"]), "missing tag"
        elif k == 1:
            cells[ecol["install_date"]], why = "2031-03-04", "install date in the future"
        elif k == 2:
            cells[ecol["install_date"]], why = r.choice(["2015", "June 2015", "6/2015"]), "date with no day"
        elif k == 3:
            cells[ecol["serial_number"]], why = "1.20345E+11", "serial number shortened by a spreadsheet"
        elif k == 4:
            cells[ecol["purchase_cost"]], why = r.choice(["1.234,50", "approx 5000", "$5k"]), "unclear amount"
        elif k == 5:
            cells[ecol["status"]], why = r.choice(["Loaner", "See notes"]), "status word nobody defined"
        elif k == 6:
            cells[ecol["pm_interval_months"]], why = "Bi-Annual", "interval that can mean 6 or 24 months"
        if why is None and not clear:
            why = "date that can be read two ways"
        if k == 8 and why is None:
            other = {**cells, ecol["room"]: "9999", ecol["department"]: "Storage"}
            put(erows, cells, "hold", "two different rows with one tag")
            put(erows, other, "hold", "two different rows with one tag")
            held_tags.add(e["asset_tag"])
            continue
        put(erows, cells, "hold" if why else "load", why, None if why else e)
        if why:
            held_tags.add(e["asset_tag"])
        elif k == 7:
            put(erows, dict(cells), "merge", "exact repeat", None)
    faults = r.sample(range(n_wo), n_wo // 12)
    faultpos = {i: n % 7 for n, i in enumerate(faults)}
    for i, o in enumerate(wo):
        cells, clear = render(o, wcol, {"work_type": h["work"], "priority": PRI, "status": WSTAT})
        k, why = faultpos.get(i), None
        if k == 0:
            cells[wcol["asset_tag"]], why = "ZZ-9999", "equipment that isn't in the register"
        elif k == 1 and o["asset_tag"].startswith("0"):
            cells[wcol["asset_tag"]], why = o["asset_tag"].lstrip("0"), "leading zeros lost"
        elif k == 2 and o["completed_at"]:
            cells[wcol["completed_at"]], why = "2019-05-06", "finished before it was opened"
        elif k == 3:
            cells[wcol["priority"]], why = r.choice(["P2", "ASAP?"]), "priority word nobody defined"
        elif k == 4 and o["labor_hours"]:
            cells[wcol["labor_hours"]], why = "-3", "negative hours"
        elif k == 5:
            cells[wcol["opened_at"]], why = "2/30/2025", "date that doesn't exist"
        elif k == 6:
            cells[wcol["opened_at"]], why = "", "no opened date"
        if why is None and not clear:
            why = "date that can be read two ways"
        if why is None and o["asset_tag"] in held_tags:
            why = "its equipment row is held"
        put(wrows, cells, "hold" if why else "load", why, None if why else o)
    r.shuffle(erows)
    return {"equipment": (h["eq"], erows, ecol), "work_orders": (h["wo"], wrows, wcol)}, h


def save(out, name, made, h):
    folder = Path(out) / name
    folder.mkdir(parents=True, exist_ok=True)
    truth = {"as_of": AS_OF.isoformat(), "files": {}}
    for ent, (cols, rows, names) in made.items():
        path, title = folder / f"{ent}.{h['ext']}", 0
        table = [[x["cells"][c] for c in cols] for x in rows]
        if h["ext"] == "xlsx":
            from openpyxl import Workbook
            b = Workbook()
            s = b.active
            s.append([f"Harbor Point Medical Center: {ent}"])
            s.append([])
            title = 2
            for line in [cols] + table:
                s.append(line)
            b.save(path)
        else:
            with open(path, "w", newline="", encoding=h["enc"]) as fh:
                csv.writer(fh, delimiter=h["delim"]).writerows([cols] + table)
        truth["files"][ent] = {"file": path.name, "columns": names,
                               "rows": {str(i + 2 + title): {k: x[k] for k in ("expect", "why", "values")} for i, x in enumerate(rows)}}
    (folder / "truth.json").write_text(json.dumps(truth, indent=1))


if __name__ == "__main__":
    out, ne, nw = sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else 600, int(sys.argv[3]) if len(sys.argv) > 3 else 2400
    for s, nm in enumerate(HOSPITALS):
        made, hh = make(nm, ne, nw, seed=20261218 + s)
        save(out, nm, made, hh)
        print(nm, {k: len(v[1]) for k, v in made.items()})
