"""Read a customer's CSV or Excel file, or refuse it when cells would be lost or misread."""
import csv
import io
import re
import zipfile
from collections import Counter
from pathlib import Path

MAX_BYTES = 50_000_000
MAX_UNZIPPED = 600_000_000


class BadFile(Exception):
    pass


def _filled(row):
    return sum(bool(str(c).strip()) for c in row)


def _find_header(rows):
    """Skip title lines: the header is the first row about as wide as a typical row.

    One overlong row can't pass for the header, because the typical width decides.
    If the guess is still too narrow, read_file refuses the first row that doesn't fit.
    """
    widths = [_filled(r) for r in rows[:50]]
    usual = Counter(w for w in widths if w).most_common(1)
    need = max(2, usual[0][0] * 0.8) if usual else 2
    for i, w in enumerate(widths):
        if w >= need:
            return i
    raise BadFile("no table found in the first 50 rows")


def _shown(cell):
    """The text a person sees in Excel. A tag stored as 7 but shown as 00007 is 00007."""
    v = cell.value
    if v is None:
        return ""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return str(v)
    if abs(v) >= 1e15:  # Excel keeps 15 digits, so the rest of a longer number is already gone
        return f"{v:.6g}"
    fmt = re.sub(r"\\(.)", r'"\1"', (cell.number_format or "").split(";")[0])
    clean_fmt = re.sub(r"\[[^\]]*\]|_.", "", fmt)
    if "%" in clean_fmt:
        return f"{v * 100:.15g}%"
    for sym in ("€", "£", "¥"):
        if sym in clean_fmt:
            return f"{sym}{v:.15g}"
    if re.search(r"[0#],(?![0#])", clean_fmt):
        return f"{v:.15g} (scaled format)"
    if v >= 0 and v == int(v) and re.fullmatch(r'(?:"[^"]*"|0|-)+', fmt) and fmt.count("0") > 1:
        parts = re.findall(r'"[^"]*"|0|-', fmt)
        digits, out = list(str(int(v))), []
        for n, p in reversed(list(enumerate(parts))):
            if p != "0":
                out.append(p.strip('"'))
            elif "0" not in parts[:n]:
                out.append("".join(digits) or "0")
            else:
                out.append(digits.pop() if digits else "0")
        return "".join(reversed(out))
    return str(v) if isinstance(v, int) else f"{v:.15g}"


def _read_excel(path):
    from openpyxl import load_workbook
    with zipfile.ZipFile(path) as z:
        if sum(i.file_size for i in z.infolist()) > MAX_UNZIPPED:
            raise BadFile("the workbook is too large once unpacked")
    book, formulas = load_workbook(path, data_only=True), load_workbook(path)
    try:
        full = [s for s in book.worksheets if any(c is not None for r in s.iter_rows(values_only=True) for c in r)]
        if len(full) > 1:
            raise BadFile(f"the workbook has {len(full)} sheets with data ({', '.join(s.title for s in full)}); save the one to load as its own file")
        if not full:
            raise BadFile("the workbook is empty")
        sheet = full[0]
        for row in formulas[sheet.title].iter_rows():
            for c in row:
                # A formula that gave empty text is fine. One with no saved answer would look like a blank cell.
                if c.data_type == "f" and sheet[c.coordinate].value is None and sheet[c.coordinate].data_type == "n":
                    raise BadFile(f"cell {c.coordinate} is a formula with no saved result; open the file in Excel, save it and try again")
        hidden = [r for r, dim in sheet.row_dimensions.items() if dim.hidden]
        rows = [[_shown(c) for c in r] for r in sheet.iter_rows()]
        merged = [(m.min_row, m.max_row, m.coord) for m in sheet.merged_cells.ranges]
        return rows, merged, hidden
    finally:
        book.close()
        formulas.close()


def _pick_delimiter(text):
    """The right one splits the most lines into the same number of cells."""
    best = (0, 0, ",")
    head = "\n".join(text.splitlines()[:50])
    for d in ",;\t|":
        widths = Counter(len(r) for r in csv.reader(io.StringIO(head, newline=""), delimiter=d) if len(r) > 1)
        if widths:
            width, lines = max(widths.items(), key=lambda t: (t[1], t[0]))
            best = max(best, (lines, width, d))
    return best[2]


def _read_text(path):
    blob = path.read_bytes()
    for enc in (("utf-16",) if blob[:2] in (b"\xff\xfe", b"\xfe\xff") else ("utf-8-sig", "cp1252")):
        try:
            text = blob.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise BadFile("text encoding isn't UTF-8, UTF-16 or Windows-1252")
    if "\0" in text:
        raise BadFile("this doesn't look like a text file")
    return list(csv.reader(io.StringIO(text, newline=""), delimiter=_pick_delimiter(text), strict=True))


def read_file(path):
    """Return (column names, [(row number, {column: text})], lines found above the column names)."""
    path, merged, hidden = Path(path), [], []
    if path.stat().st_size > MAX_BYTES:
        raise BadFile("file is larger than 50 MB")
    kind = path.suffix.lower()
    if kind not in (".xlsx", ".csv", ".txt", ".tsv"):
        raise BadFile("only .csv, .tsv, .txt and .xlsx files are supported")
    try:
        if kind == ".xlsx":
            rows, merged, hidden = _read_excel(path)
        else:
            rows = _read_text(path)
    except (BadFile, OSError):
        raise
    except csv.Error as e:
        raise BadFile(f"the quotes in this file don't line up ({e})") from None
    except Exception as e:  # a damaged workbook can fail in many ways inside openpyxl
        raise BadFile(f"the workbook can't be read ({type(e).__name__})") from None
    h = _find_header(rows)
    header = [" ".join(str(c).split()) for c in rows[h]]
    while header and not header[-1]:
        header.pop()
    for i, name in enumerate(header):
        if not name:
            header[i] = f"(column {i + 1})"
    if len(set(header)) != len(header):
        dupes = sorted({n for n in header if header.count(n) > 1})
        raise BadFile(f"two columns share a name: {', '.join(dupes)}")
    for _, last, where in merged:
        if last >= h + 1:
            raise BadFile(f"cells {where} are merged, so it isn't clear which rows the value belongs to; unmerge them and fill the value in")
    hidden_data = [r for r in sorted(hidden) if r > h + 1 and r <= len(rows) and _filled(rows[r - 1])]
    if hidden_data:
        sample = ", ".join(map(str, hidden_data[:5]))
        raise BadFile(f"rows {sample} are hidden in Excel; unhide or remove hidden rows before loading so nothing is loaded by mistake")
    out = []
    for n, r in enumerate(rows[h + 1:], start=h + 2):
        if not _filled(r):
            continue
        if _filled(r[len(header):]):
            raise BadFile(f"row {n} has more cells than the header")
        if kind != ".xlsx" and len(r) < len(header):
            raise BadFile(f"row {n} has {len(r)} cells but the header has {len(header)}; look for a line break inside a cell, or a note at the end of the file")
        out.append((n, dict(zip(header, list(r) + [""] * (len(header) - len(r)), strict=False))))
    return header, out, [" ".join(" ".join(map(str, r)).split()) for r in rows[:h] if _filled(r)]


def read_table(path):
    return read_file(path)[:2]
