"""Read the summary figures from a card or bank statement PDF.

Only the PDF's own text is used (no AI, no guessing): the closing date, the new or
closing balance, and the credit limit, found next to the labels issuers print on the
first pages. Whatever is found is shown to a person to check before it is recorded.
Scanned statements have no text, so nothing is found and the figures are typed in.
"""
import io
import logging
import re
from datetime import date, datetime

from pypdf import PdfReader
from pypdf.errors import PdfReadError

logging.getLogger("pypdf").setLevel(logging.ERROR)  # font-encoding notices are noise here

MAX_STATEMENT = 50_000_000
PAGES = 3  # the summary box is always near the start
TERMS_PAGES = 6  # the interest-rate table and promo list can be a few pages in

_AMOUNT = r"(-|\()?\s*\$?\s*(-)?\s*([0-9]{1,3}(?:,[0-9]{3})*|[0-9]+)(\.[0-9]{2})\)?\s*(CR\b)?"
_DATE = (r"([0-9]{1,2}/[0-9]{1,2}/(?:[0-9]{4}|[0-9]{2}))"
         r"|((?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.? +[0-9]{1,2},? +[0-9]{4})")
_GAP = r"[\s:.\-]{0,40}?"  # label and value may be split by spaces, dots, colons or a line break
# Limits are often printed in whole dollars ("Credit Limit $6,000"), so cents are optional there if a $ is shown.
_LIMIT = r"(?:\$\s*(?P<a>[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?P<ac>\.[0-9]{2})?|(?P<b>[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?P<bc>\.[0-9]{2}))"

BALANCE_LABELS = ("New Balance", "Statement Balance", "Closing Balance", "Ending Balance", "New Statement Balance")
CLOSING_LABELS = ("Statement Closing Date", "Closing Date", "Statement Date", "Statement Period Ending",
                  "Billing Cycle Closing Date", "New Balance as of")
PERIOD_LABELS = ("Billing Period", "Billing Cycle", "Statement Period", "Account Period")
LIMIT_LABELS = ("Credit Limit", "Total Credit Line", "Credit Line", "Total Credit Limit")


def pdf_text(payload, pages=PAGES):
    if not payload.startswith(b"%PDF-"):
        raise ValueError("Upload the statement as a PDF.")
    if len(payload) > MAX_STATEMENT:
        raise ValueError("Statement PDFs can be up to 50 MB.")
    try:
        reader = PdfReader(io.BytesIO(payload))
        if reader.is_encrypted and not reader.decrypt(""):
            raise ValueError("This PDF is password-protected. Save an unprotected copy and upload that.")
        return "\n".join((page.extract_text() or "") for page in reader.pages[:pages])
    except (PdfReadError, ValueError) as exc:
        if isinstance(exc, ValueError) and "password" in str(exc):
            raise
        raise ValueError("That PDF could not be read.") from exc


def _cents(match):
    open_minus, inner_minus, whole, frac, credit = match.groups()
    value = int(whole.replace(",", "")) * 100 + int(frac[1:])
    return -value if (open_minus or inner_minus or credit) else value


def _date(text):
    text = text.strip().replace("Sept", "Sep").replace(".", "")
    for fmt in ("%m/%d/%Y", "%m/%d/%y", "%b %d, %Y", "%b %d %Y", "%B %d, %Y", "%B %d %Y"):
        try:
            return datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def _after(text, labels, pattern):
    """The first ``pattern`` (with named groups) printed right after any of ``labels``."""
    for name in labels:
        found = re.search(re.escape(name) + _GAP + pattern, text, re.I)
        if found:
            return found
    return None


def read_statement(payload):
    """Return dict(ending, closing, credit_limit, has_text). ``closing`` is the balance as
    printed (positive = owed on a card); any value not found is None."""
    text = re.sub(r"[ \t\u00a0]+", " ", pdf_text(payload))
    result = dict(ending=None, closing=None, credit_limit=None, has_text=bool(text.strip()))
    amount, when = f"(?P<v>{_AMOUNT})", f"(?P<v>{_DATE})"
    found = _after(text, BALANCE_LABELS, amount)
    if found:
        result["closing"] = _cents(re.match(_AMOUNT, found.group("v")))
    found = _after(text, CLOSING_LABELS, when)
    if found:
        result["ending"] = _date(found.group("v"))
    if not result["ending"]:  # "Billing Period 10/05/2026 - 11/04/2026": the period ends on the second date
        found = _after(text, PERIOD_LABELS,  # also "31 Day Billing Cycle from 12/17/2025 to 01/16/2026"
                       f"(?:from{_GAP})?(?:{_DATE}){_GAP}(?:to|through|-|–)?{_GAP}(?P<v>{_DATE})")
        if found:
            result["ending"] = _date(found.group("v"))
    found = _after(text, LIMIT_LABELS, _LIMIT)
    if found:
        whole, frac = (found.group("a"), found.group("ac")) if found.group("a") else (found.group("b"), found.group("bc"))
        result["credit_limit"] = int(whole.replace(",", "")) * 100 + (int(frac[1:]) if frac else 0)
    if result["ending"] and result["ending"] > date.today().isoformat():
        result["ending"] = None
    return result


