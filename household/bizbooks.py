"""Business books: tax set-aside, profit (overall and per client), billable extras and renewals.

``register`` is called by business.py with its helpers in ``core`` and returns what those pages add to the Inbox.
"""
import calendar
from datetime import date, timedelta
from types import SimpleNamespace
from uuid import uuid4

from flask import abort, flash, g, redirect, request, url_for
from fpdf import FPDF
from fpdf.fonts import FontFace

from . import invoicing
from .finance import cents, label
from .invoicing import nice, usd

TAX_NOTICE = 14  # days before an estimated payment is due that it shows in the Inbox
TAX_LATE = 45  # and how long after
EXTRA_WAIT = 30  # days before unbilled work for a client without a retainer is mentioned
RENEWALS = ("Domain", "Certificate", "License", "Subscription", "Warranty", "Contract", "Other")
TERMS = {1: "Every month", 3: "Every 3 months", 12: "Every year", 24: "Every 2 years", 36: "Every 3 years", 0: "One time"}


# -------------------------------------------------------------------- arithmetic
def _holiday(day):
    """The holidays that can move an estimated tax date: Martin Luther King Jr. Day and, in April, Emancipation Day in DC."""
    if day.month == 1:
        return day.weekday() == 0 and 15 <= day.day <= 21
    if day.month == 4:
        real = date(day.year, 4, 16)
        return day == real + timedelta(days={5: -1, 6: 1}.get(real.weekday(), 0))
    return False


def quarters(year):
    """The four federal estimated tax periods of ``year``. They aren't equal: 3, 2, 3 and 4 months."""
    out = []
    for number, (first, last, due) in enumerate(((1, 3, date(year, 4, 15)), (4, 5, date(year, 6, 15)),
                                                 (6, 8, date(year, 9, 15)), (9, 12, date(year + 1, 1, 15))), 1):
        while due.weekday() > 4 or _holiday(due):
            due += timedelta(days=1)
        out.append(dict(number=number, start=date(year, first, 1).isoformat(), due=due.isoformat(),
                        end=date(year, last, calendar.monthrange(year, last)[1]).isoformat(),
                        name=f"{calendar.month_abbr[first]} to {calendar.month_abbr[last]}"))
    return out


def share(amount, rate):
    """``rate`` hundredths of a percent of ``amount`` cents, rounded to the cent."""
    return (amount * rate + 5000) // 10000


def split(amount, clients):
    """``amount`` divided evenly, with odd cents going to the first ones, so the parts always add up."""
    clients, sign = sorted(clients), -1 if amount < 0 else 1
    each, left = divmod(abs(amount), len(clients))
    return {c: sign * (each + (n < left)) for n, c in enumerate(clients)}


def add_months(day, months):
    start = date.fromisoformat(day)
    year, month = divmod(start.year * 12 + start.month - 1 + months, 12)
    return date(year, month + 1, min(start.day, calendar.monthrange(year, month + 1)[1])).isoformat()


def report_pdf(b, year, report, through):
    doc = FPDF(format="Letter", unit="pt")
    doc.set_margins(54, 54, 54)
    doc.set_auto_page_break(True, 54)
    doc.set_title(invoicing._plain(f"{b['name']} profit {year}"))
    doc.add_page()

    def text(value, size=10, style="", color=(28, 36, 48)):
        doc.set_font("Helvetica", style, size)
        doc.set_text_color(*color)
        doc.multi_cell(0, size * 1.4, invoicing._plain(value), new_x="LMARGIN", new_y="NEXT")

    def table(head, rows, widths, last_bold=True):
        doc.ln(6)
        doc.set_font("Helvetica", "", 9.5)
        doc.set_text_color(28, 36, 48)
        doc.set_draw_color(215, 221, 230)
        with doc.table(col_widths=widths, text_align=("LEFT",) + ("RIGHT",) * (len(head) - 1), borders_layout="HORIZONTAL_LINES",
                       line_height=13, padding=3, headings_style=FontFace(emphasis="BOLD")) as t:
            t.row(head)
            for n, row in enumerate(rows):
                t.row([invoicing._plain(c) for c in row], style=FontFace(emphasis="BOLD") if last_bold and n == len(rows) - 1 else None)
        doc.ln(14)

    text(b["name"], 17, "B")
    text(f"Profit and loss, {year}{through}", 12, color=(95, 107, 124))
    doc.ln(8)
    text("Summary", 12, "B")
    table(("", "Amount"), [("Income received", usd(report["income"]))] + [(t, _minus(a)) for t, a in report["types"]]
          + [("Profit", _signed(report["profit"]))], (75, 25))
    text("By month", 12, "B")
    rows = [(m["name"], usd(m["income"]), _signed(m["costs"]), _signed(m["income"] - m["costs"])) for m in report["months"]]
    if report["undated"]:
        rows.append(("Entered for the whole year", usd(0), _signed(report["undated"]), _signed(-report["undated"])))
    table(("", "Income", "Costs", "Profit"), rows + [("Total", usd(report["income"]), _signed(report["costs"]), _signed(report["profit"]))],
          (40, 20, 20, 20))
    text("Counted when money was received or spent (cash basis). Costs are the amounts marked Business on the Taxes page, using the "
         "share and limits set there, plus payment processing fees. Mileage, home office and income tax are not included.", 9,
         color=(95, 107, 124))
    return bytes(doc.output())


