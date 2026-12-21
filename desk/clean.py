"""Turn one raw cell into a typed value, or say why it can't be done.

Rule for the whole file: never guess. A value is converted by a stated rule,
treated as blank because it is a known blank marker, or returned as a Problem.
"""
import html
import re
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

BLANK = {"", "n/a", "na", "none", "null", "nan", "nat", "-", "--", "unknown", "unk", "tbd", "?"}
MONTHS = {m: i + 1 for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split())}
# "bi-annual" is left out on purpose: people use it for both 6 and 24 months.
INTERVALS = {"weekly": None, "monthly": 1, "quarterly": 3, "semi-annual": 6, "semiannual": 6,
             "semi-annually": 6, "annual": 12, "annually": 12, "yearly": 12, "biennial": 24}
# What Excel shows when a formula failed, or when text was saved in the wrong encoding.
BROKEN = re.compile(r".*#(ref|n/a|name|value|div/0|num|null|spill|calc)[!?].*|#(ref|n/a|name|value|div/0|num|null|spill|calc)[!?]?|#{3,}|.*(\ufffd|[\u00c2\u00c3][\u0080-\u00bf]|\u00e2\u20ac).*|=.+", re.I)
DITTO = {'"', "''", "\u3003", "ditto", "same", "same as above"}
FOOTER = re.compile(r"((grand|sub|report)[ -]?)?totals?\b.*|\(?\d+ (rows?|records?|items?)\b.*|(row|record) count\b.*|end of (report|file|list).*|page \d+.*", re.I)
# Old systems write these when the date was never filled in.
PLACEHOLDERS = {date(1899, 12, 30), date(1899, 12, 31), date(1900, 1, 1), date(1901, 1, 1), date(1970, 1, 1)}


