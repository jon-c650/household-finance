import calendar
import csv
import io
import re
from collections import Counter
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from hashlib import sha256


CATEGORIES = ("Uncategorized", "Income", "Groceries", "Dining", "Gas & fuel", "Shopping",
              "Housing", "Home improvement", "Utilities", "Transport", "Auto & maintenance",
              "Insurance", "Health", "Personal care", "Kids", "Pets", "Travel", "Education",
              "Entertainment", "Subscriptions", "Gifts & donations", "Taxes",
              "Interest & fees", "Gift received", "Transfer", "Other")
# Categories that are not "spending" in reports.
NON_SPENDING = {"Income", "Transfer", "Gift received"}
KINDS = ("Checking", "Savings", "Money market", "CD", "Investment", "Retirement", "Cash", "Property",
         "Vehicle", "Other asset", "Credit card", "PayPal", "Financing", "Auto loan", "Mortgage", "Other debt")
SAVINGS_KINDS = ("Savings", "Money market", "CD", "Investment", "Retirement")
DEBTS = {"Credit card", "Financing", "Auto loan", "Mortgage", "Other debt"}
INSTITUTIONS = ("Wells Fargo", "Bank of America", "Citi", "Synchrony", "PayPal",
                "Amazon", "Other lender", "Other")
MAX_FILE = 2_000_000


def cents(raw):
    raw = str(raw).strip()
    negative = raw.startswith("(") and raw.endswith(")")
    if negative:
        raw = "-" + raw[1:-1]
    if not re.fullmatch(r"[+-]?\$?(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]{1,2})?|[+-]?\.[0-9]{1,2}", raw):
        raise ValueError("Enter a USD amount with up to two decimal places.")
    value = Decimal(raw.replace("$", "").replace(",", ""))
    if abs(value) > 10_000_000_000:
        raise ValueError("Amount exceeds the supported range.")
    return int(value * 100)


def day(raw):
    raw = raw.strip()
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y"):
        try:
            return datetime.strptime(raw, fmt).date().isoformat()
        except ValueError:
            continue
    raise ValueError("Use YYYY-MM-DD or a US month/day/year date.")


def label(raw, limit=120):
    raw = raw.strip()
    if not raw or len(raw) > limit or any(ord(char) < 32 or ord(char) == 127 for char in raw):
        raise ValueError(f"Enter text between 1 and {limit} characters without control characters.")
    return raw


def import_rows(payload, columns, mode, *, shopping=False):
    if len(payload) > MAX_FILE:
        raise ValueError("CSV exceeds the 2 MB limit.")
    try:
        reader = csv.DictReader(io.StringIO(payload.decode("utf-8-sig"), newline=""), strict=True)
        headers = reader.fieldnames or []
        if len(set(headers)) != len(headers):
            raise ValueError("CSV headers must be unique.")
        for key in ("date", "memo", "amount"):
            if columns[key] not in headers:
                raise ValueError(f"Missing column for {key}. Enter the exact header from your export.")
        if shopping and not columns.get("reference"):
            raise ValueError("Provide a stable order or order-line ID column.")
        if columns.get("reference") and columns["reference"] not in headers:
            raise ValueError("The ID column was not found.")
        if mode == "split" and columns.get("credit") not in headers:
            raise ValueError("The credit column was not found.")
        rows = []
        for row in reader:
            if len(rows) >= 10000:
                raise ValueError("Split files into batches of at most 10,000 rows.")
            try:
                if None in row or None in row.values():
                    raise ValueError("Column count differs from the header.")
                posted = day(row[columns["date"]])
                memo = label(row[columns["memo"]], 500)
                raw = row[columns["amount"]]
                if mode == "split":
                    debit = cents(raw or "0")
                    credit = cents(row[columns["credit"]] or "0")
                    if min(debit, credit) < 0 or (debit and credit):
                        raise ValueError("Use unsigned debit and credit columns with one amount per row.")
                    amount = credit - debit
                else:
                    amount = cents(raw) * (-1 if mode == "invert" else 1)
                reference = label(row[columns["reference"]], 240) if columns.get("reference") else ""
                rows.append((posted, memo, amount, reference))
            except ValueError as exc:
                raise ValueError(f"CSV line {reader.line_num}. {exc}") from exc
        if not rows:
            raise ValueError("The CSV contains no data rows.")
        return rows
    except (UnicodeError, csv.Error) as exc:
        raise ValueError("Upload a valid UTF-8, comma-separated CSV.") from exc


def keyed_rows(account, rows):
    counts = Counter()
    for posted, memo, amount, reference in rows:
        if reference:
            key = ("reference", reference)
        else:
            signature = (posted, memo.casefold(), amount)
            counts[signature] += 1
            key = ("row", *signature, counts[signature])
        entry_id = sha256(repr((account, key)).encode()).hexdigest()
        yield entry_id, posted, memo, amount


def next_due(due, original_day, cadence):
    due = date.fromisoformat(due)
    months = {"Monthly": 1, "Quarterly": 3, "Yearly": 12}[cadence]
    year, month_index = divmod(due.year * 12 + due.month - 1 + months, 12)
    month = month_index + 1
    return date(year, month, min(original_day, calendar.monthrange(year, month)[1])).isoformat()


def scenario(plan):
    months = int(plan["years"]) * 12
    principal = int(plan["price"]) - int(plan["down"])
    rate = Decimal(plan["rate"]) / 1200
    payment = principal * rate / (1 - (1 + rate) ** -months) if rate else Decimal(principal) / months
    housing = int(payment.quantize(Decimal("1"))) + int(plan["extras"])
    cash = int(plan["down"]) + int(plan["closing"])
    dti = Decimal(100) * (housing + int(plan["debts"])) / int(plan["income"])
    return dict(housing=housing, cash=cash, remaining=int(plan["savings"]) - cash,
                dti=dti.quantize(Decimal(".1")))


def plan_values(form):
    result = {"name": label(form.get("name", ""))}
    for field in ("price", "down", "closing", "extras", "income", "debts", "savings"):
        result[field] = cents(form.get(field, ""))
    try:
        rate = Decimal(form.get("rate", ""))
        years = int(form.get("years", ""))
        if not (rate.is_finite() and 0 <= rate <= 30 and 1 <= years <= 50
                and rate == rate.quantize(Decimal(".0001"))):
            raise ValueError
    except (ValueError, InvalidOperation) as exc:
        raise ValueError("Use a term of 1–50 years and an annual rate of 0–30%.") from exc
    if min(v for v in result.values() if isinstance(v, int)) < 0 or not (
            result["price"] > 0 and result["income"] > 0 and result["down"] <= result["price"]):
        raise ValueError("Enter positive price and income, a down payment within the price, and nonnegative costs.")
    return {**result, "rate": str(rate), "years": years}


