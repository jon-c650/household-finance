"""Text questions for the household's AI service (Ollama or Claude).

Everything here returns structured JSON checked against a schema, and every caller
treats a failure as "no suggestion": the app keeps working without AI.
"""
import json
import re
import logging

from . import receipts
from .finance import CATEGORIES

log = logging.getLogger(__name__)


def call_json(service, prompt, schema, timeout=90, max_tokens=1024):
    """Ask one AI service for JSON matching ``schema``. ``service`` has kind, url, model, secret
    and optionally context (Ollama's num_ctx).

    ``max_tokens`` caps how long the answer may be. Every expected answer fits well inside it;
    a model that starts looping is cut off in seconds instead of running the GPU for minutes."""
    if service["kind"] == "ollama":
        result = receipts.ollama_chat(service["url"], {
            "model": service["model"],
            "stream": False,
            "format": schema,
            "options": receipts.ollama_options(service.get("context"), temperature=0, num_predict=max_tokens),
            "messages": [{"role": "user", "content": prompt}],
        }, token=service.get("secret"), timeout=timeout)
        try:
            return json.loads((result.get("message") or {}).get("content") or "{}")
        except json.JSONDecodeError as exc:
            raise RuntimeError("The AI's answer was cut off or unreadable.") from exc
    client = receipts._claude_client(service.get("secret"), timeout=float(timeout))
    response = client.beta.messages.create(
        model=service["model"] or receipts.DEFAULT_CLAUDE_MODEL,
        max_tokens=max(max_tokens, 2048),
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        output_config={"effort": "low", "format": {"type": "json_schema", "schema": schema}},
        messages=[{"role": "user", "content": prompt}],
    )
    if response.stop_reason in ("refusal", "max_tokens"):
        raise RuntimeError(f"Claude stopped early ({response.stop_reason}).")
    return json.loads(next(block.text for block in response.content if block.type == "text"))


# --- Categories for bank transactions ---------------------------------------------------
SPENDABLE = [c for c in CATEGORIES if c != "Uncategorized"]

CATEGORY_SCHEMA = {
    "type": "object",
    "properties": {"results": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "i": {"type": "integer"},
            "category": {"type": "string", "enum": SPENDABLE},
            "merchant": {"type": "string"},
        },
        "required": ["i", "category", "merchant"],
    }}},
    "required": ["results"],
}

CATEGORY_PROMPT = """You categorize transactions for a US household budget.
For each numbered bank description below, give:
- category: exactly one of {categories}
- merchant: a short, readable merchant name (e.g. "SQ *BLUE BOTTLE COF 1234" -> "Blue Bottle Coffee", "AMZN Mktp US*2K4" -> "Amazon").
Money coming in (positive) from an employer is Income; payments to a credit card, transfers between own accounts and savings deposits are Transfer.
Each line says which kind of account it is in. In a Retirement or Investment account, contributions, employer matches, rollovers,
dividends and gains are Transfer (the household's own savings moving, not spendable income); plan or fund fees there are Interest & fees.
Pharmacies, doctors, dentists and opticians are Health. If unsure, pick the most likely category; use Other only when nothing fits.

{lines}"""


LOCKED_SAVINGS = ("Retirement", "Investment")  # money in these accounts can't be spent, so it's never Income


def suggest_categories(service, rows):
    """rows: [(description, amount_cents, account_kind)] -> {description: (category, merchant)}."""
    if not rows:
        return {}
    lines = "\n".join(f"{i}. {memo} ({'+' if amount > 0 else '-'}${abs(amount) / 100:.2f}) [{kind or 'unknown'} account]"
                      for i, (memo, amount, kind) in enumerate(rows, start=1))
    answer = call_json(service, CATEGORY_PROMPT.format(categories=", ".join(SPENDABLE), lines=lines), CATEGORY_SCHEMA,
                       max_tokens=200 + 40 * len(rows))
    found = {}
    for item in answer.get("results", []):
        try:
            memo = rows[int(item["i"]) - 1][0]
        except (KeyError, IndexError, TypeError, ValueError):
            continue
        category = item.get("category")
        if category == "Income" and rows[int(item["i"]) - 1][2] in LOCKED_SAVINGS:
            category = "Transfer"
        if category in SPENDABLE:
            found[memo] = (category, str(item.get("merchant") or "").strip()[:80])
    return found


