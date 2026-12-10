"""Take invoice payments on a PayPal invoice page, where clients can pay with PayPal, Venmo, a card or their bank.

Works like stripepay.py: only outgoing calls, and the client pays on PayPal's own page. PayPal's Invoicing API
fits that because PayPal collects the money itself (its checkout API needs a website the client comes back to).
PayPal is told not to email anyone: the link goes in this app's own invoice email.
"""
import base64
import json
import re
import secrets
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

HOSTS = {"live": "https://api-m.paypal.com/", "test": "https://api-m.sandbox.paypal.com/"}
TIMEOUT = 25
PART = re.compile(r"[A-Za-z0-9_-]{20,200}")
QUIET = {"send_to_recipient": False, "send_to_invoicer": False}
WAITING = ("DRAFT", "SENT", "SCHEDULED", "UNPAID", "SHARED")
GONE = ("CANCELLED", "AUTO_CANCELLED")
REFUNDED = ("REFUNDED", "MARKED_AS_REFUNDED", "REFUNDED_EXTERNAL")
PAID = ("PAID", "PARTIALLY_PAID", "MARKED_AS_PAID", "PAID_EXTERNAL", "PARTIALLY_REFUNDED")
METHODS = {"BANK_TRANSFER": "Bank transfer (PayPal)", "CREDIT_CARD": "Card (PayPal)", "DEBIT_CARD": "Card (PayPal)"}
INVOICING = "https://uri.paypal.com/services/invoicing"
_tokens = {}  # key: (token, when to stop using it, what PayPal lets it do, seconds PayPal said it had left)


class PayPalError(ValueError):
    """``code`` is the HTTP status when PayPal answered, None when it couldn't be reached."""
    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


def pack(mode, client, secret):
    """The app's credentials as one string to encrypt, or None if they don't look like PayPal's."""
    return f"paypal:{mode}:{client}:{secret}" if mode in HOSTS and PART.fullmatch(client) and PART.fullmatch(secret) else None


def _send(url, method, headers, data=None):
    request = urllib.request.Request(url, method=method, data=data, headers={"User-Agent": "household-finance", **headers})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT, context=ssl.create_default_context()) as response:
            return json.loads(response.read(5_000_000) or b"{}")
    except urllib.error.HTTPError as exc:
        try:
            body = json.loads(exc.read(100_000))
            name = str(body.get("name") or "")[:60]
            details = [d.get("description") or d.get("issue") for d in body.get("details") or []]
            message = next((d for d in details if d), None) or body.get("message") or body.get("error_description")
        except (ValueError, AttributeError, TypeError):
            message, name = None, ""
        if exc.code == 401:
            message = "the client ID and secret were rejected. Check them, and that Practice or Live matches, under Business → Payments"
        elif exc.code == 403:
            message = f"that isn't allowed ({': '.join(p for p in (name, str(message or '')[:200]) if p) or 'no reason given'})"
        raise PayPalError(f"PayPal said: {str(message or f'HTTP {exc.code}')[:300]}", exc.code) from exc
    except (OSError, ValueError) as exc:
        raise PayPalError("Couldn't reach PayPal. Try again in a few minutes.") from exc


def _token(key):
    token, until, *_ = _tokens.get(key, (None, 0))
    if time.time() < until:
        return token
    _, mode, client, secret = key.split(":")
    answer = _send(HOSTS[mode] + "v1/oauth2/token", "POST", {
        "Authorization": "Basic " + base64.b64encode(f"{client}:{secret}".encode()).decode(),
        "Content-Type": "application/x-www-form-urlencoded"}, b"grant_type=client_credentials")
    if not answer.get("access_token"):
        raise PayPalError("PayPal didn't accept the sign-in. Try again in a few minutes.")
    left = int(answer.get("expires_in") or 0)
    _tokens[key] = answer["access_token"], time.time() + left - 120, str(answer.get("scope") or "").split(), left
    return answer["access_token"]


def call(key, method, path, body=None):
    headers = {"Authorization": f"Bearer {_token(key)}", "Content-Type": "application/json", "Prefer": "return=representation"}
    try:
        return _send(HOSTS[key.split(":")[1]] + path, method, headers, None if body is None else json.dumps(body).encode())
    except PayPalError as exc:
        if exc.code == 401:
            _tokens.pop(key, None)  # a token can be withdrawn early; the next call signs in again
        raise


