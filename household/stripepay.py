"""Take invoice payments through Stripe payment links.

The client pays on Stripe's own page, so card and bank numbers never reach this app. The app only
makes outgoing calls (create a link, turn one off, ask whether it was paid), so it needs no public
address or webhook. A restricted key is enough: see Business → Payments for the permissions.
"""
import base64
import json
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request

API = "https://api.stripe.com/v1/"
VERSION = "2024-06-20"
TIMEOUT = 25
KEY = re.compile(r"(?:sk|rk)_(test|live)_[A-Za-z0-9]{10,250}")
METHODS = {"both": ("us_bank_account", "card"), "bank": ("us_bank_account",), "card": ("card",)}


class StripeError(ValueError):
    pass


def key_mode(key):
    """'test' or 'live' for a secret or restricted key, None for anything else (such as a pk_ key)."""
    found = KEY.fullmatch(key or "")
    return found.group(1) if found else None


def call(key, method, path, params=(), idempotency=None):
    data = urllib.parse.urlencode(list(params))
    url = API + path + ("?" + data if method == "GET" and data else "")
    headers = {"Authorization": "Basic " + base64.b64encode(f"{key}:".encode()).decode(),
               "Stripe-Version": VERSION, "User-Agent": "household-finance"}
    if idempotency:
        headers["Idempotency-Key"] = idempotency
    request = urllib.request.Request(url, method=method, headers=headers,
                                     data=data.encode() if method == "POST" else None)
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT, context=ssl.create_default_context()) as response:
            return json.loads(response.read(5_000_000))
    except urllib.error.HTTPError as exc:
        try:
            message = json.loads(exc.read(100_000))["error"]["message"]
        except (ValueError, KeyError, TypeError):
            message = f"HTTP {exc.code}"
        if exc.code == 401:
            message = "the key was rejected. Check it under Business → Payments"
        raise StripeError(f"Stripe said: {str(message)[:300]}") from exc
    except (OSError, ValueError) as exc:
        raise StripeError("Couldn't reach Stripe. Try again in a few minutes.") from exc


def check(key):
    """Raise StripeError unless the key can read what the app reads."""
    call(key, "GET", "payment_links", [("limit", 1)])
    call(key, "GET", "checkout/sessions", [("limit", 1)])


def create_link(key, invoice, name, amount, methods, attempt):
    """A payment link for one invoice that can be paid once. Returns (id, url)."""
    price = call(key, "POST", "prices", [
        ("currency", "usd"), ("unit_amount", amount), ("product_data[name]", name[:200]),
        ("metadata[invoice]", invoice)], f"price-{invoice}-{attempt}")
    params = [("line_items[0][price]", price["id"]), ("line_items[0][quantity]", 1),
              ("restrictions[completed_sessions][limit]", 1), ("metadata[invoice]", invoice),
              ("payment_intent_data[metadata][invoice]", invoice)]
    params += [(f"payment_method_types[{i}]", m) for i, m in enumerate(METHODS[methods])]
    link = call(key, "POST", "payment_links", params, f"link-{invoice}-{attempt}")
    if not str(link.get("url", "")).startswith("https://"):
        raise StripeError("Stripe returned an unexpected payment link.")
    return link["id"], link["url"]


def turn_off(key, link):
    call(key, "POST", f"payment_links/{urllib.parse.quote(link, safe='')}", [("active", "false")])


def outcome(key, link):
    """What happened with a link: dict(state=...), where state is '', 'processing', 'failed', 'returned' or
    'paid'. A paid one also has reference, amount, fee (None until Stripe knows it), method and created."""
    sessions = call(key, "GET", "checkout/sessions", [
        ("payment_link", link), ("limit", 100),
        ("expand[]", "data.payment_intent.latest_charge.balance_transaction")])["data"]
    state = ""
    for session in sessions:
        if session.get("status") != "complete":
            continue
        intent = session.get("payment_intent") or {}
        charge = intent.get("latest_charge") or {}
        if session.get("payment_status") == "paid":
            kept = session["amount_total"] - (charge.get("amount_refunded") or 0)
            if charge.get("disputed") or kept <= 0:
                return dict(state="returned", reference=intent["id"])
            balance = charge.get("balance_transaction") or {}
            details = charge.get("payment_method_details") or {}
            return dict(state="paid", reference=intent["id"], amount=kept, fee=balance.get("fee"),
                        method="Bank transfer (Stripe)" if details.get("type") == "us_bank_account" else "Card (Stripe)",
                        created=charge.get("created") or session["created"])
        state = "failed" if intent.get("status") in ("requires_payment_method", "canceled") else "processing"
    return dict(state=state)