# --- FSA / HRA eligibility ---------------------------------------------------------------
ELIGIBILITY_SCHEMA = {
    "type": "object",
    "properties": {"items": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "i": {"type": "integer"},
            "eligible": {"type": "boolean"},
            "reason": {"type": "string"},
        },
        "required": ["i", "eligible", "reason"],
    }}},
    "required": ["items"],
}

ACCOUNT_RULES = {
    "Health FSA": "a US Health FSA: eligible are medical care, prescriptions, over-the-counter medicines, "
                  "menstrual products, first aid, medical devices and supplies, dental, vision and contact lens "
                  "supplies. Not eligible: cosmetics, general toiletries, vitamins for general health, food, household goods.",
    "Limited-purpose FSA": "a US Limited-purpose FSA: only dental and vision care and supplies are eligible "
                           "(cleanings, fillings, glasses, contacts, contact solution). Medicines and other medical items are not.",
    "Dependent care FSA": "a US Dependent care FSA: only care for a child under 13 or a dependent adult so the "
                          "parents can work (daycare, preschool, after-school care, day camp). Goods and supplies are not eligible.",
    "HRA": "a US HRA: assume the same eligibility as a Health FSA.",
}

ELIGIBILITY_PROMPT = """Decide which receipt items are eligible for {rules}
Store: {merchant}
Items:
{lines}
Mark each numbered item eligible true or false with a reason of a few words. Be conservative when unsure."""


def check_eligibility(service, kind, merchant, items):
    """items: [{description, amount}] -> [{description, amount, eligible, reason}]."""
    usable = [item for item in items if item.get("description")]
    if not usable:
        return []
    lines = "\n".join(f"{i}. {item['description']}" + (f" (${item['amount'] / 100:.2f})" if item.get("amount") else "")
                      for i, item in enumerate(usable, start=1))
    answer = call_json(service, ELIGIBILITY_PROMPT.format(rules=ACCOUNT_RULES.get(kind, ACCOUNT_RULES["Health FSA"]),
                                                          merchant=merchant or "unknown", lines=lines), ELIGIBILITY_SCHEMA,
                       max_tokens=200 + 50 * len(usable))
    verdicts = {}
    for row in answer.get("items", []):
        try:
            verdicts[int(row["i"])] = (bool(row["eligible"]), str(row.get("reason") or "")[:120])
        except (KeyError, TypeError, ValueError):
            continue
    return [dict(item, eligible=verdicts.get(i, (False, "No answer"))[0], reason=verdicts.get(i, (False, "No answer"))[1])
            for i, item in enumerate(usable, start=1)]


def eligible_amount(checked, receipt_total, receipt_tax):
    """Sum of eligible items plus their share of sales tax. None if it can't be worked out."""
    priced = [item for item in checked if item.get("amount")]
    if not priced or len(priced) != len(checked):
        return None
    eligible = sum(item["amount"] for item in priced if item["eligible"])
    subtotal = sum(item["amount"] for item in priced)
    if eligible == 0:
        return 0
    if receipt_tax and subtotal:
        eligible += round(receipt_tax * eligible / subtotal)
    if receipt_total:
        eligible = min(eligible, receipt_total)
    return eligible


# --- Questions in plain English -----------------------------------------------------------
# The AI only turns the question into filters. Every number shown comes from the ledger.
INTENTS = ["total", "breakdown", "transactions", "largest", "compare"]
GROUPS = ["category", "merchant", "month", "account"]