# --- Automatic categorization -------------------------------------------------
# Built-in merchant keywords, checked after the household's own rules. Keys are
# matched as case-insensitive whole words (or word prefixes) against a description.
BUILTIN_RULES = (
    ("Transfer", ("payment thank you", "payment - thank you", "autopay", "auto pay", "online transfer",
                  "transfer to", "transfer from", "credit card payment", "card payment", "online payment",
                  "mobile payment", "epayment", "internet payment", "payment received")),
    ("Income", ("payroll", "direct dep", "dir dep", "salary", "interest paid", "interest payment",
                "dividend")),
    ("Gas & fuel", ("shell", "chevron", "exxon", "exxonmobil", "mobil", "arco", "valero",
                    "texaco", "sunoco", "citgo", "phillips 66", "conoco", "marathon",
                    "speedway", "circle k", "wawa", "sheetz", "quiktrip", "racetrac",
                    "casey's", "kwik", "loves travel", "love's", "pilot", "flying j",
                    "costco gas", "sam's club fuel", "kroger fuel", "safeway fuel", "fuel",
                    "gasoline", "petro", "bp ", "maverik", "holiday station", "cenex")),
    ("Groceries", ("safeway", "kroger", "trader joe", "whole foods", "aldi", "publix",
                   "albertsons", "vons", "ralphs", "heb ", "h-e-b", "wegmans", "food lion",
                   "giant", "meijer", "sprouts", "winco", "grocery", "market", "fred meyer",
                   "harris teeter", "stop & shop", "hy-vee", "save mart", "raley")),
    ("Dining", ("restaurant", "cafe", "coffee", "starbucks", "dunkin", "mcdonald", "burger",
                "pizza", "taco", "chipotle", "subway", "wendy", "chick-fil-a", "panera",
                "doordash", "grubhub", "uber eats", "ubereats", "kitchen", "grill", "diner",
                "bar & grill", "sushi", "bakery", "in-n-out", "domino")),
    ("Housing", ("mortgage", "home mtg", "mtg pmt", "mtg payment", "rent payment", "hoa ", "homeowners assoc",
                 "property mgmt", "property management")),
    ("Home improvement", ("home depot", "lowe's", "lowes", "ace hardware", "menards",
                          "true value", "harbor freight")),
    ("Auto & maintenance", ("jiffy lube", "autozone", "o'reilly", "napa auto", "pep boys",
                            "discount tire", "firestone", "midas", "car wash", "valvoline",
                            "les schwab", "dmv")),
    ("Transport", ("uber", "lyft", "parking", "toll", "transit", "metro", "amtrak", "fastrak",
                   "e-zpass", "ezpass")),
    ("Utilities", ("electric", "pg&e", "edison", "water", "gas & electric", "comcast",
                   "xfinity", "spectrum", "at&t", "verizon", "t-mobile", "internet")),
    ("Subscriptions", ("netflix", "spotify", "hulu", "disney+", "youtube", "apple.com bill",
                       "prime video", "patreon", "audible", "icloud")),
    ("Health", ("pharmacy", "cvs", "walgreens", "rite aid", "clinic", "medical", "dental",
                "hospital", "vision")),
    ("Pets", ("petco", "petsmart", "chewy", "veterinary", "vet ")),
    ("Shopping", ("amazon", "amzn", "target", "walmart", "costco", "best buy", "ikea",
                  "macy", "kohl", "tj maxx", "marshalls", "ross", "etsy", "ebay")),
    ("Travel", ("airline", "airlines", "hotel", "marriott", "hilton", "airbnb", "expedia",
                "delta air", "united air", "southwest", "alaska air")),
    ("Insurance", ("insurance", "geico", "state farm", "allstate", "progressive")),
    ("Entertainment", ("cinema", "theater", "theatre", "amc ", "ticketmaster", "steam")),
)


def _normalized(text):
    return " " + " ".join(re.sub(r"[^a-z0-9&'+.\- ]+", " ", text.casefold()).split()) + " "


def guess_category(text, rules=(), builtin=True):
    """Return a category for a merchant or transaction description, or None.

    ``rules`` is an iterable of (pattern, category) the household defined; they win.
    """
    haystack = _normalized(text)
    for pattern, category in rules:
        needle = " ".join(pattern.casefold().split())
        if needle and needle in haystack:
            return category
    if not builtin:
        return None
    for category, keywords in BUILTIN_RULES:
        for keyword in keywords:
            if re.search(r"(?<![a-z0-9])" + re.escape(keyword.strip()) + r"(?![a-z0-9])", haystack):
                return category
    return None


# --- Receipt text parsing (used for local OCR output) -------------------------
_MONEY = r"\$?\s?([0-9]{1,3}(?:,[0-9]{3})*|[0-9]+)[.,]([0-9]{2})(?![0-9])"
_TOTAL_WORDS = re.compile(r"(grand\s*total|total\s*due|amount\s*due|balance\s*due|total\s*sale|"
                          r"sale\s*total|total|amount|fuel\s*sale|purchase)", re.I)
_SKIP_WORDS = re.compile(r"sub\s*-?\s*total|tax|savings|discount|change|cash\s*back|tip\s*suggest|"
                         r"you\s*saved|points", re.I)


def _line_amounts(line):
    return [int(whole.replace(",", "")) * 100 + int(frac) for whole, frac in re.findall(_MONEY, line)]


