"""Read-only bank sync through SimpleFIN Bridge (https://beta-bridge.simplefin.org).

SimpleFIN connects to thousands of US banks, card issuers and lenders (via MX) and
exposes balances and transactions over a tiny read-only HTTP API. The household
creates a *setup token* on the SimpleFIN site, pastes it here once, and the app
exchanges it for an *access URL* that it stores encrypted. No bank passwords ever
touch this app.
"""
import base64
import binascii
import json
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

TIMEOUT = 40
WINDOW_DAYS = 45  # SimpleFIN asks for at most 45 days per request


class SimpleFINError(ValueError):
    pass


def _context():
    return ssl.create_default_context()


def claim(setup_token):
    """Exchange a one-time setup token for a long-lived access URL."""
    try:
        claim_url = base64.b64decode(setup_token.strip(), validate=True).decode()
    except (binascii.Error, UnicodeDecodeError) as exc:
        raise SimpleFINError("That does not look like a SimpleFIN setup token.") from exc
    parsed = urllib.parse.urlparse(claim_url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise SimpleFINError("The setup token must point to an HTTPS SimpleFIN server.")
    request = urllib.request.Request(claim_url, method="POST", data=b"",
                                     headers={"Content-Length": "0", "User-Agent": "household-finance"})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT, context=_context()) as response:
            access_url = response.read(4096).decode().strip()
    except urllib.error.HTTPError as exc:
        raise SimpleFINError("SimpleFIN rejected the token. Setup tokens work only once; create a new one.") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise SimpleFINError(f"Could not reach SimpleFIN: {_reason(exc)}.") from exc
    if not urllib.parse.urlparse(access_url).scheme == "https":
        raise SimpleFINError("SimpleFIN returned an unexpected response.")
    return access_url


def _reason(exc):
    """Why a request failed, in plain words, so a failed sync says more than "couldn't reach"."""
    cause = getattr(exc, "reason", exc)
    if isinstance(cause, (TimeoutError, socket.timeout)) or "timed out" in str(cause):
        return f"it didn't answer within {TIMEOUT} seconds (SimpleFIN was slow or busy)"
    if isinstance(cause, socket.gaierror):
        return "its address couldn't be looked up (DNS problem on the server)"
    if isinstance(cause, ConnectionRefusedError):
        return "the connection was refused"
    if isinstance(cause, ssl.SSLError):
        return f"the secure connection failed ({cause})"
    return f"{cause}"[:200] or "network error"


def _get(access_url, params):
    parsed = urllib.parse.urlparse(access_url)
    netloc = parsed.hostname + (f":{parsed.port}" if parsed.port else "")
    base = urllib.parse.urlunparse((parsed.scheme, netloc, parsed.path.rstrip("/") + "/accounts", "", "", ""))
    url = base + "?" + urllib.parse.urlencode(params)
    token = base64.b64encode(f"{urllib.parse.unquote(parsed.username or '')}:"
                             f"{urllib.parse.unquote(parsed.password or '')}".encode()).decode()
    request = urllib.request.Request(url, headers={"Authorization": f"Basic {token}",
                                                   "User-Agent": "household-finance"})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT, context=_context()) as response:
            return json.loads(response.read(20_000_000))
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise SimpleFINError("SimpleFIN access was revoked. Connect again with a new setup token.") from exc
        if exc.code == 402:
            raise SimpleFINError("The SimpleFIN subscription needs payment.") from exc
        raise SimpleFINError(f"SimpleFIN returned HTTP {exc.code}.") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise SimpleFINError(f"Could not reach SimpleFIN: {_reason(exc)}.") from exc
    except json.JSONDecodeError as exc:
        raise SimpleFINError("SimpleFIN returned an unreadable response.") from exc


def _to_cents(raw):
    try:
        return int((Decimal(str(raw)) * 100).quantize(Decimal(1)))
    except (InvalidOperation, ValueError, TypeError):
        return None


def _iso(timestamp):
    return datetime.fromtimestamp(int(timestamp), tz=timezone.utc).astimezone().date().isoformat()


ERROR_ADVICE = {
    "con.auth": "the bank sign-in needs attention. Sign in to the SimpleFIN website and fix this connection",
    "act.failed": "SimpleFIN couldn't get this account's data",
    "act.missingdata": "SimpleFIN got only part of this account's data",
    "gen.auth": "SimpleFIN access needs attention. Connect again with a new setup token",
}