QUESTION_SCHEMA = {
    "type": "object",
    "properties": {
        "understood": {"type": "boolean", "description": "false if this is not a question about the household's money"},
        "intent": {"type": "string", "enum": INTENTS},
        "measure": {"type": "string", "enum": ["spending", "income"]},
        "start": {"type": "string", "description": "YYYY-MM-DD"},
        "end": {"type": "string", "description": "YYYY-MM-DD"},
        "compare_start": {"type": "string", "description": "YYYY-MM-DD, or empty"},
        "compare_end": {"type": "string", "description": "YYYY-MM-DD, or empty"},
        "categories": {"type": "array", "items": {"type": "string", "enum": SPENDABLE}},
        "merchant": {"type": "string", "description": "store or payee name to search for, or empty"},
        "account": {"type": "string", "description": "one of the account names, or empty"},
        "owner": {"type": "string", "enum": ["all", "mine", "spouse"]},
        "group_by": {"type": "string", "enum": GROUPS},
        "limit": {"type": "integer"},
    },
    "required": ["understood", "intent", "measure", "start", "end", "compare_start", "compare_end",
                 "categories", "merchant", "account", "owner", "group_by", "limit"],
}

QUESTION_PROMPT = """You turn a household's question about its money into search filters for its budget app.
Today is {today} ({weekday}). The asker is {asker}{spouse_note}.

Rules:
- intent: "total" for how much / how many; "breakdown" for where / what on / by category / by month;
  "transactions" to list or show purchases; "largest" for biggest / most expensive; "compare" for vs / compared to / more or less than.
- measure: "income" only for income, paychecks, money earned or received; otherwise "spending".
- Dates: resolve relative dates against today. "this month" = first of this month to today; "last month" = the whole previous month;
  "this year" = Jan 1 to today; "last year" = the previous calendar year; "this summer" = Jun 1 to Aug 31 of this year
  (or last year if it hasn't started); "Q3" = Jul 1 to Sep 30; "last 30 days" = 30 days back to today. If no time is given use this year.
  Never put an end date after today.
- compare: put the other period in compare_start/compare_end (for "this month vs last month" the compare period is last month);
  otherwise leave them empty.
- categories: only when the question names a kind of spending; map words to these categories: {categories}.
  "eating out" / "restaurants" = Dining; "gas" = Gas & fuel; "medical" / "doctor" = Health; "kids" / "daycare" = Kids.
  Leave empty for all spending.
- merchant: a store or payee named in the question (e.g. "Costco", "Amazon"), else empty.
- account: only if the question names one of these accounts: {accounts}; else empty.
- owner: "mine" for my/I, "spouse" for {spouse_word}; otherwise "all".
- group_by: what a breakdown is by (default category). limit: how many items for "largest" (default 10).
- understood: false only if the question isn't about this household's spending or income.

Question: {question}"""


def interpret_question(service, question, today, accounts, asker, spouse):
    """Return validated filters for a question, or raise ValueError if it couldn't be understood."""
    prompt = QUESTION_PROMPT.format(
        today=today.isoformat(), weekday=today.strftime("%A"), asker=asker,
        spouse_note=f", whose spouse is {spouse}" if spouse else "",
        spouse_word=f"{spouse} / my spouse / my wife / my husband" if spouse else "my spouse",
        categories=", ".join(SPENDABLE), accounts=", ".join(accounts) or "none", question=question)
    raw = call_json(service, prompt, QUESTION_SCHEMA, timeout=150,  # a large model can take a minute to load
                    max_tokens=400)
    return clean_question(raw, today, accounts)


def _date(value, fallback):
    from datetime import date as _d
    try:
        return _d.fromisoformat(str(value)[:10])
    except ValueError:
        return fallback