def parse_receipt_text(text):
    """Best-effort extraction of merchant, date, total and tax from OCR text."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    result = {"merchant": None, "purchased": None, "total": None, "tax": None}
    for line in lines[:6]:
        letters = sum(char.isalpha() for char in line)
        if letters >= 3 and not re.search(r"receipt|welcome|thank|store\s*#|tel|phone|www\.|http", line, re.I):
            result["merchant"] = re.sub(r"\s{2,}", " ", line)[:120]
            break
    date_patterns = (
        (r"(20[0-9]{2})[-/.]([01]?[0-9])[-/.]([0-3]?[0-9])", "ymd"),
        (r"([01]?[0-9])[-/.]([0-3]?[0-9])[-/.](20[0-9]{2})", "mdy"),
        (r"([01]?[0-9])[-/.]([0-3]?[0-9])[-/.]([0-9]{2})(?![0-9])", "mdy2"),
    )
    for line in lines:
        for pattern, order in date_patterns:
            match = re.search(pattern, line)
            if not match:
                continue
            a, b, c = (int(part) for part in match.groups())
            try:
                if order == "ymd":
                    found = date(a, b, c)
                elif order == "mdy":
                    found = date(c, a, b)
                else:
                    found = date(2000 + c, a, b)
            except ValueError:
                continue
            if found <= date.today():
                result["purchased"] = found.isoformat()
                break
        if result["purchased"]:
            break
    candidates = []
    for index, line in enumerate(lines):
        amounts = _line_amounts(line)
        if re.search(r"(?<![a-z])tax(?![a-z])", line, re.I) and amounts and result["tax"] is None:
            result["tax"] = amounts[-1]
        if _TOTAL_WORDS.search(line) and not _SKIP_WORDS.search(line):
            if not amounts and index + 1 < len(lines):
                amounts = _line_amounts(lines[index + 1])
            if amounts:
                weight = 2 if re.search(r"grand|due|total", line, re.I) else 1
                candidates.append((weight, amounts[-1]))
    if candidates:
        best = max(weight for weight, _ in candidates)
        result["total"] = max(amount for weight, amount in candidates if weight == best)
    else:
        every = [amount for line in lines for amount in _line_amounts(line)]
        result["total"] = max(every) if every else None
    return result


# --- OFX / QFX ------------------------------------------------------------------
def _ofx_field(block, name):
    match = re.search(r"<" + name + r">\s*([^<\r\n]*)", block, re.I)
    return match.group(1).strip() if match else ""


def parse_ofx(payload):
    """Parse bank/credit-card OFX or QFX (SGML 1.x or XML 2.x) into import rows."""
    if len(payload) > MAX_FILE:
        raise ValueError("The file exceeds the 2 MB limit.")
    text = payload.decode("utf-8", errors="replace") if b"\x00" not in payload else ""
    if "<OFX>" not in text.upper():
        raise ValueError("Upload an OFX or QFX file downloaded from your bank.")
    blocks = re.findall(r"<STMTTRN>(.*?)(?=</STMTTRN>|<STMTTRN>|</BANKTRANLIST>)", text, re.I | re.S)
    rows = []
    for block in blocks:
        raw_date = _ofx_field(block, "DTPOSTED")[:8]
        try:
            posted = datetime.strptime(raw_date, "%Y%m%d").date().isoformat()
            amount = cents(_ofx_field(block, "TRNAMT").replace(" ", ""))
        except ValueError as exc:
            raise ValueError("The file contains a transaction with an unreadable date or amount.") from exc
        name = _ofx_field(block, "NAME") or _ofx_field(block, "PAYEE")
        memo = _ofx_field(block, "MEMO")
        description = name if not memo or memo.casefold() in name.casefold() else f"{name} · {memo}" if name else memo
        description = re.sub(r"\s+", " ", description).strip()[:500] or "Transaction"
        reference = _ofx_field(block, "FITID")[:240]
        rows.append((posted, description, amount, reference))
    if not rows:
        raise ValueError("No transactions were found in that file.")
    if len(rows) > 10000:
        raise ValueError("Split files into batches of at most 10,000 transactions.")
    return rows


# --- Reports ---------------------------------------------------------------------
def month_bounds(today=None):
    today = today or date.today()
    return today.replace(day=1).isoformat(), today.isoformat()


def preset_range(name, today=None):
    today = today or date.today()
    if name == "last-month":
        last = today.replace(day=1) - timedelta(days=1)
        return last.replace(day=1).isoformat(), last.isoformat()
    if name == "ytd":
        return today.replace(month=1, day=1).isoformat(), today.isoformat()
    if name == "last-year":
        return date(today.year - 1, 1, 1).isoformat(), date(today.year - 1, 12, 31).isoformat()
    if name == "12-months":
        start = date(today.year - 1, today.month, 1)
        return start.isoformat(), today.isoformat()
    return month_bounds(today)


# --- Presentation helpers ----------------------------------------------------------
# Each major spending category owns one fixed color slot (1-8, the validated categorical
# palette in style.css) so a category is the same color on every page and chart. All
# other categories share the neutral "other" color.
CATEGORY_SLOTS = {"Groceries": 1, "Dining": 2, "Gas & fuel": 3, "Shopping": 4,
                  "Entertainment": 5, "Utilities": 6, "Housing": 7, "Health": 8}
ASSET_KINDS = ("Property", "Vehicle", "Other asset")  # valued by hand or from public estimates
KIND_GROUPS = (("Cash & banking", ("Checking", "Cash", "PayPal")),  # what you have first, what's owed last
               ("Savings & investments", SAVINGS_KINDS),
               ("Property & other assets", ("Property", "Vehicle", "Other asset")),
               ("Credit cards", ("Credit card",)),
               ("Loans & financing", ("Mortgage", "Auto loan", "Financing", "Other debt")))


def category_slot(name):
    return CATEGORY_SLOTS.get(name, 0)


def donut(items, gap=0.7):
    """Turn [(name, value)] into SVG donut segments on a circle of circumference 100.
    Categories without a color slot are folded into one "Other categories" segment."""
    named, other, members = [], 0, []
    for name, value in items:
        if value <= 0:
            continue
        if category_slot(name):
            named.append((name, value, category_slot(name)))
        else:
            other += value
            members.append((name, value))
    named.sort(key=lambda item: -item[1])
    if other:
        named.append(("Other categories", other, 0))
    total = sum(value for _, value, _ in named)
    segments, start = [], 0.0
    for name, value, slot in named:
        share = 100.0 * value / total
        length = max(share - gap, 0.4) if len(named) > 1 else 100
        segments.append(dict(name=name, value=value, slot=slot, share=share,
                             members=sorted(members, key=lambda m: -m[1]) if not slot else [],
                             dash=f"{length:.3f} {100 - length:.3f}", offset=f"{25 - start:.3f}"))
        start += share
    return segments


def columns(points, width=640, height=200, pad_left=56, pad_bottom=28, pad_top=12):
    """Lay out a single-series column chart: [(label, value)] -> bars, ticks, geometry."""
    points = [(label, int(value)) for label, value in points]
    top = max((value for _, value in points), default=0)
    if top <= 0:
        return None
    magnitude = 10 ** (len(str(int(top / 100))) - 1) * 100
    step = next(s * magnitude for s in (0.1, 0.2, 0.25, 0.5, 1, 2, 2.5, 5, 10) if s * magnitude * 4 >= top)
    ceiling = step * 4
    plot_h = height - pad_bottom - pad_top
    band = (width - pad_left) / len(points)
    bar = min(24, band * 0.6)
    bars = []
    for index, (label, value) in enumerate(points):
        h = plot_h * max(value, 0) / ceiling
        x = pad_left + band * index + (band - bar) / 2
        r = min(4, h, bar / 2)
        bars.append(dict(label=label, value=value, x=round(x, 1), y=round(pad_top + plot_h - h, 1),
                         h=round(h, 1), w=round(bar, 1), cx=round(x + bar / 2, 1), r=round(r, 2),
                         show=len(points) <= 13 or index % 2 == 0))
    ticks = [dict(value=int(step * i), y=round(pad_top + plot_h - plot_h * i / 4, 1)) for i in range(5)]
    return dict(bars=bars, ticks=ticks, width=width, height=height, left=pad_left,
                base=pad_top + plot_h, label_y=height - 8)


# Bank boilerplate around the merchant name, e.g. Wells Fargo's
# "PURCHASE AUTHORIZED ON 10/04 BRIGHT SUDS 555-0100 IL S000000000000003 CARD 0000".
_BANK_NOISE = [
    re.compile(r"\b(?:purchase(?: return)?|recurring (?:payment|purchase)|pos purchase|debit card purchase|"
               r"check ?card(?: purchase)?|card purchase|non-?pin purchase)?\s*authorized on\s+\d{1,2}/\d{1,2}\b", re.I),
    re.compile(r"\s+s\d{9,}\s+card\s+\d{4}.*$", re.I),
    re.compile(r"\s+card\s+\d{4}\s*$", re.I),
    re.compile(r"\b\d{3}-\d{3}-?\d{4}\b"),
]
# Card processors that prefix the real merchant: "SQ *BLUE BOTTLE", "TST* PAPA DELS".
_PROCESSOR = re.compile(r"^\s*(?:sq|tst|pp|sp|py|dd|ic|fs|sms|rps|pos|in|bt|cke|sumup|zettle|paypal)\s*\*\s*", re.I)
_NOISE_WORDS = {"pos", "debit", "purchase", "card", "recurring", "ach", "web", "online", "payment", "pmt",
                "authorized", "on", "the", "inc", "llc", "co", "corp", "ltd"}


# Delivery apps put the restaurant or store after their own name, often cut short ("DD *DOORDASH CHIPO",
# "DOORDASH*11/07-2 O"), so every order is grouped under the app instead of a fragment of the restaurant.
_PLATFORMS = ((re.compile(r"\bDOOR\s?DASH\b|\bDD \*", re.I), "DoorDash"),
              (re.compile(r"\bUBER\s*\*?\s*EATS\b", re.I), "Uber Eats"),
              (re.compile(r"\bGRUBHUB\b", re.I), "Grubhub"),
              (re.compile(r"\bINSTACART\b", re.I), "Instacart"))


# Bank transfers start with the same words ("Online Transfer to …", "ONLINE TRANSFER REF #IB03… TO …"), so
# the name comes from where the money went: "Transfer to Venmo", "Transfer to Wells Fargo Reflect".
_TRANSFER = re.compile(r"^\s*(?:online\s+)?transfer\s+(?:ref\s+#?\S+\s+)?(?P<dir>to|from)\s+(?P<rest>.+)$", re.I)


def merchant_key(memo):
    """A short, stable merchant name shared by every transaction from the same place:
    'PURCHASE AUTHORIZED ON 10/04 BRIGHT SUDS 555-010… CARD 0000' -> 'Bright Suds',
    'SQ *BLUE BOTTLE COF 4421' -> 'Blue Bottle', 'PayPal Transfer PAYPAL TRANSFER 261012…' -> 'Paypal Transfer'."""
    for pattern, name in _PLATFORMS:
        if pattern.search(memo):
            return name
    found = _TRANSFER.match(memo)
    if found:
        rest = re.split(r",|\s+on\s+\d|\s+ref\b|\s+x+\d|\s+card\b|\s+\d", found.group("rest"), maxsplit=1, flags=re.I)[0]
        words = []
        for w in re.split(r"\s+", rest):
            if w and re.search(r"[A-Za-z]", w) and w.casefold() not in _NOISE_WORDS and \
                    (not words or w.casefold() != words[-1].casefold()):
                words.append(w)
        words = words[:3]
        if words:
            return f"Transfer {found.group('dir').lower()} " + " ".join(words).title()
    text = memo
    for pattern in _BANK_NOISE:
        text = pattern.sub(" ", text)
    text = _PROCESSOR.sub("", text.strip())
    tokens = re.split(r"[\s*#,/:]+", text)
    words = [t for t in tokens if t and re.search(r"[A-Za-z]", t) and not re.search(r"\d", t)
             and t.casefold().strip(".'&-") not in _NOISE_WORDS]
    if not words:
        words = [t for t in re.split(r"\s+", memo) if t][:2]
    return " ".join(words[:2]).title()[:60] or memo[:40]


# --- Recurring charge detection -------------------------------------------------------
# (name, typical days, shortest gap, longest gap, bill cadence or None)
CADENCES = (("Weekly", 7, 5, 9, None), ("Every 2 weeks", 14, 12, 17, None),
            ("Monthly", 30.44, 26, 35, "Monthly"), ("Quarterly", 91.3, 80, 100, "Quarterly"),
            ("Yearly", 365.25, 340, 390, "Yearly"))
VARIABLE_OK = {"Utilities", "Housing", "Insurance"}


_BILL_NOISE = {"com", "net", "org", "bill", "bills", "autopay", "auto", "pay", "membership", "subscription",
               "services", "service", "mobile", "insurance", "and", "for", "monthly", "transfer"}


def name_words(name):
    """The words in a bill or merchant name that tell one payee from another."""
    return {w for w in re.split(r"[^a-z0-9]+", (name or "").casefold())
            if len(w) >= 3 and w not in _NOISE_WORDS and w not in _BILL_NOISE}


def bill_covers(bill, account, name, amount, slack=0.1):
    """Is this hand-made bill (account, name, amount) the same thing as a repeating charge?
    The account and name must match as well as the amount, so two payees that happen to cost
    about the same aren't mistaken for each other. ``bill["payees"]``, when given, holds the merchant
    names of payments already matched to the bill, so a bill named "Rent" still covers "Parkside Apts".
    A bill whose payee isn't known yet (``strict`` False) goes by account and amount alone."""
    words = name_words(bill["name"]).union(*(name_words(p) for p in bill.get("payees", ())))
    return (bill["account"] == account and abs(bill["amount"] - amount) <= bill["amount"] * slack
            and (not bill.get("strict", True) or bool(words & name_words(name))))