def describe_error(error, banks=None, names=None):
    """One readable line for a SimpleFIN version 2 error: which bank and account, and what to do.
    ``banks`` maps conn_id to bank name, ``names`` maps account id to account name."""
    code = str(error.get("code") or "")
    message = " ".join(str(error.get("msg") or "").split())
    where = [part for part in ((banks or {}).get(str(error.get("conn_id"))),
                               (names or {}).get(str(error.get("account_id")))) if part]
    advice = next((text for prefix, text in ERROR_ADVICE.items() if code.startswith(prefix)), "")
    text = advice or message or code or "SimpleFIN reported a problem"
    if advice and message and message.casefold() not in advice.casefold():
        text += f" ({message})"
    return (" · ".join(where) + ": " if where else "") + text[:300]


def fetch(access_url, start, end=None):
    """Return (accounts, errors). ``start``/``end`` are dates. Each account is a dict with
    id, name, org, currency, balance (cents), available (cents or None), balance_date,
    transactions [(id, posted ISO date, description, amount cents)] and pending
    [(id, ISO date or None, description, amount cents)]. Pending items are only shown,
    never recorded, because the bank may still change or drop them."""
    end = end or date.today()
    accounts, errors = {}, []
    window_start = start
    while window_start <= end:
        window_end = min(end, window_start + timedelta(days=WINDOW_DAYS))
        params = {"start-date": int(time.mktime(window_start.timetuple())),
                  "end-date": int(time.mktime((window_end + timedelta(days=1)).timetuple()))}
        params["pending"] = 1
        params["version"] = 2
        payload = _get(access_url, params)
        banks = {str(c.get("conn_id")): str(c.get("org_name") or c.get("name") or "")
                 for c in payload.get("connections") or [] if c.get("conn_id")}
        names = {str(a.get("id")): str(a.get("name") or "") for a in payload.get("accounts") or []}
        errors.extend(str(e)[:300] for e in payload.get("errors") or [] if e)
        errors.extend(describe_error(e, banks, names) for e in payload.get("errlist") or [] if isinstance(e, dict))
        for raw in payload.get("accounts", []):
            org = raw.get("org") or {}
            account = accounts.setdefault(raw["id"], {
                "id": raw["id"],
                "name": str(raw.get("name") or "Account")[:120],
                "org": str(org.get("name") or org.get("domain") or banks.get(str(raw.get("conn_id")))
                           or "Bank")[:120],
                "currency": raw.get("currency", "USD"),
                "transactions": {},
                "pending": {},
            })
            account["balance"] = _to_cents(raw.get("balance"))
            account["available"] = _to_cents(raw.get("available-balance"))
            account["balance_date"] = _iso(raw["balance-date"]) if raw.get("balance-date") else end.isoformat()
            # When SimpleFIN last got this account's data from the bank (it refreshes about once a day).
            account["refreshed"] = (datetime.fromtimestamp(int(raw["balance-date"]), tz=timezone.utc).isoformat()
                                    if raw.get("balance-date") else None)
            for txn in raw.get("transactions", []):
                amount = _to_cents(txn.get("amount"))
                if amount is None or not txn.get("id"):
                    continue
                description = " ".join(str(txn.get(key) or "") for key in ("payee", "description")
                                       if txn.get(key)) or str(txn.get("memo") or "Transaction")
                if txn.get("payee") and txn.get("description") and \
                        str(txn["payee"]).casefold() in str(txn["description"]).casefold():
                    description = str(txn["description"])
                if txn.get("pending"):
                    when = txn.get("transacted_at") or txn.get("posted")
                    account["pending"][str(txn["id"])] = (
                        str(txn["id"])[:240], _iso(when) if when else None, description.strip()[:500], amount)
                elif txn.get("posted"):
                    account["transactions"][str(txn["id"])] = (
                        str(txn["id"])[:240], _iso(txn["posted"]), description.strip()[:500], amount)
        window_start = window_end + timedelta(days=1)
    result = []
    for account in accounts.values():
        account["transactions"] = sorted(account["transactions"].values(), key=lambda t: t[1])
        account["pending"] = sorted(account["pending"].values(), key=lambda t: (t[1] or "", t[0]), reverse=True)
        result.append(account)
    return result, sorted(set(errors))


def describe_access(access_url):
    host = urllib.parse.urlparse(access_url).hostname or "SimpleFIN"
    return host