def clean_question(raw, today, accounts):
    if not raw.get("understood", True):
        raise ValueError("That doesn't look like a question about your household's money.")
    year_start = today.replace(month=1, day=1)
    start = min(_date(raw.get("start"), year_start), today)
    end = min(_date(raw.get("end"), today), today)
    if start > end:
        start, end = end, start
    compare = None
    if raw.get("intent") == "compare" and raw.get("compare_start") and raw.get("compare_end"):
        c_start = min(_date(raw["compare_start"], start), today)
        c_end = min(_date(raw["compare_end"], end), today)
        if c_start > c_end:
            c_start, c_end = c_end, c_start
        compare = (c_start.isoformat(), c_end.isoformat())
    intent = raw.get("intent") if raw.get("intent") in INTENTS else "total"
    if intent == "compare" and not compare:
        intent = "total"
    account = str(raw.get("account") or "").strip()
    matched = next((a for a in accounts if a.casefold() == account.casefold()), None)
    try:
        limit = max(1, min(int(raw.get("limit") or 10), 50))
    except (TypeError, ValueError):
        limit = 10
    return dict(
        intent=intent,
        measure="income" if raw.get("measure") == "income" else "spending",
        start=start.isoformat(), end=end.isoformat(), compare=compare,
        categories=[c for c in raw.get("categories") or [] if c in SPENDABLE][:6],
        merchant=str(raw.get("merchant") or "").strip()[:60],
        account=matched,
        owner=raw.get("owner") if raw.get("owner") in ("mine", "spouse") else "all",
        group_by=raw.get("group_by") if raw.get("group_by") in GROUPS else "category",
        limit=limit,
    )


# --- Monthly summary -------------------------------------------------------------------------
# The app computes every figure. The AI only rewrites them as a few friendly sentences, and the
# result is rejected unless every number in it appears in the facts it was given.
SUMMARY_SCHEMA = {"type": "object", "properties": {"summary": {"type": "string"}}, "required": ["summary"]}

SUMMARY_PROMPT = """Write a short plain-English summary of a household's month for the top of their budget app.
Use 2 to 4 sentences, warm and encouraging, no greeting, no headings, no bullet points.
The app is meant to motivate the household to save, never to scold or shame them.
Lead with what went well (spending less than last month, categories that fell, income left over),
then total spending and how it compares. Mention anything to watch gently, as something worth a look.
Copy every dollar amount and percentage exactly as written in the facts. Do not calculate, round,
estimate or invent any number, and do not mention anything that isn't in the facts. No financial advice.

Facts:
{facts}"""

NUMBER = re.compile(r"\$?\d[\d,]*(?:\.\d+)?%?")


def numbers_in(text):
    return {token.rstrip(".,") for token in NUMBER.findall(text)}


def unsupported_numbers(summary, facts_text):
    """Numbers in the summary that don't appear in the facts (empty means it's safe to show)."""
    allowed = numbers_in(facts_text)
    return sorted(n for n in numbers_in(summary) if n not in allowed)


def write_summary(service, fact_lines):
    facts = "\n".join(f"- {line}" for line in fact_lines)
    answer = call_json(service, SUMMARY_PROMPT.format(facts=facts), SUMMARY_SCHEMA, max_tokens=300)
    text = " ".join(str(answer.get("summary") or "").split())[:900]
    if not text:
        raise RuntimeError("The AI returned an empty summary.")
    bad = unsupported_numbers(text, facts)
    if bad:
        raise RuntimeError(f"The AI's summary used numbers that aren't in your data ({', '.join(bad[:3])}).")
    return text


DEBT_PROMPT = """A household's budget app has worked out debt payoff plans from their real balances.
Explain the results to them in plain English, in 3 to 5 sentences: friendly and matter-of-fact,
no greeting, no headings, no bullet points.
- Say which plan the numbers favor and why (less interest, or clearing a promo before it ends).
- If a deferred-interest promo would be left unpaid under some plan, warn about it clearly.
- If the household chose a different plan from the lowest-cost one, say what that choice costs or gains.
- You may mention one spending category from the facts as a place extra money could come from,
  and what paying $100.00 more a month would do, if those facts are given.
Copy every dollar amount, percentage, number of months and date exactly as written in the facts.
The facts already include the differences between plans; use those instead of working any out.
Do not calculate, round, estimate or invent any number, and do not mention anything not in the facts.
Don't promise outcomes, and don't give investment or tax advice.

Facts:
{facts}"""