def _signed(amount):
    return f"-{usd(-amount)}" if amount < 0 else usd(amount)


def _minus(amount):
    return _signed(-amount) if amount else usd(0)


def register(app, ctx, core):
    sql, mutation, audit = ctx.sql, ctx.mutation, ctx.audit
    get_row, page, stamp = core.get_row, core.page, core.stamp

    # ---------------------------------------------------------------- reading
    def money_in(b, start, end):
        """Every payment a business received between two dates: invoice payments, and deposits counted by hand."""
        out = [dict(r) for r in sql(
            """SELECT invoice_payment.paid_on AS day, invoice_payment.amount, COALESCE(invoice_payment.fee, 0) AS fee, invoice.client,
                      invoice.number, '' AS memo, NULL AS entry
               FROM invoice_payment JOIN invoice ON invoice.id=invoice_payment.invoice
               WHERE invoice.test=0 AND invoice.business=? AND invoice_payment.paid_on BETWEEN ? AND ?""", (b["id"], start, end))]
        out += [dict(r) for r in sql(
            """SELECT entry.posted AS day, entry.amount, 0 AS fee, client_income.client, '' AS number, entry.memo, entry.id AS entry
               FROM business_income JOIN entry ON entry.id=business_income.entry LEFT JOIN client_income ON client_income.entry=entry.id
               WHERE business_income.business=? AND entry.posted BETWEEN ? AND ?
               AND entry.id NOT IN (SELECT entry FROM invoice_payment WHERE entry IS NOT NULL)""", (b["id"], start, end))]
        return sorted(out, key=lambda p: p["day"])

    def profit(b, year):
        """Income, costs and profit for a year: by month, by type of cost and by client."""
        payments, costs = money_in(b, f"{year}-01-01", f"{year}-12-31"), core.cost_lines(b, year)[0]
        months = [dict(name=calendar.month_name[m], income=0, costs=0) for m in range(1, 13)]
        types, undated, fees = {}, 0, sum(p["fee"] for p in payments)
        for p in payments:
            month = months[int(p["day"][5:7]) - 1]
            month["income"] += p["amount"]
            month["costs"] += p["fee"]
        for c in costs:
            types[c["type"] or "Other"] = types.get(c["type"] or "Other", 0) + c["counts"]
            if c["posted"]:
                months[int(c["posted"][5:7]) - 1]["costs"] += c["counts"]
            else:
                undated += c["counts"]
        types = sorted(types.items(), key=lambda t: -t[1]) + ([("Payment processing fees", fees)] if fees else [])
        today = date.today()
        if year == today.year:
            # Later months only appear when something is already dated in them.
            while len(months) > today.month and not (months[-1]["income"] or months[-1]["costs"]):
                months.pop()

        names = {c["id"]: c["name"] for c in core.clients(b)}
        own, every = {}, {}
        for r in sql("SELECT * FROM client_cost"):
            own.setdefault(r["entry"], []).append(r["client"])
        for r in sql("SELECT * FROM client_cost_merchant"):
            every.setdefault(r["merchant"], []).append(r["client"])
        people = {i: dict(id=i, name=n, income=0, costs=0) for i, n in names.items()}
        rest = dict(id=None, name="Not tied to a client", income=0, costs=0)
        for p in payments:
            who = people.get(p["client"], rest)
            who["income"] += p["amount"]
            who["costs"] += p["fee"]
        for c in costs:
            c["rule"] = c["id"] not in own and c["merchant"] in every
            c["clients"] = [i for i in (own.get(c["id"]) or every.get(c["merchant"]) or []) if i in people]
            c["client_names"] = ", ".join(sorted(names[i] for i in c["clients"]))
            if c["clients"]:
                for i, part in split(c["counts"], c["clients"]).items():
                    people[i]["costs"] += part
            else:
                rest["costs"] += c["counts"]
        table = sorted((p for p in people.values() if p["income"] or p["costs"]), key=lambda p: p["costs"] - p["income"])
        if rest["income"] or rest["costs"]:
            table.append(rest)
        for p in table:
            p["profit"] = p["income"] - p["costs"]
            p["margin"] = round(100 * p["profit"] / p["income"]) if p["income"] > 0 else None
        income, spent = sum(p["amount"] for p in payments), sum(t[1] for t in types)
        return dict(income=income, costs=spent, profit=income - spent, months=months, types=types, undated=undated, clients=table,
                    lines=sorted(costs, key=lambda c: c["posted"] or "", reverse=True),
                    deposits=[dict(p, client_name=names.get(p["client"])) for p in payments if p["entry"]][::-1])

    def tax_rate(b, year):
        row = sql("SELECT rate FROM business_tax_rate WHERE business=? AND year<=? ORDER BY year DESC LIMIT 1", (b["id"], year)).fetchone()
        return row["rate"] if row else None

    def tax_position(b, year):
        """What to put aside for a year, what has been, and each quarter's share."""
        rate = tax_rate(b, year)
        payments = [dict(p, aside=share(p["amount"] - p["fee"], rate or 0)) for p in money_in(b, f"{year}-01-01", f"{year}-12-31")]
        moves = [dict(r) for r in sql("SELECT * FROM business_tax_move WHERE business=? AND year=? ORDER BY moved_on DESC, created DESC",
                                      (b["id"], year))]
        saved, paid = (sum(m["amount"] for m in moves if m["kind"] == k) for k in ("saved", "paid"))
        target, periods = sum(p["aside"] for p in payments), quarters(year)
        for q in periods:
            inside = [p for p in payments if q["start"] <= p["day"] <= q["end"]]
            q["income"], q["aside"] = sum(p["amount"] for p in inside), sum(p["aside"] for p in inside)
            mine = [m for m in moves if m["kind"] == "paid" and m["quarter"] == q["number"]]
            q["paid"], q["settled"] = sum(m["amount"] for m in mine), bool(mine)
        return dict(rate=rate, payments=payments[::-1], moves=moves, saved=saved, paid=paid, target=target, quarters=periods,
                    # Tax paid straight from income counts as put aside too.
                    left=max(0, target - max(saved, paid)), fund=max(0, saved - paid))

    def extras(where, params=()):
        rows = [dict(r) for r in sql(f"""SELECT client_extra.*, business_client.name AS client_name, business_client.business,
                                                entry.memo AS purchase, entry.amount AS cost,
                                                (SELECT MIN(receipt.id) FROM receipt WHERE receipt.entry=client_extra.entry) AS receipt
                                         FROM client_extra JOIN business_client ON business_client.id=client_extra.client
                                         LEFT JOIN entry ON entry.id=client_extra.entry
                                         WHERE {where} ORDER BY LOWER(business_client.name), done_on, client_extra.created""", params)]
        return [dict(r, amount=invoicing.line_amount(r["quantity"], r["rate"])) for r in rows]

    def renewals(b):
        return [dict(r) for r in sql("""SELECT business_renewal.*, business_client.name AS client_name FROM business_renewal
                                        LEFT JOIN business_client ON business_client.id=business_renewal.client
                                        WHERE business_renewal.business=? AND business_renewal.active=1 ORDER BY expires""", (b["id"],))]

    def attention(today):
        """Runs on every page, so each part is one small query unless something is due."""
        out, now = [], today.isoformat()
        for r in sql("""SELECT business_renewal.*, business_client.name AS client_name FROM business_renewal
                        JOIN business ON business.id=business_renewal.business
                        LEFT JOIN business_client ON business_client.id=business_renewal.client
                        WHERE business_renewal.active=1 AND business.active=1 AND (business_client.id IS NULL OR business_client.active=1)
                        AND expires<=? ORDER BY expires""", ((today + timedelta(days=180)).isoformat(),)):
            if date.fromisoformat(r["expires"]) - timedelta(days=r["remind_days"]) > today:
                continue
            over = r["expires"] < now
            out.append(dict(key=f"renewal:{r['id']}:{r['expires']}:{'over' if over else 'soon'}",
                            title=f"{r['kind']}: {r['name']}" + (f" · {r['client_name']}" if r["client_name"] else ""),
                            detail=("Renewed itself" if over else "Renews itself") + f" {nice(r['expires'])}. Check that it went through"
                            if r["renews_itself"] else f"{'Ended' if over else 'Ends'} {nice(r['expires'])}",
                            url=core.url("business_renewals", b=r["business"])))
        near = [(y, q) for y in (today.year - 1, today.year) for q in quarters(y)
                if -TAX_LATE <= (date.fromisoformat(q["due"]) - today).days <= TAX_NOTICE]
        if near:
            for b in [dict(r) for r in sql("""SELECT * FROM business WHERE active=1
                                              AND id IN (SELECT business FROM business_tax_rate WHERE rate>0)""")]:
                for year, q in near:
                    mine = tax_position(b, year)["quarters"][q["number"] - 1]
                    if mine["aside"] and not mine["settled"]:
                        out.append(dict(key=f"tax:{b['id']}:{year}:{q['number']}", title=f"{b['name']}: estimated tax, {q['name']} {year}",
                                        detail=f"{'Was due' if q['due'] < now else 'Due'} {nice(q['due'])}. "
                                               f"Your set-aside for it is {usd(mine['aside'])}",
                                        url=core.url("business_tax", b=b["id"], year=year)))
        for r in sql("""SELECT business_client.id, business_client.name, business_client.business, COUNT(*) AS n, MIN(done_on) AS first
                        FROM client_extra JOIN business_client ON business_client.id=client_extra.client
                        JOIN business ON business.id=business_client.business
                        WHERE client_extra.invoice IS NULL AND business.active=1 AND business_client.active=1 AND business_client.id NOT IN
                              (SELECT client FROM invoice_schedule WHERE active=1)
                        GROUP BY business_client.id, business_client.name, business_client.business"""):
            if r["first"] <= (today - timedelta(days=EXTRA_WAIT)).isoformat():
                out.append(dict(key=f"extras:{r['id']}:{now[:7]}", title=f"{r['name']}: {r['n']} item{'s' if r['n'] != 1 else ''} to bill",
                                detail=f"Waiting since {nice(r['first'])}", url=core.url("business_extras", b=r["business"])))
        return out

    def glance(b, today):
        """The short list on the Business overview."""
        waiting = extras("business_client.business=? AND client_extra.invoice IS NULL", (b["id"],))
        coming = [r for r in renewals(b) if r["expires"] <= (today + timedelta(days=60)).isoformat()]
        position = tax_position(b, today.year)
        return dict(tax=position, tax_next=next((q for y in (today.year - 1, today.year) for q in quarters(y)
                                                 if q["due"] >= today.isoformat()), None),
                    extras=len(waiting), extras_total=sum(x["amount"] for x in waiting), renewals=coming)

    def pick_year():
        # Last year is always there: its final estimated payment is due in January.
        years = sorted({*ctx.tax_years(), date.today().year - 1}, reverse=True)
        year = request.values.get("year", date.today().year, type=int)
        return (year if year in years else date.today().year), years[:4]

    def need_business():
        return get_row("business", request.form.get("business", "")) if request.method == "POST" else core.current()

    # ---------------------------------------------------------------- tax set-aside
    @app.route("/business/tax", methods=["GET", "POST"])
    def business_tax():
        b, (year, years) = need_business(), pick_year()
        if not b:
            return redirect(url_for("business_home"))
        if request.method == "POST":
            form, action = request.form, request.form.get("action")

            def save():
                if action == "rate":
                    try:
                        rate = cents((form.get("rate") or "").strip().rstrip("%"))
                    except ValueError:
                        rate = -1
                    if not 0 <= rate <= 6000:
                        raise ValueError("Enter a percent from 0 to 60, like 25.")
                    sql("""INSERT INTO business_tax_rate VALUES (?, ?, ?) ON CONFLICT (business, year) DO UPDATE SET rate=excluded.rate""",
                        (b["id"], year, rate))
                    audit("Tax set-aside", f"{b['name']} · {rate / 100:g}% for {year}")
                    flash(f"Putting aside {rate / 100:g}% of {year} income.", "success")
                elif action == "remove":
                    if not sql("DELETE FROM business_tax_move WHERE id=? AND business=?", (form.get("move", ""), b["id"])).rowcount:
                        abort(404)
                    audit("Tax record removed", b["name"])
                elif action in ("saved", "paid", "none"):
                    amount = 0 if action == "none" else core.positive(form.get("amount"))
                    day = date.today().isoformat() if action == "none" else core.a_date(form.get("moved_on"), "Choose the date.")
                    if day > date.today().isoformat():
                        raise ValueError("The date can't be in the future.")
                    quarter = None if action == "saved" else core.whole(form.get("quarter"), 1, 4, "Choose which payment it was for.")
                    payee = form.get("payee") if form.get("payee") in ("Federal", "State") and action == "paid" else ""
                    sql("INSERT INTO business_tax_move VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (uuid4().hex, b["id"], "saved" if action == "saved" else "paid", year, quarter, payee, day, amount, stamp()))
                    audit("Tax money put aside" if action == "saved" else "Estimated tax recorded", f"{b['name']} · {year} · {usd(amount)}")
                    flash(f"{usd(amount)} put aside. Nice work." if action == "saved" else
                          f"{usd(amount)} payment recorded." if amount else "Marked as nothing to pay.", "success")
                else:
                    abort(400)
            return mutation(save, "business_tax", b=b["id"], year=year)
        return page("business_tax.html", b, year=year, years=years, **tax_position(b, year))

    # ---------------------------------------------------------------- profit
    @app.get("/business/profit")
    def business_profit():
        b, (year, years) = need_business(), pick_year()
        if not b:
            return redirect(url_for("business_home"))
        loose = core.cost_lines(b, year)[1]
        return page("business_profit.html", b, year=year, years=years, all_clients=core.clients(b), loose=sum(c["counts"] for c in loose),
                    **profit(b, year))

    @app.get("/business/profit/pdf")
    def business_profit_pdf():
        b, (year, _) = need_business() or abort(404), pick_year()
        through = f" (through {nice(date.today().isoformat())})" if year == date.today().year else ""
        response = app.response_class(report_pdf(b, year, profit(b, year), through), mimetype="application/pdf")
        response.headers["Content-Disposition"] = f'inline; filename="Profit-{year}.pdf"'
        return response

    @app.post("/business/profit/assign")
    def assign_client():
        b, (year, _), form = need_business(), pick_year(), request.form

        def save():
            mine = {c["id"]: c["name"] for c in core.clients(b)}
            chosen = list(dict.fromkeys(c for c in form.getlist("client") if c))
            if any(c not in mine for c in chosen):
                abort(404)
            picked = set(form.getlist("entry"))
            if not picked:
                raise ValueError("Tick at least one line first.")
            if form.get("what") == "income":
                if len(chosen) > 1:
                    raise ValueError("Choose one client for a deposit.")
                allowed = {p["entry"] for p in money_in(b, f"{year}-01-01", f"{year}-12-31") if p["entry"]}
                for entry in picked & allowed:
                    sql("DELETE FROM client_income WHERE entry=?", (entry,))
                    if chosen:
                        sql("INSERT INTO client_income VALUES (?, ?)", (entry, chosen[0]))
            else:
                for line in [c for c in core.cost_lines(b, year)[0] if c["id"] in picked]:
                    sql("DELETE FROM client_cost WHERE entry=?", (line["id"],))
                    if form.get("every") or not chosen:  # taking the client off also ends the merchant's rule
                        sql("DELETE FROM client_cost_merchant WHERE merchant=?", (line["merchant"],))
                    for client in chosen:
                        if form.get("every"):
                            sql("INSERT INTO client_cost_merchant VALUES (?, ?)", (line["merchant"], client))
                        else:
                            sql("INSERT INTO client_cost VALUES (?, ?)", (line["id"], client))
            who = ", ".join(mine[c] for c in chosen) or "no client"
            audit("Client profit", f"{len(picked)} line{'s' if len(picked) != 1 else ''} · {who}"[:200])
            flash(f"Saved for {who}.", "success")
        return mutation(save, "business_profit", b=b["id"], year=year, _anchor="income" if form.get("what") == "income" else "costs")

    # ---------------------------------------------------------------- billable extras
    @app.route("/business/extras", methods=["GET", "POST"])
    def business_extras():
        b = need_business()
        if not b:
            return redirect(url_for("business_home"))
        today = date.today()

        def purchases():
            """Business purchases from the last few months that aren't on an extra yet."""
            since = (today - timedelta(days=120)).isoformat()
            used = {r["entry"] for r in sql("SELECT entry FROM client_extra WHERE entry IS NOT NULL")}
            lines = [c for y in {int(since[:4]), today.year} for c in core.cost_lines(b, y)[0]]
            return sorted((c for c in lines if c["posted"] and c["posted"] >= since and c["id"] not in used and c["paid"] > 0),
                          key=lambda c: c["posted"], reverse=True)
        if request.method == "POST":
            def save():
                client = core.pick_client(b, request.form.get("client"))
                day = core.a_date(request.form.get("done_on"), "Choose the date.")
                if day > today.isoformat():
                    raise ValueError("The date can't be in the future.")
                entry = request.form.get("entry") or None
                if entry and entry not in {c["id"] for c in purchases()}:
                    raise ValueError("That purchase isn't available any more. Choose another.")
                lines = core.form_lines(request.form)
                for n, line in enumerate(lines):
                    sql("""INSERT INTO client_extra (id, client, done_on, description, quantity, rate, kind, unit, detail, entry, created)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (uuid4().hex, client["id"], day, *line[:6], None if n else entry, stamp()))
                if entry and not sql("SELECT 1 FROM client_cost WHERE entry=?", (entry,)).fetchone():
                    sql("INSERT INTO client_cost VALUES (?, ?)", (entry, client["id"]))
                total = sum(invoicing.line_amount(l[1], l[2]) for l in lines)
                audit("Billable extra added", f"{client['name']} · {usd(total)}")
                flash(f"{usd(total)} will go on {client['name']}'s next invoice.", "success")
            return mutation(save, "business_extras", b=b["id"])
        waiting = {}
        for x in extras("business_client.business=? AND client_extra.invoice IS NULL", (b["id"],)):
            waiting.setdefault(x["client"], dict(id=x["client"], name=x["client_name"], lines=[], total=0))
            waiting[x["client"]]["lines"].append(x)
            waiting[x["client"]]["total"] += x["amount"]
        next_dates = {s["client"]: s for s in reversed(core.schedules(b)) if s["active"]}
        return page("business_extras.html", b, waiting=list(waiting.values()), next_dates=next_dates, items=core.items(b), purchases=purchases(),
                    clients=[c for c in core.clients(b) if c["active"]], quantity=invoicing.quantity_text,
                    billed=extras("""business_client.business=? AND client_extra.invoice IS NOT NULL AND done_on>=?""",
                                  (b["id"], (today - timedelta(days=90)).isoformat())))

    @app.post("/business/extras/<extra_id>/delete")
    def delete_extra(extra_id):
        x = get_row("client_extra", extra_id)

        def save():
            if not sql("DELETE FROM client_extra WHERE id=? AND invoice IS NULL", (extra_id,)).rowcount:
                raise ValueError("That one is already on an invoice. Take it off the invoice first.")
            audit("Billable extra removed", x["description"])
            flash("Removed.", "success")
        return mutation(save, "business_extras", b=get_row("business_client", x["client"])["business"])

    @app.post("/business/extras/invoice/<client_id>")
    def invoice_extras(client_id):
        b, made = get_row("business", get_row("business_client", client_id)["business"]), []

        def save():
            client = core.pick_client(b, client_id)
            lines = core.extra_lines(client_id) or core.fail("Nothing is waiting for that client.")
            invoice = core.new_invoice(b, client, date.today().isoformat(), lines, g.user["name"])
            audit("Invoice drafted", get_row("invoice", invoice)["number"])
            made.append(invoice)
        response = mutation(save, "business_extras", b=b["id"])
        return redirect(url_for("invoice_page", invoice_id=made[0])) if made else response

    # ---------------------------------------------------------------- renewals
    def renewal_fields(b, form):
        kind, client = form.get("kind"), form.get("client") or None
        if kind not in RENEWALS:
            raise ValueError("Choose what kind of renewal it is.")
        if client and client not in {c["id"] for c in core.clients(b)}:
            raise ValueError("Choose a client.")
        months = core.whole(form.get("months"), 0, 36, "Choose how often it renews.")
        if months not in TERMS:
            raise ValueError("Choose how often it renews.")
        price = core.positive(form.get("price")) if (form.get("price") or "").strip() else 0
        return (client, kind, label(form.get("name", ""), 120), " ".join((form.get("detail") or "").split())[:300],
                core.a_date(form.get("expires"), "Choose the date it ends."), months,
                core.whole(form.get("remind_days") or "30", 0, 180, "Enter how many days before to remind you, from 0 to 180."),
                1 if form.get("renews_itself") else 0, price)

    @app.route("/business/renewals", methods=["GET", "POST"])
    def business_renewals():
        b = need_business()
        if not b:
            return redirect(url_for("business_home"))
        if request.method == "POST":
            def save():
                fields = renewal_fields(b, request.form)
                sql("""INSERT INTO business_renewal (id, business, client, kind, name, detail, expires, months, remind_days, renews_itself,
                                                     price, created) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (uuid4().hex, b["id"], *fields, stamp()))
                audit("Renewal added", f"{fields[2]} · {fields[4]}")
                flash(f"{fields[2]} added. You'll see it in the Inbox {fields[6]} days before it ends.", "success")
            return mutation(save, "business_renewals", b=b["id"])
        rows, today = renewals(b), date.today().isoformat()
        for r in rows:
            r["next"] = add_months(r["expires"], r["months"]) if r["months"] else ""
            r["days"] = (date.fromisoformat(r["expires"]) - date.fromisoformat(today)).days
            r["soon"] = r["days"] <= r["remind_days"]
        return page("business_renewals.html", b, renewals=rows, kinds=RENEWALS, terms=TERMS, clients=core.clients(b))

    @app.post("/business/renewals/<renewal_id>")
    def update_renewal(renewal_id):
        r, form = get_row("business_renewal", renewal_id), request.form
        b = get_row("business", r["business"])

        def save():
            if form.get("action") == "stop":
                sql("UPDATE business_renewal SET active=0 WHERE id=?", (renewal_id,))
                audit("Renewal no longer tracked", r["name"])
                flash(f"{r['name']} is no longer tracked.", "success")
            elif form.get("action") == "renewed":
                until = core.a_date(form.get("until"), "Choose the new end date.")
                if until <= r["expires"]:
                    raise ValueError("The new end date has to be later than the old one.")
                # The old date has to match, so a double tap doesn't bill twice.
                if sql("UPDATE business_renewal SET expires=? WHERE id=? AND active=1 AND expires=?",
                       (until, renewal_id, form.get("was"))).rowcount != 1:
                    raise ValueError("That renewal was already updated.")
                billed = form.get("bill") and r["client"] and r["price"]
                if billed:
                    sql("""INSERT INTO client_extra (id, client, done_on, description, quantity, rate, kind, detail, created)
                           VALUES (?, ?, ?, ?, 100, ?, 'service', ?, ?)""",
                        (uuid4().hex, core.pick_client(b, r["client"])["id"], date.today().isoformat(), f"{r['kind']} renewal: {r['name']}", r["price"],
                         f"Through {nice(until)}", stamp()))
                audit("Renewed", f"{r['name']} · {until}")
                flash(f"{r['name']} is good through {nice(until)}." + (f" {usd(r['price'])} will go on the client's next invoice." if billed else ""),
                      "success")
            else:
                fields = renewal_fields(b, form)
                sql("""UPDATE business_renewal SET client=?, kind=?, name=?, detail=?, expires=?, months=?, remind_days=?, renews_itself=?,
                       price=? WHERE id=?""", (*fields, renewal_id))
                audit("Renewal updated", fields[2])
                flash("Saved.", "success")
        return mutation(save, "business_renewals", b=b["id"])

    return SimpleNamespace(attention=attention, glance=glance)