def check(key):
    """Raise PayPalError unless the credentials work and can use invoices."""
    _tokens.pop(key, None)
    try:
        call(key, "GET", "v2/invoicing/invoices?page=1&page_size=1")
    except PayPalError as exc:
        if exc.code != 403 or key not in _tokens:  # refused before or while signing in
            raise
        _, _, allowed, left = _tokens.pop(key)
        place = "Live" if key.split(":")[1] == "live" else "Sandbox"
        if allowed and INVOICING not in allowed:
            # PayPal can hand back an earlier sign-in, with what the app was allowed to do at that time.
            hours = max(1, -(-left // 3600))
            raise PayPalError(f"The ID and secret work, but PayPal hasn't given this app Invoicing yet. Check that Invoicing is on and saved for "
                              f"this app under {place}. If it is, PayPal may still be using the app's earlier permissions: try again in about "
                              f"{hours} hour{'s' if hours != 1 else ''}, or create a new {place} app with Invoicing on and use its ID and secret.", 403) from exc
        raise PayPalError((f"The ID and secret work and the app has Invoicing, but {exc}. " if allowed else f"The ID and secret work, but {exc}. ")
                          + "Check that it's a PayPal Business account with its email confirmed and nothing waiting for you in PayPal.", 403) from exc


def _cents(money):
    """PayPal's {'currency_code': 'USD', 'value': '300.00'} in cents. 0 when missing."""
    if not money:
        return 0
    try:
        if money.get("currency_code", "USD") != "USD":
            raise PayPalError("PayPal reported a payment that isn't in US dollars. Record it by hand.")
        return int((Decimal(money["value"]) * 100).to_integral_value())
    except (KeyError, TypeError, InvalidOperation):
        raise PayPalError("PayPal sent an amount the app couldn't read.") from None


def _path(link):
    return "v2/invoicing/invoices/" + urllib.parse.quote(link, safe="")


def create_link(key, number, name, amount):
    """A PayPal invoice page for one invoice, payable once and in full. Returns (id, url)."""
    made = call(key, "POST", "v2/invoicing/invoices", {
        # PayPal wants its invoice numbers kept apart, and a changed balance needs a second page.
        "detail": {"currency_code": "USD", "invoice_number": f"{number[:19]}-{secrets.token_hex(2)}", "reference": number[:120],
                   "payment_term": {"term_type": "NO_DUE_DATE"}},
        "items": [{"name": name[:200], "quantity": "1", "unit_of_measure": "AMOUNT",
                   "unit_amount": {"currency_code": "USD", "value": f"{amount // 100}.{amount % 100:02d}"}}],
        "configuration": {"allow_tip": False, "partial_payment": {"allow_partial_payment": False}}})
    link = made.get("id") or str(made.get("href", "")).rstrip("/").rsplit("/", 1)[-1]
    if not re.fullmatch(r"[A-Za-z0-9-]{5,40}", link):
        raise PayPalError("PayPal returned an unexpected invoice.")
    call(key, "POST", _path(link) + "/send", QUIET)
    page = call(key, "GET", _path(link))
    url = ((page.get("detail") or {}).get("metadata") or {}).get("recipient_view_url") or ""
    place = urllib.parse.urlsplit(url)
    trusted = place.scheme == "https" and (place.hostname == "paypal.com" or (place.hostname or "").endswith(".paypal.com"))
    if not trusted or _cents(page.get("due_amount") or (page.get("amount"))) != amount:
        turn_off(key, link)  # such as tax added by the PayPal account's own settings
        raise PayPalError("PayPal's page didn't match the invoice, so it was canceled. Check for automatic tax or "
                          "shipping in your PayPal invoice settings.")
    return link, url


def turn_off(key, link):
    try:
        call(key, "POST", _path(link) + "/cancel", QUIET)
    except PayPalError:
        if call(key, "GET", _path(link)).get("status") not in GONE:  # already canceled is fine
            raise


def _fee(key, payment, paid_on):
    """(status, PayPal's fee in cents) for a payment. Either is None when PayPal won't say."""
    status = None
    try:
        capture = call(key, "GET", "v2/payments/captures/" + urllib.parse.quote(payment, safe=""))
        status = capture.get("status")
        fee = (capture.get("seller_receivable_breakdown") or {}).get("paypal_fee")
        if fee:
            return status, _cents(fee)
    except PayPalError as exc:
        if exc.code is None:
            raise
    try:  # needs Transaction search turned on for the app, and lags by a few hours
        day = date.fromisoformat(paid_on)
        found = call(key, "GET", "v1/reporting/transactions?" + urllib.parse.urlencode(dict(
            transaction_id=payment, fields="transaction_info", start_date=f"{day - timedelta(days=2)}T00:00:00Z",
            end_date=f"{day + timedelta(days=3)}T00:00:00Z"))).get("transaction_details") or []
        for row in found:
            info = row.get("transaction_info") or {}
            if info.get("transaction_id") == payment and info.get("fee_amount"):
                return status, abs(_cents(info["fee_amount"]))
    except PayPalError as exc:
        if exc.code is None:
            raise
    return status, None


def outcome(key, link):
    """What happened with a page, as stripepay.outcome says it, plus 'canceled' for one turned off at PayPal.
    The reference is the page's own id, so a payment is only ever recorded once."""
    page = call(key, "GET", _path(link))
    status = page.get("status")
    if status in WAITING:
        return dict(state="")
    if status in GONE:
        return dict(state="canceled")
    if status == "PAYMENT_PENDING":
        return dict(state="processing")
    if status in REFUNDED:
        return dict(state="returned", reference=link)
    if status not in PAID:
        raise PayPalError(f"PayPal reported a status the app doesn't know ({str(status)[:40]}). Check the invoice in PayPal.")
    payments = page.get("payments") or {}
    rows = payments.get("transactions") or []
    amount = _cents(payments.get("paid_amount")) or sum(_cents(r.get("amount")) for r in rows)
    kept = amount - _cents((page.get("refunds") or {}).get("refund_amount"))
    if amount <= 0:
        raise PayPalError("PayPal says an invoice is paid but not how much. Check it in PayPal.")
    if kept <= 0:
        return dict(state="returned", reference=link)
    first = rows[0] if rows else {}
    paid_on = str(first.get("payment_date") or "")[:10]
    try:
        date.fromisoformat(paid_on)
    except ValueError:
        paid_on = date.today().isoformat()
    online = [r for r in rows if r.get("type") != "EXTERNAL" and r.get("payment_id")]
    fees = []
    for row in online:
        state, part = _fee(key, row["payment_id"], paid_on)
        if state in ("DECLINED", "FAILED"):
            return dict(state="returned", reference=link)
        if state == "PENDING":
            return dict(state="processing")
        fees.append(part)
    # Marked paid by hand in PayPal: no fee. Any fee PayPal won't say yet: not known.
    fee = None if None in fees or not rows else sum(fees)
    return dict(state="paid", reference=link, amount=kept, fee=fee, paid_on=paid_on,
                method=METHODS.get(first.get("method"), "PayPal online") if online or not rows else "Recorded in PayPal")
