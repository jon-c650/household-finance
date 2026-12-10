"""Debt payoff plans, worked out month by month in whole cents.

No AI here: every figure the Pay off debt page shows comes from this simulation. The AI only
puts the results into words, and its words are checked against these numbers.

Each debt is dict(id, name, kind, balance, apr_bp, minimum, promos), where ``balance`` and
``minimum`` are cents owed (positive), ``apr_bp`` is the APR in hundredths of a percent
(29.99% = 2999) and ``promos`` lists dict(id, balance, ends, deferred) for promotional balances
that charge no interest until ``ends`` (an ISO date). A promo's balance is part of the debt's
balance, not on top of it.

Every month: interest is added (none on a promo before it ends), each debt gets its minimum
payment, and whatever is left of the monthly budget goes where the chosen plan says. The budget
stays the same when a debt is paid off, so its minimum rolls on to the next one.
"""
from datetime import date

STRATEGIES = {
    "avalanche": ("Avalanche", "Highest interest rate first. Usually pays the least interest."),
    "snowball": ("Snowball", "Smallest balance first. Clears whole debts soonest, for quick wins."),
    "promo": ("Promo-first", "Clears each 0% promo before it ends, then highest interest rate first."),
}
MAX_MONTHS = 600  # 50 years: a plan that takes longer than that isn't going to finish
MIN_FLOOR = 2500  # issuers' usual smallest minimum payment, $25