def _median(values):
    ordered = sorted(values)
    middle = len(ordered) // 2
    return ordered[middle] if len(ordered) % 2 else (ordered[middle - 1] + ordered[middle]) / 2


def _advance(day_value, cadence, anchor_day):
    name, days, _, _, bill = cadence
    if bill:
        return date.fromisoformat(next_due(day_value.isoformat(), anchor_day, bill))
    return day_value + timedelta(days=round(days))


def detect_recurring(entries, today=None):
    """Find charges that repeat on a schedule.

    ``entries`` are dicts with posted, memo, amount (negative = spending), category and
    account. Returns one dict per recurring merchant, most expensive first. Spending
    that repeats but varies a lot in amount (weekly groceries, fuel) is ignored unless
    the category normally varies (utilities, housing, insurance)."""
    today = today or date.today()
    groups = {}
    for entry in entries:
        if entry["amount"] >= 0 or entry["category"] in NON_SPENDING:
            continue
        groups.setdefault(merchant_key(entry["memo"]).casefold(), []).append(entry)
    found = []
    for key, rows in groups.items():
        by_day = {}
        for row in rows:
            by_day.setdefault(row["posted"], row)
        rows = sorted(by_day.values(), key=lambda r: r["posted"])
        if len(rows) < 2:
            continue
        dates = [date.fromisoformat(r["posted"]) for r in rows]
        gaps = [(b - a).days for a, b in zip(dates, dates[1:])]
        typical_gap = _median(gaps)
        cadence = next((c for c in CADENCES if c[2] <= typical_gap <= c[3]), None)
        if not cadence or (len(rows) < 3 and cadence[0] != "Yearly"):
            continue
        # A skipped month (one payment covering two) still counts as on schedule.
        multiples = (1, 2, 3) if cadence[1] <= 31 else (1,)
        regular = sum(any(cadence[2] * k <= gap <= cadence[3] * k for k in multiples) for gap in gaps) / len(gaps)
        if regular < 0.7:
            continue
        amounts = [-r["amount"] for r in rows]
        typical = _median(amounts)
        latest = rows[-1]
        # A charge is "fixed" if at most a quarter of payments stray more than 15% from the
        # typical amount, which tolerates the odd price change.
        outliers = sum(abs(a - typical) > typical * 0.15 for a in amounts) if typical else len(amounts)
        varies = outliers > len(amounts) * 0.25
        if varies and latest["category"] not in VARIABLE_OK:
            continue
        nxt = _advance(dates[-1], cadence, dates[-1].day)
        grace = max(7, cadence[1] * 0.5)
        active = (today - nxt).days <= grace
        increase = None
        if len(amounts) >= 3 and not varies and latest["category"] not in VARIABLE_OK:
            before = _median(amounts[:-1])
            if amounts[-1] - before >= 100 and amounts[-1] > before * 1.03:
                increase = (int(before), amounts[-1])
        found.append(dict(
            key=key, name=merchant_key(latest["memo"]), memo=latest["memo"], cadence=cadence[0],
            bill_cadence=cadence[4], count=len(rows), typical=int(typical), last=amounts[-1],
            last_date=latest["posted"], next_date=nxt.isoformat(), active=active, varies=varies,
            category=latest["category"], account=latest["account"], increase=increase,
            monthly=int(typical * 30.44 / cadence[1]), yearly=int(typical * 365.25 / cadence[1])))
    found.sort(key=lambda r: (not r["active"], -r["monthly"]))
    return found