def explain_debt_plan(service, fact_lines):
    facts = "\n".join(f"- {line}" for line in fact_lines)
    answer = call_json(service, DEBT_PROMPT.format(facts=facts), SUMMARY_SCHEMA, timeout=120, max_tokens=400)
    text = " ".join(str(answer.get("summary") or "").split())[:1200]
    if not text:
        raise RuntimeError("The AI returned an empty explanation.")
    bad = unsupported_numbers(text, facts)
    if bad:
        raise RuntimeError(f"The AI's explanation used numbers that aren't in your plan ({', '.join(bad[:3])}), "
                           "so it wasn't shown. Try again.")
    return text


# --- Today's value of a house, vehicle or other asset -----------------------------------
ASSET_SCHEMA = {
    "type": "object",
    "properties": {
        "found": {"type": "boolean"},
        "value": {"type": "number"},
        "low": {"type": "number"},
        "high": {"type": "number"},
        "summary": {"type": "string"},
        "sources": {"type": "array", "items": {
            "type": "object",
            "properties": {"n": {"type": "integer"}, "value": {"type": "number"}},
            "required": ["n", "value"],
        }},
    },
    "required": ["found", "value", "low", "high", "summary", "sources"],
}

ASSET_PROMPT = """Estimate today's market value in US dollars of a household's {kind}, using only the web pages below.

The {kind}: {description}
{purchase}
Rules:
- Use only dollar amounts that are written in the pages below. Never invent or calculate a figure the pages don't state.
- In "sources", list each page you used by its number, with the exact dollar value that page states for THIS {kind}.
  Ignore values for other properties or vehicles, prices of nearby homes, rents, taxes and payments.
- "value" is your best single estimate; "low" and "high" bracket the values the sources gave.
- "summary": one or two plain sentences on what the sources say (no more than 300 characters).
- If the pages don't state a value for this {kind}, set "found" to false, the numbers to 0 and explain in "summary".

The pages:
{pages}"""

KIND_WORDS = {"Property": "home", "Vehicle": "vehicle", "Other asset": "asset"}


def estimate_asset(service, kind, description, sources, purchase=None):
    """Ask the AI for today's value of an asset from ``sources`` (numbered pages from
    websearch.gather). Returns dict(value, low, high, summary, sources=[{n, title, url, value}]) in
    cents, or raises RuntimeError. Every cited figure must be written on the page it cites, and the
    estimate must lie within the cited figures - otherwise the answer is rejected."""
    from .websearch import money_mentions

    if not sources:
        raise RuntimeError("The web search found no pages to read.")
    word = KIND_WORDS.get(kind, "asset")
    pages = "\n\n".join(f"[{s['n']}] {s['title']} ({s['url']})\n{s['text']}" for s in sources)
    raw = call_json(service, ASSET_PROMPT.format(kind=word, description=description, pages=pages,
                                                 purchase=f"Bought for {purchase}.\n" if purchase else ""),
                    ASSET_SCHEMA, timeout=180, max_tokens=700)
    summary = str(raw.get("summary") or "").strip()[:400]
    if not raw.get("found"):
        raise RuntimeError(summary or f"The pages didn't state a value for this {word}.")
    by_number = {s["n"]: s for s in sources}
    cited = []
    for item in raw.get("sources") or []:
        source = by_number.get(item.get("n"))
        value = int(round(float(item.get("value") or 0) * 100))
        if not source or value <= 0:
            continue
        # The figure must be written on that page (allowing "$412K"-style rounding).
        if any(abs(m - value) <= max(100, value * 0.005) for m in money_mentions(source["text"])):
            cited.append(dict(n=source["n"], title=source["title"], url=source["url"], value=value))
    if not cited:
        raise RuntimeError("The AI's figures couldn't be found on the pages it cited, so its answer was not used.")
    value = int(round(float(raw.get("value") or 0) * 100))
    lowest, highest = min(c["value"] for c in cited), max(c["value"] for c in cited)
    if not lowest <= value <= highest:
        value = sorted(c["value"] for c in cited)[len(cited) // 2]  # the middle cited figure
    return dict(value=value, low=lowest, high=highest, summary=summary, sources=cited)


# --- Will a household project add value? --------------------------------------------------
PROJECT_SCHEMA = {
    "type": "object",
    "properties": {
        "found": {"type": "boolean"},
        "summary": {"type": "string"},
        "figures": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "n": {"type": "integer"},
                "kind": {"type": "string", "enum": ["cost", "value", "recoup"]},
                "amount": {"type": "number"},
            },
            "required": ["n", "kind", "amount"],
        }},
    },
    "required": ["found", "summary", "figures"],
}