# --- Terms for the debt payoff plan ------------------------------------------------------
MINIMUM_LABELS = ("Total Minimum Payment Due", "Minimum Payment Due", "Minimum Amount Due", "Minimum Payment")
DUE_LABELS = ("Payment Due Date", "Due Date")
# The purchase rate in the "Interest Charge Calculation" table, e.g. "Purchases 29.99% (v)".
_APR = (r"(?:Standard Purch(?:ases?)?|Purchases?(?: APR)?|Annual Percentage Rate(?: \(APR\))?(?: for Purchases)?)"
        r"[^%\n]{0,60}?(?<![0-9.])([0-9]{1,2}\.[0-9]{2})\s?%")
# Promo end dates: "Expires 06/15/2027", "Promotion Expiration Date: Jun 15, 2027", "Pay in full by 06/15/2027".
_PROMO_END = (r"(?:Expir(?:es|ation Date|ation)|Promo(?:tion(?:al)?)? (?:End|Expiration) Date|Promotion Ends"
              r"|Pay(?: the promotional balance)? in full by|Must be paid in full by)")
_DEFERRED = re.compile(r"deferred interest|no interest if paid in full|if paid in full", re.I)


def read_terms(payload):
    """Return dict(apr_bp, minimum, due, promos, deferred) from a card or loan statement.

    ``apr_bp`` is the purchase APR in hundredths of a percent (29.99% = 2999), ``minimum`` the
    minimum payment in cents, ``due`` the payment due date, and ``promos`` lists dict(ends, balance)
    for promotional balances found next to an end date. Anything not found is None or empty; like
    the balance, every value is shown to a person to check before it's used."""
    text = re.sub(r"[ \t\u00a0]+", " ", pdf_text(payload, TERMS_PAGES))
    result = dict(apr_bp=None, minimum=None, due=None, promos=[], deferred=bool(_DEFERRED.search(text)))
    found = _after(text, MINIMUM_LABELS, f"(?P<v>{_AMOUNT})")
    if found:
        result["minimum"] = max(0, _cents(re.match(_AMOUNT, found.group("v"))))
    found = _after(text, DUE_LABELS, f"(?P<v>{_DATE})")
    if found:
        result["due"] = _date(found.group("v"))
    found = re.search(_APR, text, re.I)
    if found and 0 < float(found.group(1)) < 80:
        result["apr_bp"] = round(float(found.group(1)) * 100)
    seen = set()
    for line in text.splitlines():
        ends = re.search(_PROMO_END + _GAP + f"(?P<v>{_DATE})", line, re.I)
        if not ends or not _date(ends.group("v")):
            continue
        rest = line[:ends.start()] + " " + line[ends.end():]
        amounts = [_cents(m) for m in re.finditer(_AMOUNT, rest) if m.group(0).strip().startswith(("$", "-", "("))
                   or "$" in m.group(0)]
        balance = amounts[-1] if amounts else None
        key = (_date(ends.group("v")), balance)
        if key not in seen and balance and balance > 0:
            seen.add(key)
            result["promos"].append(dict(ends=key[0], balance=balance))
    # Synchrony-style "Promotional Purchase Summary" rows: purchase date, "$amount/description", then the
    # promotional balance, deferred interest so far and the expiration date ("Paid Off" once it's cleared).
    money = r"\$[0-9]{1,3}(?:,[0-9]{3})*\.[0-9]{2}"
    for row in re.finditer(rf"^\s*(?:{_DATE})\s+{money}\s*/\s*(?P<what>[^$\n]+?)\s+(?P<bal>{money})\s+{money}\s+(?P<ends>{_DATE})\s*$",
                           text, re.M):
        ends, balance = _date(row.group("ends")), _cents(re.match(_AMOUNT, row.group("bal")))
        if ends and balance > 0 and (ends, balance) not in seen:
            seen.add((ends, balance))
            result["promos"].append(dict(ends=ends, balance=balance,
                                         deferred=not re.search(r"equal monthly|reduced apr", row.group("what"), re.I)))
    result["promos"] = result["promos"][:8]
    return result