# --- Subscriptions --------------------------------------------------------------------
SUB_CADENCES = {"Weekly": 52.18, "Every 2 weeks": 26.09, "Monthly": 12, "Quarterly": 4, "Yearly": 1}
SUB_DAYS = {"Weekly": 7, "Every 2 weeks": 14, "Monthly": 30.44, "Quarterly": 91.3, "Yearly": 365.25}


def sub_step(day_value, cadence, anchor_day=None):
    """The next charge date one period after ``day_value``."""
    if cadence in ("Monthly", "Quarterly", "Yearly"):
        return date.fromisoformat(next_due(day_value.isoformat(), anchor_day or day_value.day, cadence))
    return day_value + timedelta(days=round(SUB_DAYS[cadence]))


def sub_upcoming(start, cadence, today):
    """``start`` rolled forward by whole periods until it is today or later."""
    day_value, anchor = date.fromisoformat(start), date.fromisoformat(start).day
    for _ in range(600):
        if day_value >= today:
            break
        day_value = sub_step(day_value, cadence, anchor)
    return day_value


def cancel_check(cancelled_on, cadence, charges, today):
    """Did a cancelled subscription stop charging? ``charges`` are (posted, amount) pairs for its merchant.

    Returns ``state``: "charged" (a charge came after the cancel date), "confirmed" (the next charge
    was due and never came), "watching" (not due yet; ``date`` is when it will be confirmed) or
    "unknown" (no charge history to compare with)."""
    charges = sorted(charges)
    after = [c for c in charges if c[0] > cancelled_on]
    if after:
        return dict(state="charged", date=after[-1][0], amount=after[-1][1], count=len(after))
    before = [c for c in charges if c[0] <= cancelled_on]
    if not before:
        return dict(state="unknown", date=None)
    expected = sub_step(date.fromisoformat(before[-1][0]), cadence)
    settle = expected + timedelta(days=max(5, round(SUB_DAYS[cadence] * 0.2)))
    if today > settle:
        return dict(state="confirmed", date=expected.isoformat())
    return dict(state="watching", date=settle.isoformat())


# --- Budgets --------------------------------------------------------------------------
def budget_status(spent, amount, today, month_start, month_end):
    """Progress, pace and a status for one category budget in one month."""
    share = spent / amount if amount else 0
    if month_start <= today <= month_end:
        elapsed = (today - month_start).days + 1
        length = (month_end - month_start).days + 1
        expected = amount * elapsed / length
    else:
        expected = amount if today > month_end else 0
    if spent > amount:
        status = "over"
    elif share >= 0.85:
        status = "close"
    else:
        status = "ok"
    return dict(spent=spent, amount=amount, left=amount - spent, share=share, status=status,
                percent=min(100, round(share * 100)), ahead=spent > expected * 1.1 and spent > 0,
                expected=int(expected))