def months_after(start, n):
    """The first day of the month ``n`` months after ``start``."""
    index = start.year * 12 + start.month - 1 + n
    return date(index // 12, index % 12 + 1, 1)


def month_label(start, n):
    return months_after(start, n).strftime("%B %Y")


def months_until(start, ends):
    """How many monthly payments fit before a promo ends (the payment in the month it ends counts)."""
    end = date.fromisoformat(ends)
    return (end.year - start.year) * 12 + end.month - start.month + 1


def estimated_minimum(debt, interest):
    """What most card issuers ask for when the statement's minimum isn't known: 1% of the balance
    plus the month's interest, at least $25."""
    return max(MIN_FLOOR, debt["balance"] // 100 + interest)


def distinct_promos(promos, owed):
    """Promos that don't overlap. One that covers everything on the card (``whole``) already includes the
    others, so the same balance isn't counted twice. A promo inside it is kept apart only when it matters:
    it has deferred interest, or it ends later."""
    cover = max((p for p in promos if p.get("whole")), key=lambda p: p["ends"], default=None)
    if not cover:
        return promos
    kept = [p for p in promos if not p.get("whole") and (p["deferred"] or p["ends"] > cover["ends"])]
    return kept + [dict(cover, balance=max(0, owed - sum(p["balance"] for p in kept)))]


def first_difference(results):
    """The first month (0 is this month) when the plans pay different amounts, or None if they never do."""
    plans = [results[key]["schedule"] for key in STRATEGIES]
    for month in range(max(map(len, plans))):
        paid = [{i: a for i, a in (plan[month] if month < len(plan) else {}).items() if a} for plan in plans]
        if any(p != paid[0] for p in paid):
            return month
    return None


def simulate(debts, extra, strategy, start=None, schedule_months=12):
    """Run one plan. Returns dict(months, interest, paid, order, promos, schedule, finished, budget, estimated,
    first_interest), where ``first_interest`` is the interest added in the first month.

    ``order`` lists each debt with the month index it's paid off; ``promos`` says, for each promo,
    how much would still be owed when it ends (0 when it's cleared in time); ``schedule`` holds the
    payment to each debt for the first ``schedule_months`` months."""
    start = start or date.today().replace(day=1)
    state = []
    for debt in debts:
        promos = [dict(p, left=min(p["balance"], debt["balance"]), months=months_until(start, p["ends"]))
                  for p in sorted(debt.get("promos") or [], key=lambda p: p["ends"]) if p["balance"] > 0]
        state.append(dict(debt, left=debt["balance"], promos=promos, done=None if debt["balance"] > 0 else 0))
    estimated = sorted(d["name"] for d in state if not d.get("minimum") and d["left"] > 0)

    def promo_left(d, month):
        return sum(p["left"] for p in d["promos"] if p["months"] > month)

    def monthly_interest(d, month):
        charged = d["left"] - promo_left(d, month)  # promo balances are interest-free until they end
        return charged * (d.get("apr_bp") or 0) // 120000 if charged > 0 else 0

    def minimum_for(d, month, interest):
        return d["minimum"] if d.get("minimum") else estimated_minimum(d, interest)

    # The budget is fixed at the first month's minimums plus the extra, so paid-off minimums roll over.
    budget = sum(minimum_for(d, 0, monthly_interest(d, 0)) for d in state if d["left"] > 0) + max(0, extra)
    total_interest = total_paid = 0
    schedule, promo_results, month, first_interest = [], {}, 0, 0

    def pay(d, amount, month, promo=None):
        """Pay ``amount`` toward debt ``d``. Money goes to the interest-charging part first, as the
        CARD Act requires for amounts above the minimum, unless ``promo`` names the promo to pay."""
        amount = min(amount, d["left"])
        if amount <= 0:
            return 0
        remaining = amount
        if promo is not None:
            take = min(remaining, promo["left"])
            promo["left"] -= take
            d["left"] -= take
            remaining -= take
        take = min(remaining, max(0, d["left"] - promo_left(d, month)))
        d["left"] -= take
        remaining -= take
        for p in d["promos"]:  # anything left over comes off the running promos, the soonest-ending first
            if p["months"] > month:
                take = min(remaining, p["left"])
                p["left"] -= take
                d["left"] -= take
                remaining -= take
        for p in d["promos"]:  # a promo can't be larger than what's owed on the card
            p["left"] = min(p["left"], d["left"])
        return amount

    while month < MAX_MONTHS and any(d["left"] > 0 for d in state):
        paid_now = {}
        if month == 0:
            first_interest = sum(monthly_interest(d, 0) for d in state if d["left"] > 0)
        for d in state:
            if d["left"] > 0:
                interest = monthly_interest(d, month)
                d["left"] += interest
                d["interest_now"] = interest
                total_interest += interest
        left_budget = budget
        for d in state:  # minimums first
            if d["left"] > 0:
                amount = pay(d, min(minimum_for(d, month, d["interest_now"]), left_budget), month)
                left_budget -= amount
                paid_now[d["id"]] = amount
        if strategy == "promo":  # set aside what each promo needs to be gone by its end date
            for d, p in sorted(((d, p) for d in state for p in d["promos"] if p["left"] > 0 and p["months"] > month),
                               key=lambda pair: pair[1]["ends"]):
                need = -(-p["left"] // (p["months"] - month))
                amount = pay(d, min(need, left_budget), month, promo=p)
                left_budget -= amount
                paid_now[d["id"]] = paid_now.get(d["id"], 0) + amount
        if strategy == "snowball":  # whole debts, smallest first
            targets = [(d, d["left"], None) for d in sorted((d for d in state if d["left"] > 0),
                                                            key=lambda d: (d["left"], -(d.get("apr_bp") or 0), d["name"]))]
        else:  # the parts that charge interest, highest rate first; 0% promo balances only after those
            charged = sorted((d for d in state if d["left"] - promo_left(d, month) > 0),
                             key=lambda d: (-(d.get("apr_bp") or 0), d["left"], d["name"]))
            targets = [(d, d["left"] - promo_left(d, month), None) for d in charged]
            targets += [(d, p["left"], p) for d, p in sorted(((d, p) for d in state for p in d["promos"]
                                                              if p["left"] > 0 and p["months"] > month),
                                                             key=lambda pair: pair[1]["ends"])]
        for d, most, promo in targets:
            if left_budget <= 0:
                break
            amount = pay(d, min(left_budget, most), month, promo=promo)
            left_budget -= amount
            paid_now[d["id"]] = paid_now.get(d["id"], 0) + amount
        total_paid += budget - left_budget
        for d in state:
            for p in d["promos"]:
                if p["months"] == month + 1 and p["id"] not in promo_results:
                    promo_results[p["id"]] = dict(debt=d["name"], ends=p["ends"], left=p["left"],
                                                  deferred=p.get("deferred", False))
            if d["left"] <= 0 and d["done"] is None:
                d["done"] = month + 1
        if month < schedule_months:
            schedule.append(paid_now)
        month += 1
    for d in state:  # promos that end after the plan finishes were cleared in time
        for p in d["promos"]:
            promo_results.setdefault(p["id"], dict(debt=d["name"], ends=p["ends"], left=0,
                                                   deferred=p.get("deferred", False)))
    finished = all(d["left"] <= 0 for d in state)
    order = sorted(({"id": d["id"], "name": d["name"], "months": d["done"]} for d in state),
                   key=lambda row: (row["months"] is None, row["months"] or 0, row["name"]))
    return dict(months=month if finished else None, interest=total_interest, paid=total_paid, order=order,
                promos=sorted(promo_results.values(), key=lambda p: p["ends"]), schedule=schedule,
                finished=finished, budget=budget, estimated=estimated, start=start,
                first_interest=first_interest)


def compare(debts, extra, start=None):
    """Every plan plus paying only the minimums, for comparison. Returns {key: result}."""
    results = {key: simulate(debts, extra, key, start, MAX_MONTHS) for key in STRATEGIES}
    results["minimum"] = simulate(debts, 0, "avalanche", start)
    return results


def best_plan(results):
    """The plan that costs the least interest among those that finish (ties go to the faster one),
    or None when no plan finishes. Promos left unpaid count against a plan, since a deferred-interest
    promo that isn't cleared can cost far more than the simulation's interest shows."""
    finishing = [key for key in STRATEGIES if results[key]["finished"]]
    if not finishing:
        return None
    return min(finishing, key=lambda k: (sum(1 for p in results[k]["promos"] if p["left"] and p["deferred"]),
                                         results[k]["interest"], results[k]["months"], list(STRATEGIES).index(k)))