class Problem(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


def squash(raw):
    return re.sub(r"[\s\u00a0\u200b\ufeff]+", " ", "" if raw is None else str(raw)).strip()


def unwrap(text):
    """Undo two ways of writing the same text: ="0012" and '0012 (both keep zeros in Excel), and web codes such as &amp;."""
    m = re.fullmatch(r'="([^"]*)"|\'(\d[\w-]*)', text)
    return squash(html.unescape(m[1] or m[2] or "" if m else text))


def is_blank(raw):
    return squash(raw).casefold() in BLANK


def clean_id(text):
    if re.fullmatch(r"\d(\.\d+)?[eE]\+?\d+", text):
        raise Problem("damaged_id", f"'{text}' was shortened by a spreadsheet, so the real digits are lost")
    if FOOTER.fullmatch(text):
        raise Problem("footer_row", f"'{text}' looks like a total or a note, not an ID")
    if re.fullmatch(r"\d+\.0", text):
        text = text[:-2]
    return text.upper()


CLOCK = r"(?:[ T]\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?: ?[AaPp]\.?[Mm]\.?)?(?: ?(?:Z|UTC|[+-]\d{2}:?\d{2}))?)?"


def date_parts(text):
    """(a, b, year) for numeric dates whose order has to be decided, else None."""
    m = re.fullmatch(r"(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{4}|\d{2})" + CLOCK, text)
    return tuple(map(int, m.groups())) if m else None


def is_serial(text):
    return bool(re.fullmatch(r"\d{5}(\.\d+)?", text)) and 20000 <= float(text) <= 60000


def _year(y, as_of):
    if y >= 100:
        return y
    full = 2000 + y if 2000 + y <= as_of.year + 1 else 1900 + y
    if full < as_of.year - 60:
        raise Problem("ambiguous_date", f"the year '{y:02d}' could be {full} or {full + 100}")
    return full


def clean_date(text, rule, as_of):
    rule = rule or {}

    def stored(d):
        if rule.get("swapped") and d.day <= 12 and d.day != d.month:
            raise Problem("swapped_date", f"{d} may have its day and month switched, because a spreadsheet converted only part of this column")
        return d
    try:
        m = re.fullmatch(r"(\d{4})([-/.])(\d{1,2})\2(\d{1,2})" + CLOCK, text)
        if m:
            return stored(date(int(m[1]), int(m[3]), int(m[4])))
        m = re.fullmatch(r"((?:19|20)\d\d)(\d\d)(\d\d)", text)
        if m:
            return stored(date(*map(int, m.groups())))
        m = re.fullmatch(r"(\d{1,2})[ \-]([A-Za-z]{3})[a-z]*\.?[ \-,]+(\d{4}|\d{2})", text)
        if m and m[2].lower() in MONTHS:
            return date(_year(int(m[3]), as_of), MONTHS[m[2].lower()], int(m[1]))
        m = re.fullmatch(r"([A-Za-z]{3})[a-z]*\.? +(\d{1,2}),? +(\d{4})" + CLOCK, text)
        if m and m[1].lower() in MONTHS:
            return date(int(m[3]), MONTHS[m[1].lower()], int(m[2]))
        parts = date_parts(text)
        if parts:
            a, b, y = parts
            y = _year(y, as_of)
            order = rule.get("order")
            if order == "hold":
                if a <= 12 and b <= 12 and a != b:
                    raise Problem("ambiguous_date", f"'{text}' could be month first or day first")
                order = "dmy" if a > 12 else "mdy"
            if order not in ("mdy", "dmy"):
                raise Problem("ambiguous_date", f"no day/month order was chosen for '{text}'")
            return date(y, a, b) if order == "mdy" else date(y, b, a)
        if is_serial(text):
            if rule.get("excel_serial"):
                return stored(date(1899, 12, 30) + timedelta(days=int(float(text))))
            raise Problem("bad_date", f"'{text}' looks like a spreadsheet day number, which wasn't approved for this column")
    except ValueError:
        raise Problem("bad_date", f"'{text}' isn't a real calendar date") from None
    if re.fullmatch(r"\d{4}|[A-Za-z]+\.? \d{4}|\d{1,2}/\d{4}", text):
        raise Problem("partial_date", f"'{text}' has no day, so it isn't a full date")
    raise Problem("bad_date", f"'{text}' isn't a date this tool can read")


def clean_money(text):
    t = re.sub(r"(?i)^\s*(us)?\$\s*|\s*usd\s*$", "", text).strip()
    if not re.fullmatch(r"\d+(\.\d+)?|\d{1,3}(,\d{3})+(\.\d+)?", t):
        raise Problem("bad_amount", f"'{text}' isn't a clear dollar amount")
    n = Decimal(t.replace(",", ""))
    cents = n.quantize(Decimal("0.01"))
    if abs(n - cents) > Decimal("0.000001"):  # allow 19.989999999999998, but 1.234 may mean 1,234
        raise Problem("bad_amount", f"'{text}' has more than two decimal places, so it may not be dollars and cents")
    return cents


def clean_number(text):
    t = re.sub(r"(?i)\s*(hours|hour|hrs|hr|h)\.?$", "", text)
    if "," in t and not re.fullmatch(r"\d{1,3}(,\d{3})+(\.\d+)?", t):
        raise Problem("bad_number", f"'{text}' has a comma in an unusual place")
    try:
        n = Decimal(t.replace(",", ""))
    except InvalidOperation:
        n = None
    if n is None or not n.is_finite():
        raise Problem("bad_number", f"'{text}' isn't a number")
    return n


def clean_int(text):
    word = text.casefold()
    if INTERVALS.get(word):
        return INTERVALS[word]
    m = re.fullmatch(r"(\d+)(\.0+)?\s*(months|month|mos|mo)?\.?", word)
    if m:
        return int(m[1])
    m = re.fullmatch(r"(\d+)\s*(years|year|yrs|yr)\.?", word)
    if m:
        return int(m[1]) * 12
    raise Problem("bad_number", f"'{text}' isn't a clear number of months")


def clean(raw, spec, as_of, date_rule=None, value_map=None):
    """Return a JSON-safe value, or None for blank. Raise Problem otherwise."""
    text = unwrap(squash(raw))
    if is_blank(text):
        return None
    if BROKEN.fullmatch(text):
        raise Problem("broken_cell", f"'{text}' is a formula, a spreadsheet error or damaged text, so the real value is lost")
    kind = spec["type"]
    if kind in ("text", "id"):
        if text.casefold() in DITTO:
            raise Problem("ditto", f"'{text}' seems to mean the same as the row above")
        if re.fullmatch(r"\d{4}-\d\d-\d\d 00:00:00", text):
            raise Problem("broken_cell", f"a spreadsheet turned this into the date {text[:10]}, so the original text is lost")
    if kind == "text":
        return text
    if kind == "id":
        return clean_id(text)
    if kind == "enum":
        hit = (value_map or {}).get(squash(raw).casefold())  # people chose a meaning for the word as it was written
        if hit is None:
            raise Problem("unknown_value", f"'{text}' isn't matched to one of: {', '.join(spec['values'])}")
        return hit
    if kind == "date":
        d = clean_date(text, date_rule, as_of)
        if spec.get("not_future") and d > as_of:
            raise Problem("future_date", f"{d} is after {as_of}")
        if d in PLACEHOLDERS and not (date_rule or {}).get("confirmed"):
            raise Problem("placeholder_date", f"{d} is what many systems store when nobody entered a date")
        if d.year < 1900:
            raise Problem("bad_date", f"{d} is too old to be right")
        return d.isoformat()
    n = {"money": clean_money, "number": clean_number, "int": clean_int}[kind](text)
    if "min" in spec and n < spec["min"] or "max" in spec and n > spec["max"]:
        raise Problem("out_of_range", f"{n} is outside {spec.get('min')} to {spec.get('max')}")
    return n if kind == "int" else str(n)


def infer_date_rule(values):
    """Read a whole column and decide how its dates are written.

    order is mdy or dmy only when the column proves it. If both orders appear,
    unclear dates are held. If nothing proves either, order is None and a person
    has to choose before the mapping can be approved.

    swapped is a known spreadsheet trap: opening 3/4/2024 under the wrong country
    setting turns it into a real date with day and month switched, while 25/12/2023
    stays as text. The sign is typed dates that all have a part over 12 beside
    stored dates that never have a day over 12.
    """
    first = second = unclear = serial = 0
    stored, late = 0, 0
    for v in map(squash, values):
        p = date_parts(v)
        m = re.fullmatch(r"\d{4}-\d{1,2}-(\d{1,2})" + CLOCK, v)
        if m or is_serial(v):
            stored += 1
            late += (int(m[1]) if m else (date(1899, 12, 30) + timedelta(days=int(float(v)))).day) > 12
        if p:
            first += p[0] > 12
            second += p[1] > 12
            unclear += p[0] <= 12 and p[1] <= 12 and p[0] != p[1]
        serial += is_serial(v)
    if first and second:
        order, why = "hold", f"{first} dates are day first and {second} are month first, so unclear ones are held"
    elif first:
        order, why = "dmy", f"{first} dates can only be day first"
    elif second:
        order, why = "mdy", f"{second} dates can only be month first"
    elif unclear:
        order, why = None, f"{unclear} dates could be read either way and nothing in the column settles it"
    else:
        order, why = "mdy", "no dates depend on day or month order"
    swapped = bool((first or second) and not unclear and stored >= 3 and not late)
    if swapped:
        why += f"; {stored} stored dates all fall on day 1 to 12, so day and month may be switched and those are held"
    return {"order": order, "swapped": swapped, "excel_serial": bool(serial), "why": why + (f"; {serial} spreadsheet day numbers" if serial else "")}