def trim_progress(spent, before, goal, month_spent, month_goal, days):
    """How a savings-planner cut-back is going.

    ``spent`` is what went to the category since the cut-back started, ``before`` what the old pace
    would have spent in that time and ``goal`` what the cut-back aims for; ``month_*`` are the same
    for the current month so far. Status: "early" (under a week), "met" (at or under the goal),
    "partway" (less than before, not yet at the goal) or "not_yet"."""
    kept = before - spent
    if days < 7:
        status = "early"
    elif spent <= goal:
        status = "met"
    elif spent < before:
        status = "partway"
    else:
        status = "not_yet"
    aimed = before - goal
    share = max(0, min(1, kept / aimed)) if aimed > 0 else (1 if spent <= goal else 0)
    return dict(spent=spent, before=before, goal=goal, kept=kept, aimed=aimed, status=status, days=days,
                percent=round(share * 100), month_spent=month_spent, month_goal=month_goal,
                month_left=month_goal - month_spent)


# --- Cash flow -------------------------------------------------------------------------
def flow_ratio(income, spending):
    """Savings rate and spending-to-income ratio. None when there was no income."""
    if income <= 0:
        return dict(ratio=None, savings_rate=None, status="none")
    ratio = spending / income
    status = "negative" if ratio > 1 else "tight" if ratio > 0.9 else "healthy" if ratio <= 0.8 else "ok"
    return dict(ratio=ratio, savings_rate=1 - ratio, status=status)


def paired_columns(points, width=640, height=220, pad_left=56, pad_bottom=28, pad_top=12):
    """Two series per period (income, spending) as side-by-side columns on one axis."""
    top = max((max(a, b) for _, a, b in points), default=0)
    if top <= 0:
        return None
    magnitude = 10 ** (len(str(int(top / 100))) - 1) * 100
    step = next(s * magnitude for s in (0.1, 0.2, 0.25, 0.5, 1, 2, 2.5, 5, 10) if s * magnitude * 4 >= top)
    plot_h = height - pad_bottom - pad_top
    band = (width - pad_left) / len(points)
    bar = min(18, band * 0.32)
    groups = []
    for index, (label, income, spending) in enumerate(points):
        center = pad_left + band * index + band / 2
        bars = []
        for kind, value, x in (("in", income, center - bar - 1), ("out", spending, center + 1)):
            h = plot_h * max(value, 0) / (step * 4)
            r = min(4, h, bar / 2)
            bars.append(dict(kind=kind, value=value, x=round(x, 1), y=round(pad_top + plot_h - h, 1),
                             h=round(h, 1), w=round(bar, 1), r=round(r, 2)))
        groups.append(dict(label=label, income=income, spending=spending, net=income - spending, bars=bars,
                           cx=round(center, 1), x0=round(center - band / 2, 1), band=round(band, 1),
                           show=len(points) <= 13 or index % 2 == 0))
    ticks = [dict(value=int(step * i), y=round(pad_top + plot_h - plot_h * i / 4, 1)) for i in range(5)]
    return dict(groups=groups, ticks=ticks, width=width, height=height, left=pad_left,
                base=pad_top + plot_h, label_y=height - 8)



# --- Savings planning ------------------------------------------------------------------
# Spending you can't easily skip; used to size an emergency fund.
ESSENTIAL = {"Housing", "Utilities", "Groceries", "Insurance", "Health", "Transport", "Gas & fuel",
             "Auto & maintenance", "Kids", "Taxes", "Interest & fees"}
MONTHS_PER = {"Monthly": 1, "Quarterly": 3, "Yearly": 12}


def months_between(today, target):
    """Whole months left until a target date, counting the current month; at least 1."""
    return max(1, (target.year - today.year) * 12 + target.month - today.month + (1 if target.day >= today.day else 0))