PROJECT_PROMPT = """A household is considering a home project. Using only the web pages below, report what it typically costs
and how much it adds to the home's resale value.

The project: {project}
Location: {place}

Rules:
- List figures only as they are written in the pages. Never invent, convert or calculate one.
- Each figure: "n" is the page number, "kind" is "cost" (what the project costs), "value" (dollars it adds to resale
  value) or "recoup" (percent of the cost recouped at resale, as a number like 68.5), and "amount" is the figure.
- Use figures for this kind of project only (prefer the location given, then national figures).
- "summary": two or three plain sentences for the household: is it likely to add value, roughly how much, and anything
  that matters (no more than 400 characters). If the pages say little, say so.
- If the pages give no figures for this kind of project, set "found" to false and explain in "summary".

The pages:
{pages}"""


def project_advice(service, project, place, sources):
    """Typical cost, resale value added and percent recouped for a project, from ``sources``.
    Returns dict(cost_low, cost_high, value_low, value_high, recoup, summary, sources) (money in cents,
    any of them None when not found); every figure is checked against the page it cites."""
    from .websearch import money_mentions, percent_mentions

    if not sources:
        raise RuntimeError("The web search found no pages to read.")
    pages = "\n\n".join(f"[{s['n']}] {s['title']} ({s['url']})\n{s['text']}" for s in sources)
    raw = call_json(service, PROJECT_PROMPT.format(project=project, place=place or "United States", pages=pages),
                    PROJECT_SCHEMA, timeout=180, max_tokens=900)
    summary = str(raw.get("summary") or "").strip()[:500]
    if not raw.get("found"):
        raise RuntimeError(summary or "The pages didn't give figures for this kind of project.")
    by_number = {s["n"]: s for s in sources}
    kept = {"cost": [], "value": [], "recoup": []}
    cited = {}
    for item in raw.get("figures") or []:
        source, kind = by_number.get(item.get("n")), item.get("kind")
        try:
            amount = float(item.get("amount"))
        except (TypeError, ValueError):
            continue
        if not source or kind not in kept or amount <= 0:
            continue
        if kind == "recoup":
            ok = amount <= 300 and any(abs(p - amount) <= 0.05 for p in percent_mentions(source["text"]))
            figure = amount
        else:
            figure = int(round(amount * 100))
            ok = any(abs(m - figure) <= max(100, figure * 0.005) for m in money_mentions(source["text"]))
        if ok:
            kept[kind].append(figure)
            cited.setdefault(source["n"], dict(title=source["title"], url=source["url"], figures=[]))["figures"].append(
                dict(kind=kind, amount=figure))
    if not kept["value"] and not kept["recoup"]:
        raise RuntimeError("None of the AI's figures could be found on the pages it cited, so its answer was not used.")
    span = lambda values: (min(values), max(values)) if values else (None, None)
    cost_low, cost_high = span(kept["cost"])
    value_low, value_high = span(kept["value"])
    recoup = sorted(kept["recoup"])[len(kept["recoup"]) // 2] if kept["recoup"] else None
    return dict(cost_low=cost_low, cost_high=cost_high, value_low=value_low, value_high=value_high,
                recoup=int(round(recoup)) if recoup is not None else None, summary=summary,
                sources=[dict(n=n, **c) for n, c in sorted(cited.items())])