def goal_progress(goals, balances, today=None):
    """Fill goals from their linked account balances (in priority order when several goals
    share an account) or from their manually saved amount, and work out what each needs
    per month to finish on time."""
    today = today or date.today()
    remaining = dict(balances)
    result = []
    for goal in sorted(goals, key=lambda g: (g["priority"], g["created"])):
        if goal["account"]:
            pool = max(remaining.get(goal["account"], 0), 0)
            saved = min(pool, goal["target"])
            remaining[goal["account"]] = pool - saved
        else:
            saved = min(max(goal["saved"], 0), goal["target"])
        left = goal["target"] - saved
        monthly = None
        months = None
        if goal["target_date"] and left > 0:
            months = months_between(today, date.fromisoformat(goal["target_date"]))
            monthly = -(-left // months)
        result.append(dict(goal, progress=saved, left=left, months=months, monthly=monthly,
                           percent=min(100, round(100 * saved / goal["target"])) if goal["target"] else 100,
                           done=left <= 0, late=bool(goal["target_date"]) and goal["target_date"] < today.isoformat() and left > 0))
    return result


def goal_speedup(goal, extra):
    """What putting ``extra`` more cents a month toward a goal (a goal_progress row) does:
    how many months it would then take, and how many sooner that is than its current plan."""
    left = goal["left"]
    if left <= 0 or extra <= 0:
        return None
    current = goal["monthly"] or 0
    months = -(-left // (current + extra))
    before = -(-left // current) if current else None
    return dict(months=months, before=before, sooner=(before - months) if before else None)


PAY_AHEAD_DAYS = 5  # a payday on the last day comes earlier around weekends and holidays


def pay_ahead_date(posted):
    """The first of the next month for a date in a month's last days, otherwise None."""
    d = date.fromisoformat(posted)
    if calendar.monthrange(d.year, d.month)[1] - d.day >= PAY_AHEAD_DAYS:
        return None
    return add_months(d.replace(day=1), 1).isoformat()


def add_months(start, n):
    """The same day ``n`` months later, or the month's last day when it is shorter."""
    index = start.year * 12 + start.month - 1 + n
    year, month = divmod(index, 12)
    month += 1
    return date(year, month, min(start.day, calendar.monthrange(year, month)[1]))


def savings_plan(income, fixed, variable, buffer_pct=5, cut_pct=0):
    """How much is left to save each month after fixed bills, everyday spending and a
    cushion for irregular costs. All amounts are monthly cents."""
    trimmed = int(variable * (100 - cut_pct) / 100)
    buffer = int(income * buffer_pct / 100)
    available = income - fixed - trimmed - buffer
    return dict(income=income, fixed=fixed, variable=trimmed, variable_before=variable, cut=variable - trimmed,
                buffer=buffer, available=available, safe=max(0, available),
                rate=(available / income) if income > 0 else None)


def allocate(goals, amount):
    """Split a monthly savings amount across goals in priority order, each up to what it
    needs per month; whatever is left is unassigned."""
    plan, left = [], max(0, amount)
    for goal in goals:
        need = goal["monthly"] or 0
        if goal["done"] or not need:
            continue
        give = min(need, left)
        left -= give
        plan.append(dict(name=goal["name"], need=need, give=give, short=need - give))
    return plan, left


# How big merchants often appear on bank statements, for searches by store name.
MERCHANT_ALIASES = {
    "amazon": ("amzn", "amazon", "amz*"), "walmart": ("wal-mart", "walmart", "wm supercenter", "wmt"),
    "costco": ("costco",), "target": ("target", "tgt "), "home depot": ("home depot", "homedepot"),
    "starbucks": ("starbucks", "sbux"), "mcdonalds": ("mcdonald",), "uber eats": ("uber eats", "ubereats"),
    "doordash": ("doordash", "dd *"), "apple": ("apple.com", "apple store"), "google": ("google",),
    "netflix": ("netflix",), "trader joes": ("trader joe",), "whole foods": ("whole foods", "wholefds"),
    "walgreens": ("walgreens",), "cvs": ("cvs",), "lowes": ("lowe's", "lowes"), "paypal": ("paypal",),
}


def merchant_aliases(needle):
    key = re.sub(r"[^a-z ]", "", needle.casefold()).strip()
    return MERCHANT_ALIASES.get(key) or MERCHANT_ALIASES.get(key.replace(" ", "")) or ()


# Words too generic to make a rule from: a rule "transfer" would catch every transfer.
GENERIC = {"transfer", "payment", "deposit", "withdrawal", "purchase", "check", "fee", "interest", "credit",
           "debit", "mobile", "online", "atm", "cash", "pay", "bill", "online transfer", "mobile deposit",
           "recurring payment", "credit card", "bank", "transfer to", "transfer from", "zelle to", "zelle from",
           "venmo", "zelle", "paypal"}


def rule_pattern(memo):
    """The rule text for 'always categorize this merchant like this', or None if too generic."""
    pattern = merchant_key(memo).casefold()
    if len(pattern) < 4 or pattern in GENERIC or len(re.findall(r"[a-z]", pattern)) < 3:
        return None
    return pattern


# ---------------------------------------------------------------------------- plan ahead
FORECAST_KINDS = {"cost": "New cost", "income": "Income change", "stop": "Stops"}
FORECAST_EVERY = {"month": "Every month", "year": "Once a year", "once": "One time"}


def month_key(day):
    return day.isoformat()[:7]


def month_index(key):
    year, month = key.split("-")
    return int(year) * 12 + int(month) - 1


def month_from_index(index):
    year, month = divmod(index, 12)
    return f"{year:04d}-{month + 1:02d}"


def forecast_change(item, key):
    """What ``item`` changes in month ``key``: (income, spending) in cents, or None when it doesn't apply.
    A stop takes its monthly amount off spending from its first month on; ``final`` is what's still
    paid in that first month (a last, partial payment such as prorated rent)."""
    m, first = month_index(key), month_index(item["starts"])
    last = month_index(item["ends"]) if item.get("ends") else None
    if m < first or (last is not None and m > last):
        return None
    amount = item["amount"]
    if item["kind"] == "stop":
        paid = (item.get("final") or 0) if m == first else 0
        return 0, paid - amount
    if item["every"] == "once" and m != first:
        return None
    if item["every"] == "year" and (m - first) % 12:
        return None
    return (amount, 0) if item["kind"] == "income" else (0, amount)


def forecast(base_income, base_spending, items, first, count):
    """Month-by-month income, spending and what's left, starting from today's averages and applying
    each planned change. ``first`` is a "YYYY-MM" key; all amounts are monthly cents."""
    months, running, before = [], 0, {}
    for n in range(count):
        key = month_from_index(month_index(first) + n)
        income, spending, changes = base_income, base_spending, []
        for item in items:
            change = forecast_change(item, key)
            if change is None:
                continue
            income += change[0]
            spending += change[1]
            changes.append(dict(item=item, income=change[0], spending=change[1]))
        now = {id(c["item"]): (c["income"], c["spending"]) for c in changes}
        for c in changes:  # new this month, or a different amount from last month
            c["new"] = before.get(id(c["item"])) != now[id(c["item"])]
        ended = [i for i in items if id(i) in before and id(i) not in now and i["every"] != "once"]
        before = now
        left = income - spending
        running += left
        months.append(dict(key=key, label=date(int(key[:4]), int(key[5:]), 1).strftime("%b %Y"), income=income,
                           spending=spending, left=left, running=running, changes=changes, ended=ended,
                           rate=(left / income) if income > 0 else None))
    return months


def forecast_settled(base_income, base_spending, items):
    """A typical month for the long run: once every change has started (and any last partial payment
    and temporary change is over). Monthly changes count in full, yearly ones are spread over the
    year and one-time ones are left out."""
    marks = [month_index(i["starts"]) + (1 if i["kind"] == "stop" and i.get("final") else 0) for i in items]
    marks += [month_index(i["ends"]) + 1 for i in items if i.get("ends") and i["every"] != "once"]
    key = month_from_index(max(marks or [0]))
    income, spending = base_income, base_spending
    for item in items:
        if item.get("ends") and month_index(item["ends"]) < month_index(key):
            continue
        if item["kind"] == "stop":
            spending -= item["amount"]
        elif item["every"] != "once":
            share = item["amount"] if item["every"] == "month" else item["amount"] // 12
            if item["kind"] == "income":
                income += share
            else:
                spending += share
    left = income - spending
    return dict(key=key, income=income, spending=spending, left=left, rate=(left / income) if income > 0 else None)


# ---- taxes
TAX_KINDS = {"business": "Business expense", "home": "Home cost (for the home office)", "charity": "Charity",
             "medical": "Medical", "property_tax": "Property tax", "tax_paid": "Tax payment"}
TAX_EXTRA_KINDS = dict(TAX_KINDS, mortgage_interest="Mortgage interest (Form 1098)")
BUSINESS_TYPES = ("Supplies", "Software & subscriptions", "Phone & internet", "Equipment", "Advertising",
                  "Travel", "Meals", "Vehicle", "Professional fees", "Education & training", "Other")
# Categories whose purchases are worth a look at tax time, and the mark they most likely get.
TAX_GUESS = {"Gifts & donations": "charity", "Health": "medical", "Taxes": "tax_paid",
             "Utilities": "home", "Insurance": "home", "Housing": "home"}
SIMPLIFIED_RATE = 500  # cents per square foot, up to SIMPLIFIED_MAX square feet
SIMPLIFIED_MAX = 300


def tax_deductible(amount, kind, type_, share):
    """The part of a tax-marked amount (cents, positive) that counts: the business-use share,
    and half of business meals."""
    value = amount * share // 100
    return value // 2 if kind == "business" and type_ == "Meals" else value


def home_office(office_sqft, home_sqft, months, home_costs):
    """Both home-office methods for one year, in cents. Simplified: $5 a square foot, up to 300 square
    feet, for the months the office was used. Regular: the office's share of the home's costs for the
    year (home_costs: rent or mortgage interest, property tax, insurance, utilities and repairs), for
    the months the office was used. Depreciation and the business-income limit are left to the preparer."""
    if office_sqft <= 0:
        return None
    simplified = min(office_sqft, SIMPLIFIED_MAX) * SIMPLIFIED_RATE * months // 12
    share = office_sqft / home_sqft if home_sqft > office_sqft else None
    regular = round(home_costs * share * months / 12) if share else None
    better = "regular" if regular is not None and regular > simplified else "simplified"
    return dict(simplified=simplified, regular=regular, share=share, better=better,
                amount=max(simplified, regular or 0))


def retirement_projection(balance, monthly, return_bp, years):
    """Year-end balances for ``years`` years: today's balance growing at ``return_bp`` (basis points a
    year, compounded monthly) with ``monthly`` cents added each month. Index 0 is today."""
    rate = (1 + return_bp / 10000) ** (1 / 12) - 1
    points, value = [int(balance)], float(balance)
    for _ in range(max(0, years)):
        for _ in range(12):
            value = value * (1 + rate) + monthly
        points.append(int(round(value)))
    return points


# --- Balance forecast ---------------------------------------------------------------------
# Money that comes into or leaves one account on a schedule (paychecks, card payments, rent,
# transfers to savings), found from that account's own history, any category.
FLOW_CADENCES = tuple(c for c in CADENCES if c[0] != "Yearly")  # a yearly charge needs more history than we look at


def _day_groups(days):
    """For paydays like the 1st and 15th: the two days of the month the dates fall on (each within 3 days),
    or None when they don't split that way."""
    for split in range(2, 31):
        low = [d for d in days if d < split]
        high = [d for d in days if d >= split]
        if not low or not high:
            continue
        a, b = round(_median(low)), round(_median(high))
        if b - a >= 10 and all(abs(d - a) <= 3 for d in low) and all(abs(d - b) <= 3 for d in high):
            return a, b
    return None


def _on_day(year, month, day):
    return date(year, month, min(day, calendar.monthrange(year, month)[1]))


def recurring_flows(entries, today):
    """Repeating money in or out of one account. ``entries`` are that account's transactions (posted,
    memo, amount), oldest to newest or in any order. Returns dicts with name, amount (signed, the
    median of the last three), cadence (a label), next (the next date it's expected, today or later),
    and what's needed to step it forward. A schedule that has stopped is left out."""
    groups = {}
    for entry in entries:
        if entry["amount"]:
            key = (merchant_key(entry["memo"]).casefold(), entry["amount"] > 0)
            groups.setdefault(key, []).append(entry)
    flows = []
    for (_, incoming), rows in groups.items():
        by_day = {}
        for row in rows:
            by_day[row["posted"]] = by_day.get(row["posted"], 0) + row["amount"]
        posted = sorted(by_day)
        if len(posted) < 3:
            continue
        dates = [date.fromisoformat(d) for d in posted]
        gaps = [(b - a).days for a, b in zip(dates, dates[1:])]
        typical_gap = _median(gaps)
        # Every other week keeps a steady 14 days; the 1st and 15th swing between 13 and 17.
        steady = all(13 <= gap <= 15 for gap in gaps)
        twice = _day_groups([d.day for d in dates]) if 12 <= typical_gap <= 18 and not steady else None
        cadence = next((c for c in FLOW_CADENCES if c[2] <= typical_gap <= c[3]), None)
        if not cadence and not twice:
            continue
        low_gap, high_gap = (12, 19) if twice else (cadence[2], cadence[3])
        if sum(low_gap <= gap <= high_gap for gap in gaps) / len(gaps) < 0.7:
            continue
        amount = int(_median([by_day[d] for d in posted[-3:]]))
        last = dates[-1]
        if twice:
            label, step = "Twice a month", ("twice", twice)
        elif cadence[4]:
            label, step = cadence[0], ("months", {"Monthly": 1, "Quarterly": 3}[cadence[4]], round(_median([d.day for d in dates[-3:]])))
        else:
            label, step = cadence[0], ("days", round(cadence[1]))
        nxt = step_flow(last, step)
        span = 15 if twice else (cadence[1])
        if (today - nxt).days > max(4, span * 0.35):
            continue  # it stopped coming
        flows.append(dict(name=merchant_key(rows[-1]["memo"]), memo=rows[-1]["memo"], amount=amount, cadence=label,
                          category=rows[-1].get("category"),
                          step=step, last=last.isoformat(), next=max(nxt, today).isoformat(), count=len(posted)))
    flows.sort(key=lambda f: (f["next"], f["name"]))
    return flows


def step_flow(day_value, step):
    """The date after ``day_value`` on a flow's schedule."""
    if step[0] == "days":
        return day_value + timedelta(days=step[1])
    if step[0] == "months":
        year, index = divmod(day_value.year * 12 + day_value.month - 1 + step[1], 12)
        return _on_day(year, index + 1, step[2])
    a, b = step[1]
    if day_value.day < a - 3:
        return _on_day(day_value.year, day_value.month, a)
    if day_value.day < b - 3:
        return _on_day(day_value.year, day_value.month, b)
    year, index = divmod(day_value.year * 12 + day_value.month, 12)
    return _on_day(year, index + 1, a)


def project_balance(start, events, today, days, floor=0):
    """Day-by-day balance from ``start`` (today's) through ``days`` days ahead. ``events`` are dicts with
    day (ISO), amount (signed) and anything else to show. Returns the events in order with the balance
    after each, one balance per day, the lowest point, and the first day it would go below ``floor``."""
    end = today + timedelta(days=days)
    ahead = sorted((e for e in events if today.isoformat() <= e["day"] <= end.isoformat()),
                   key=lambda e: (e["day"], -e["amount"]))  # money in before money out on the same day
    running, steps, by_day = start, [], {}
    for event in ahead:
        running += event["amount"]
        steps.append(dict(event, balance=running))
        by_day[event["day"]] = running
    series, current = [], start
    for i in range(days + 1):
        day = (today + timedelta(days=i)).isoformat()
        current = by_day.get(day, current)
        series.append((day, current))
    lowest = min(series, key=lambda s: (s[1], s[0]))
    below = next((s for s in series if s[1] < floor), None)
    return dict(steps=steps, series=series, low=lowest[1], low_day=lowest[0], end=series[-1][1],
                below=below[0] if below else None, below_amount=below[1] if below else None)
