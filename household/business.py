"""Business: side gigs with their own clients, invoices, retainers and payments.

``register`` adds the pages and the daily ``invoices`` command. Invoice arithmetic and the PDF are in
invoicing.py, Stripe calls in stripepay.py, PayPal calls in paypalpay.py. Nothing is emailed to a client unless someone presses Send,
turns on a retainer's automatic sending, or turns on late reminders. Taxes, profit, billable extras and
renewals are in bizbooks.py.
"""
import re
from itertools import zip_longest
from urllib.parse import urlencode
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import click
from flask import abort, flash, g, has_request_context, jsonify, redirect, render_template, request, session, url_for

from . import bizbooks, bizdocs, invoicing, mailer, paypalpay, stripepay
from .finance import cents, label, merchant_key, next_due
from .invoicing import CADENCES, nice, usd

REMIND_AFTER, REMIND_EVERY, REMIND_MAX = 3, 7, 3  # days past due, days between, most per invoice
CHECK_EVERY = timedelta(minutes=3)  # the most often an open page asks about payments by itself
WATCH_DAYS = 120  # how long a payment link is checked after it was made, to notice returned payments
PAY_ERRORS = (stripepay.StripeError, paypalpay.PayPalError)
LINES = 3  # blank rows on a new invoice; "Add a line" adds more


def register(app, ctx):
    sql, db, show, mutation, audit = ctx.sql, ctx.db, ctx.show, ctx.mutation, ctx.audit
    stamp = lambda: datetime.now(timezone.utc).isoformat()

    # ---------------------------------------------------------------- reading
    def businesses():
        return [dict(r) for r in sql("SELECT * FROM business ORDER BY active DESC, created")]

    def current():
        """The business being looked at: the one picked, or the first. None before any is set up."""
        rows = businesses()
        wanted = request.args.get("b") or session.get("business")
        chosen = next((b for b in rows if b["id"] == wanted), rows[0] if rows else None)
        if chosen and session.get("business") != chosen["id"]:
            session["business"] = chosen["id"]
        return chosen

    def get_row(table, row_id):
        return dict(sql(f"SELECT * FROM {table} WHERE id=?", (row_id,)).fetchone() or abort(404))

    def invoice_rows(where="1=1", params=(), today=None):
        today, out = today or date.today(), []
        for r in sql(f"""SELECT invoice.*, business_client.name AS client_name, business_client.email AS client_email,
                            business.name AS business_name, business.stripe_mode,
                            (SELECT COALESCE(SUM(amount), 0) FROM invoice_line WHERE invoice_line.invoice=invoice.id) AS total,
                            (SELECT COALESCE(SUM(amount), 0) FROM invoice_payment WHERE invoice_payment.invoice=invoice.id) AS paid
                         FROM invoice JOIN business ON business.id=invoice.business
                         JOIN business_client ON business_client.id=invoice.client
                         WHERE {where} ORDER BY invoice.issued DESC, invoice.created DESC""", params):
            r = dict(r)
            r["total"], r["paid"] = int(r["total"]), int(r["paid"])
            link = sql("SELECT * FROM invoice_link WHERE invoice=? ORDER BY created DESC LIMIT 1", (r["id"],)).fetchone()
            r["pay_state"] = link["state"] if link else ""
            r["pay_url"] = link["url"] if link and link["active"] and not link["state"] else None
            r["balance"] = max(0, r["total"] - r["paid"])
            r["state"], r["state_name"] = invoicing.status(r, today)
            out.append(r)
        return out

    def get_invoice(invoice_id):
        rows = invoice_rows("invoice.id=?", (invoice_id,))
        return rows[0] if rows else abort(404)

    def invoice_lines(invoice_id):
        return [dict(r) for r in sql(
            """SELECT invoice_line.*, COALESCE(invoice_line_detail.kind, 'service') AS kind,
                      COALESCE(invoice_line_detail.unit, '') AS unit, COALESCE(invoice_line_text.detail, '') AS detail,
                      client_extra.id AS extra
               FROM invoice_line LEFT JOIN client_extra ON client_extra.line=invoice_line.id LEFT JOIN invoice_line_text ON invoice_line_text.line=invoice_line.id
               LEFT JOIN invoice_line_detail ON invoice_line_detail.line=invoice_line.id
               WHERE invoice_line.invoice=? ORDER BY position""", (invoice_id,))]

    def contacts(client_id):
        return [dict(r) for r in sql("SELECT * FROM business_contact WHERE client=? ORDER BY position", (client_id,))]

    def recipients(invoice):
        """Everyone at the client who gets the invoice, each address once."""
        found = {}
        for email in (invoice["client_email"], *(c["email"] for c in contacts(invoice["client"]))):
            found.setdefault(email.casefold(), email)
        return list(found.values())

    def schedule_lines(s):
        return [dict(r) for r in sql("SELECT * FROM invoice_schedule_line WHERE schedule=? ORDER BY position", (s["id"],))] or [
            dict(description=s["description"], quantity=100, rate=s["amount"], kind="service", unit="", detail="")]

    def schedule_bill(s, day):
        """A retainer's lines for the period starting ``day``, with the period in each line's details."""
        covers = invoicing.period_label(day, s["cadence"])
        return [(l["description"], l["quantity"], l["rate"], l["kind"], l["unit"], f"{l['detail']} ({covers})" if l["detail"] else covers)
                for l in schedule_lines(s)] + extra_lines(s["client"])

    def extra_lines(client_id):
        """Work and purchases waiting to be billed to a client, as invoice lines that remember which extra they are."""
        return [(x["description"], x["quantity"], x["rate"], x["kind"], x["unit"],
                 f"{x['detail']} ({nice(x['done_on'])})" if x["detail"] else nice(x["done_on"]), x["id"])
                for x in sql("SELECT * FROM client_extra WHERE client=? AND invoice IS NULL ORDER BY done_on, created", (client_id,))]

    def get_design(business_id):
        row = sql("SELECT * FROM business_design WHERE business=?", (business_id,)).fetchone()
        design = dict(invoicing.DESIGN, **(dict(row) if row else {}))
        design["logo"] = bytes(design["logo"]) if design["logo"] else None
        layout = sql("SELECT style FROM business_layout WHERE business=?", (business_id,)).fetchone()
        design["style"] = layout["style"] if layout else design["style"]
        return design

    def received(year, business=None):
        """Income per business in a year, by the date it was paid: invoice payments before Stripe's fee, plus
        deposits counted by hand. Test payments never count."""
        span, totals = (f"{year}-01-01", f"{year}-12-31"), {}
        for r in sql("""SELECT invoice.business, SUM(invoice_payment.amount) AS income,
                               SUM(COALESCE(invoice_payment.fee, 0)) AS fees
                        FROM invoice_payment JOIN invoice ON invoice.id=invoice_payment.invoice
                        WHERE invoice.test=0 AND invoice_payment.paid_on BETWEEN ? AND ? GROUP BY invoice.business""", span):
            totals[r["business"]] = [int(r["income"]), int(r["fees"])]
        for r in sql("""SELECT business_income.business, SUM(entry.amount) AS income FROM business_income
                        JOIN entry ON entry.id=business_income.entry WHERE entry.posted BETWEEN ? AND ?
                        AND entry.id NOT IN (SELECT entry FROM invoice_payment WHERE entry IS NOT NULL)
                        GROUP BY business_income.business""", span):
            totals.setdefault(r["business"], [0, 0])[0] += int(r["income"])
        return [dict(id=b["id"], name=b["name"], income=totals[b["id"]][0], fees=totals[b["id"]][1])
                for b in businesses() if b["id"] in totals and business in (None, b["id"])]

    def attention(today):
        """Business items for the Inbox. Runs on every page, so it stops early when nothing is open."""
        out = []
        for b in sql("SELECT id, name, stripe_status FROM business WHERE active=1 AND stripe_status<>''"):
            out.append(dict(key=f"stripe:{b['id']}:{today.isoformat()[:7]}", title=f"{b['name']}: payments need a look", detail=b["stripe_status"],
                            url=url("business_home", b=b["id"])))
        for i in invoice_rows("""invoice.test=0 AND (invoice.status='sending' OR (invoice.status='draft' AND
                                 (invoice.schedule IS NOT NULL OR invoice.send_error<>'')) OR (invoice.status='sent' AND
                                 (SELECT COALESCE(SUM(amount), 0) FROM invoice_payment WHERE invoice_payment.invoice=invoice.id) <
                                 (SELECT COALESCE(SUM(amount), 0) FROM invoice_line WHERE invoice_line.invoice=invoice.id)))""",
                              today=today):
            who = f"Invoice {i['number']} · {i['client_name']}"
            detail, deposits = None, likely_deposits(i)
            if i["send_error"]:
                detail = f"Not sent: {i['send_error']}" if i["status"] == "draft" else i["send_error"]
            elif i["state"] == "draft":
                detail = f"{usd(i['total'])} is ready to check and send"
            elif i["state"] == "sending":
                detail = "Sending was interrupted. Check whether the client got it, then send it again if not"
            elif i["state"] != "paid" and i["pay_state"] in ("failed", "returned"):
                detail = f"The payment of {usd(i['balance'])} didn't go through. Send the invoice again for a new pay link"
            elif deposits:
                detail = f"A {deposits[0]['method'].replace('Check', 'check')} deposit of {usd(i['balance'])} on {nice(deposits[0]['posted'])} may have paid this. Open it to confirm"
            elif i["state"] == "overdue":
                detail = f"{usd(i['balance'])} was due {nice(i['due'])}"
            if detail:
                out.append(dict(key=f"{i['id']}:{i['state']}:{i['pay_state']}" + (f":{deposits[0]['id'][:12]}" if deposits else ""), title=who, detail=detail,
                                url=url("invoice_page", invoice_id=i["id"])))
        return out + books.attention(today)

    def url(endpoint, **values):
        """A link, or None when there is no web request (the daily jobs)."""
        return url_for(endpoint, **values) if has_request_context() else None

    # ---------------------------------------------------------------- invoices
    def pay_key(b):
        return ctx.cipher.decrypt(b["stripe_secret"].encode()).decode() if b["stripe_secret"] else None

    def service(b):
        """Who makes the Pay button: 'Stripe', 'PayPal' or None. A business has one at a time, so an invoice never
        has two live pay pages. The stripe_ columns are for either one."""
        key = pay_key(b)
        return None if not key else "PayPal" if key.startswith("paypal:") else "Stripe"

    def link_service(link_id):
        return "Stripe" if link_id.startswith("plink_") else "PayPal"

    def provider(name):
        return paypalpay if name == "PayPal" else stripepay

    def pay_to(business_id):
        row = sql("SELECT * FROM business_pay_to WHERE business=?", (business_id,)).fetchone()
        return dict(row) if row else dict(zelle="", zelle_name="", venmo="")

    def direct_ways(invoice, business_id):
        """Ways to pay besides the Pay button, each drawn as a button with a line of explanation. Zelle has no link
        to open (it lives in each bank's app), so its button says where to send. Test invoices get no working link."""
        to, owed, out = pay_to(business_id), max(0, invoice["total"] - invoice["paid"]), []
        if owed and to["zelle"]:
            out.append(dict(name="Zelle", color="#6d1ed4", link=None, label=f"Zelle to {to['zelle']}",
                            hint=f"Zelle: in your bank's app, send {usd(owed)} to {to['zelle']}"
                                 + (f" ({to['zelle_name']})" if to["zelle_name"] else "")))
        if owed and to["venmo"]:
            out.insert(0, dict(name="Venmo", color="#0074de", label="Pay with Venmo", hint=f"Venmo: @{to['venmo']}",
                               link=None if invoice["test"] else f"https://venmo.com/{to['venmo']}?" + urlencode(
                                   dict(txn="pay", amount=f"{owed / 100:.2f}", note=f"Invoice {invoice['number']}"))))
        return out

    def likely_deposits(invoice):
        """Zelle, Venmo and check deposits for exactly what an invoice is owed, not yet used for anything. The banks
        don't say which invoice they're for, so a person confirms."""
        if invoice["status"] != "sent" or invoice["test"] or not invoice["balance"]:
            return []
        rows = sql("""SELECT entry.id, entry.posted, entry.memo, entry.amount, account.name AS account_name FROM entry
                      JOIN account ON account.id=entry.account LEFT JOIN excluded_entry ON excluded_entry.entry=entry.id
                      WHERE excluded_entry.entry IS NULL AND entry.amount=? AND entry.posted>=?
                      AND entry.id NOT IN (SELECT entry FROM invoice_payment WHERE entry IS NOT NULL)
                      AND entry.id NOT IN (SELECT entry FROM business_income) ORDER BY entry.posted""",
                   (invoice["balance"], invoice["issued"]))
        return [dict(r, method=method) for r in rows if (method := invoicing.deposit_method(r["memo"]))]

    def new_invoice(b, client, issued, lines, created_by, note="", schedule=None, due=None, auto=0):
        """Insert a draft and return its id, or None if this schedule date already has one."""
        if schedule and sql("SELECT 1 FROM invoice WHERE schedule=? AND schedule_date=?", schedule).fetchone():
            return None
        while True:  # skips numbers already used, for when the next number was set back
            sql("UPDATE business SET next_number=next_number+1 WHERE id=?", (b["id"],))
            row = sql("SELECT prefix, next_number FROM business WHERE id=?", (b["id"],)).fetchone()
            number = f"{row['prefix']}{row['next_number'] - 1}"
            if not sql("SELECT 1 FROM invoice WHERE business=? AND number=?", (b["id"], number)).fetchone():
                break
        invoice_id = uuid4().hex
        bill_to = "\n".join(p for p in (client["name"], client["contact"], client["address"]) if p)
        added = sql("""INSERT INTO invoice (id, business, client, number, issued, due, status, bill_to, note, schedule,
                                            schedule_date, auto, created, created_by)
                       VALUES (?, ?, ?, ?, ?, ?, 'draft', ?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING""",
                    (invoice_id, b["id"], client["id"], number, issued,
                     due or (date.fromisoformat(issued) + timedelta(days=b["terms_days"])).isoformat(),
                     bill_to, note, *(schedule or (None, None)), auto, stamp(), created_by)).rowcount
        if not added:
            return None
        save_lines(invoice_id, lines)
        return invoice_id

    def save_lines(invoice_id, lines):
        """Replace an invoice's lines: (description, quantity, rate, kind, unit, details, and the billable
        extra it is, if any). Extras whose line is gone go back to waiting."""
        sql("UPDATE client_extra SET invoice=NULL, line=NULL WHERE invoice=?", (invoice_id,))
        sql("DELETE FROM invoice_line_text WHERE line IN (SELECT id FROM invoice_line WHERE invoice=?)", (invoice_id,))
        sql("DELETE FROM invoice_line_detail WHERE line IN (SELECT id FROM invoice_line WHERE invoice=?)", (invoice_id,))
        sql("DELETE FROM invoice_line WHERE invoice=?", (invoice_id,))
        for position, (description, quantity, rate, kind, unit, detail, *extra) in enumerate(lines):
            line = uuid4().hex
            sql("INSERT INTO invoice_line VALUES (?, ?, ?, ?, ?, ?, ?)",
                (line, invoice_id, position, description, quantity, rate, invoicing.line_amount(quantity, rate)))
            sql("INSERT INTO invoice_line_detail VALUES (?, ?, ?)", (line, kind, unit))
            if detail:
                sql("INSERT INTO invoice_line_text VALUES (?, ?)", (line, detail))
            if extra and extra[0] and sql("""UPDATE client_extra SET invoice=?, line=? WHERE id=? AND invoice IS NULL
                                             AND client=(SELECT client FROM invoice WHERE id=?)""",
                                          (invoice_id, line, extra[0], invoice_id)).rowcount != 1:
                raise ValueError(f"{description} is already on another invoice.")

    def turn_off_links(invoice, b):
        """Stop every open pay link, so an invoice can't be paid twice. Raises one of PAY_ERRORS if one can't be."""
        for link in list(sql("SELECT * FROM invoice_link WHERE invoice=? AND active=1", (invoice["id"],))):
            key, name = pay_key(b), link_service(link["id"])
            if service(b) != name or bool(invoice["test"]) != (b["stripe_mode"] == "test"):
                raise ValueError(f"This invoice has a pay link from a {name} connection that isn't there any more. "
                                 f"Turn the link off in {name}, or connect it again first.")
            provider(name).turn_off(key, link["id"])
            sql("UPDATE invoice_link SET active=0 WHERE id=?", (link["id"],))
            db().commit()  # it is off there whatever happens next

    def pay_link(invoice, b):
        """The invoice's pay link for what is still owed, made when needed. None without Stripe or PayPal."""
        key = pay_key(b)
        if not key:
            return None
        link = sql("SELECT * FROM invoice_link WHERE invoice=? AND active=1 AND state='' ORDER BY created DESC",
                   (invoice["id"],)).fetchone()
        if link and link["amount"] == invoice["balance"] and link_service(link["id"]) == service(b):
            return link["url"]
        turn_off_links(invoice, b)
        title = f"{b['name']} invoice {invoice['number']}"
        if service(b) == "PayPal":
            link_id, link_url = paypalpay.create_link(key, invoice["number"], title, invoice["balance"])
        else:
            attempt = sql("SELECT COUNT(*) AS n FROM invoice_link WHERE invoice=?", (invoice["id"],)).fetchone()["n"]
            link_id, link_url = stripepay.create_link(key, invoice["id"], title, invoice["balance"], b["stripe_methods"],
                                                      f"{attempt}-{invoice['balance']}-{b['stripe_methods']}")
        sql("INSERT INTO invoice_link (id, invoice, url, amount, created) VALUES (?, ?, ?, ?, ?)",
            (link_id, invoice["id"], link_url, invoice["balance"], stamp()))
        db().commit()
        return link_url

    def deliver(invoice_id, kind="invoice", actor=None):
        """Email an invoice or a late reminder. Raises ValueError, leaving a first send as a draft."""
        invoice = invoice_rows("invoice.id=?", (invoice_id,))[0]
        b = get_row("business", invoice["business"])
        testing = b["stripe_mode"] == "test"
        if invoice["state"] in ("void", "paid", "processing"):
            raise ValueError(f"Invoice {invoice['number']} doesn't need sending: {invoice['state_name'].lower()}.")
        if not invoice["total"]:
            raise ValueError("Add at least one line with an amount first.")
        first = invoice["status"] == "draft"
        if not first and bool(invoice["test"]) != testing:
            raise ValueError("This invoice was sent in a different Stripe mode. Make a new one instead.")
        if first:
            # Only one request can move it out of draft, so a double tap doesn't send twice.
            if sql("UPDATE invoice SET status='sending', test=? WHERE id=? AND status='draft'",
                   (int(testing), invoice_id)).rowcount != 1:
                raise ValueError("That invoice is already being sent.")
            db().commit()
            invoice["test"] = int(testing)
        everyone = [b["email"]] if invoice["test"] else recipients(invoice)
        when = "due on receipt" if invoice["due"] <= invoice["issued"] else f"due {nice(invoice['due'])}"
        try:
            link = pay_link(invoice, b)
            reminder = kind == "reminder"
            lines, design, ways = invoice_lines(invoice_id), get_design(b["id"]), direct_ways(invoice, b["id"])
            subject = (f"{'[Test] ' if invoice['test'] else ''}{'Reminder: invoice' if reminder else 'Invoice'} "
                       f"{invoice['number']} from {b['name']}")
            opening = (f"A friendly reminder that invoice {invoice['number']} was due {nice(invoice['due'])}. If you've already "
                       "sent payment, thank you, and please ignore this." if reminder else
                       f"Here is invoice {invoice['number']}, {when}. "
                       + (design["message"] or "Thank you for your business."))
            dear = get_row("business_client", invoice["client"])["contact"] or invoice["client_name"]
            body = "\n\n".join(p for p in (
                f"Dear {dear},", opening, "\n".join(f"{l['description']}{' - ' + l['detail'] if l['detail'] else ''}: {usd(l['amount'])}" for l in lines),
                f"Amount due: {usd(invoice['balance'])}", f"Pay online: {link}" if link else "",
                "\n".join(w["hint"] + (f" {w['link']}" if w["link"] else "") for w in ways), invoice["note"], b["pay_note"],
                "\n".join(p for p in (b["name"], b["phone"], b["email"]) if p)) if p) + "\n"
            refused = ctx.send_mail(", ".join(everyone), subject, body,
                          html=render_template("email/invoice.html", b=b, invoice=invoice, link=link, dear=dear, reminder=reminder,
                                               ways=ways, service=service(b), opening=opening, title=subject, due=nice(invoice["due"]), design=design,
                                               tint=invoicing.tint(design), accent=invoicing.text_color(design), on_accent=invoicing.on_color(invoicing.text_color(design))),
                          attachments=[(re.sub(r"[^A-Za-z0-9._-]+", "-", f"Invoice-{invoice['number']}") + ".pdf",
                                        invoicing.pdf(b, invoice, lines, link, design, ways), "application/pdf")],
                          sender_name=b["name"], reply_to=b["email"], pictures=[("logo", design["logo"])] if design["logo"] else [])
        except (mailer.MailError, ValueError) as exc:  # PAY_ERRORS are ValueErrors
            db().rollback()
            if first:
                sql("UPDATE invoice SET status='draft', test=0, send_error=? WHERE id=?", (str(exc)[:300], invoice_id))
                db().commit()
            raise ValueError(f"Invoice {invoice['number']} wasn't sent. {exc}") from exc
        missed = [a for a in refused or () if a in everyone]
        to = ", ".join(a for a in everyone if a not in missed)
        sql("UPDATE invoice SET status='sent', send_error=?, sent_at=COALESCE(sent_at, ?) WHERE id=?",
            (f"The mail server refused {', '.join(missed)}. Check the address."[:300] if missed else "", stamp(), invoice_id))
        sql("INSERT INTO invoice_email VALUES (?, ?, ?, ?, ?)", (uuid4().hex, invoice_id, kind, to, stamp()))
        audit("Invoice reminder sent" if kind == "reminder" else "Invoice sent", f"{invoice['number']} · {to}", actor=actor)
        db().commit()
        return to

    def check_payments(actor=None, business=None, invoice=None):
        """Ask Stripe or PayPal about every open or recent pay link. Returns the invoice numbers newly paid."""
        paid_now, since = [], (datetime.now(timezone.utc) - timedelta(days=WATCH_DAYS)).isoformat()
        for b in businesses():
            if not b["stripe_secret"] or business not in (None, b["id"]):
                continue
            problem = ""
            try:
                key, name = pay_key(b), service(b)
                for link in list(sql("""SELECT invoice_link.*, invoice.number, invoice.status AS invoice_status FROM invoice_link
                                        JOIN invoice ON invoice.id=invoice_link.invoice
                                        WHERE invoice.business=? AND invoice.test=? AND invoice_link.state NOT IN ('failed','returned')
                                        AND (invoice_link.created>=? OR (invoice_link.active=1 AND invoice_link.state<>'paid'))""",
                                     (b["id"], int(b["stripe_mode"] == "test"), since))):
                    if invoice not in (None, link["invoice"]) or link_service(link["id"]) != name:
                        continue
                    result = provider(name).outcome(key, link["id"])
                    state = result["state"]
                    if state == "paid":
                        paid_on = result.get("paid_on") or datetime.fromtimestamp(result["created"]).date().isoformat()
                        sql("""INSERT INTO invoice_payment (id, invoice, paid_on, amount, fee, method, reference, created)
                               VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (reference)
                               DO UPDATE SET amount=excluded.amount, fee=COALESCE(excluded.fee, invoice_payment.fee)""",
                            (uuid4().hex, link["invoice"], paid_on, result["amount"], result["fee"], result["method"],
                             result["reference"], stamp()))
                        if link["state"] != "paid":
                            paid_now.append(link["number"])
                            audit("Invoice paid", f"{link['number']} · {usd(result['amount'])} · {result['method']}", actor=actor)
                        if link["invoice_status"] == "void":  # paid from a page that was already open
                            sql("UPDATE invoice SET status='sent' WHERE id=?", (link["invoice"],))
                    elif state == "returned":
                        sql("DELETE FROM invoice_payment WHERE reference=?", (result["reference"],))
                        audit("Invoice payment returned", link["number"], actor=actor)
                    if state == "canceled":  # turned off at PayPal; sending the invoice again makes a new one
                        sql("UPDATE invoice_link SET active=0 WHERE id=?", (link["id"],))
                    elif state != link["state"]:
                        # A link works once, so anything but an unused one is finished.
                        sql("UPDATE invoice_link SET state=?, active=? WHERE id=?", (state, 0 if state else link["active"], link["id"]))
                    db().commit()
            except PAY_ERRORS as exc:
                db().rollback()
                problem = str(exc)[:300]
            sql("UPDATE business SET stripe_status=?, stripe_checked=? WHERE id=?", (problem, stamp(), b["id"]))
            db().commit()
        match_deposits(actor)
        return paid_now

    def match_deposits(actor=None):
        """Tie payments to the bank deposits they arrived as. Stripe and PayPal pass on what is left after
        their fee. Only a single clear match counts, and one deposit is never used twice."""
        for p in list(sql("""SELECT invoice_payment.*, invoice.number FROM invoice_payment
                             JOIN invoice ON invoice.id=invoice_payment.invoice LEFT JOIN entry ON entry.id=invoice_payment.entry
                             WHERE invoice.test=0 AND entry.id IS NULL ORDER BY invoice_payment.paid_on""")):
            online = None if p["reference"] == p["id"] else "stripe" if p["method"].endswith("(Stripe)") else "paypal"
            if p["fee"] is None:
                continue
            paid = date.fromisoformat(p["paid_on"])
            found = list(sql("""SELECT entry.id, entry.category, entry.account, entry.memo, account.kind FROM entry
                                JOIN account ON account.id=entry.account
                                LEFT JOIN excluded_entry ON excluded_entry.entry=entry.id
                                WHERE excluded_entry.entry IS NULL AND entry.amount=? AND entry.posted BETWEEN ? AND ?
                                AND entry.id NOT IN (SELECT entry FROM invoice_payment WHERE entry IS NOT NULL)""",
                             (p["amount"] - (p["fee"] or 0), (paid - timedelta(days=0 if online else 5)).isoformat(),
                              (paid + timedelta(days=14)).isoformat())))
            if online:
                # A PayPal account kept in the app gets the money first; its transfer to the bank is a second entry.
                found = [e for e in found if online == "paypal" and e["kind"] == "PayPal"] or \
                        [e for e in found if online in e["memo"].casefold()]
            if len(found) != 1:
                continue
            entry = found[0]
            sql("UPDATE invoice_payment SET entry=? WHERE id=?", (entry["id"], p["id"]))
            if entry["category"] == "Uncategorized" or (
                    entry["category"] == "Transfer" and p["method"] == "Check" and invoicing.deposit_method(entry["memo"]) == "Check"):
                sql("UPDATE entry SET category='Income' WHERE id=?", (entry["id"],))
            audit("Invoice deposit matched", p["number"], entry["account"], actor=actor)
        db().commit()

    def run_schedules(today, actor):
        """Make every repeating invoice that has come due, and email the automatic ones. A business in
        test mode is skipped, so a real client is never billed with a test link. Returns (sent, problems)."""
        sent, problems = [], []
        for s in list(sql("""SELECT invoice_schedule.* FROM invoice_schedule JOIN business ON business.id=invoice_schedule.business
                             JOIN business_client ON business_client.id=invoice_schedule.client
                             WHERE invoice_schedule.active=1 AND business.active=1 AND business_client.active=1
                             AND business.stripe_mode<>'test' AND invoice_schedule.next_date<=?""", (today.isoformat(),))):
            b, client, due = get_row("business", s["business"]), get_row("business_client", s["client"]), s["next_date"]
            while due <= today.isoformat():
                new_invoice(b, client, today.isoformat(), schedule_bill(s, date.fromisoformat(due)), actor,
                            schedule=(s["id"], due), auto=s["auto"])
                due = next_due(due, s["anchor"], s["cadence"])
            sql("UPDATE invoice_schedule SET next_date=? WHERE id=?", (due, s["id"]))
            db().commit()
        # Includes automatic ones that couldn't be sent yesterday.
        for i in invoice_rows("invoice.status='draft' AND invoice.auto=1 AND business.active=1 AND business.stripe_mode<>'test'"):
            try:
                sent.append((i["number"], deliver(i["id"], actor=actor)))
            except ValueError as exc:
                problems.append(str(exc))
        return sent, problems

    def run_reminders(today, actor):
        sent, problems = [], []
        for i in invoice_rows("invoice.status='sent' AND invoice.test=0 AND business.remind=1 AND business.active=1 "
                              "AND business.stripe_mode<>'test' AND invoice.due<=?",
                              ((today - timedelta(days=REMIND_AFTER)).isoformat(),), today):
            # A failed payment needs a person to look first, and so does a deposit that may have paid it.
            if i["state"] != "overdue" or i["pay_state"] in ("failed", "returned") or likely_deposits(i):
                continue
            past = [r["sent"] for r in sql("SELECT sent FROM invoice_email WHERE invoice=? ORDER BY sent", (i["id"],))]
            count = sql("SELECT COUNT(*) AS n FROM invoice_email WHERE invoice=? AND kind='reminder'", (i["id"],)).fetchone()["n"]
            if count >= REMIND_MAX or (past and past[-1][:10] > (today - timedelta(days=REMIND_EVERY)).isoformat() and count) \
                    or (past and past[-1][:10] > (today - timedelta(days=REMIND_AFTER)).isoformat()):
                continue
            try:
                sent.append((i["number"], deliver(i["id"], "reminder", actor)))
            except ValueError as exc:
                problems.append(str(exc))
        return sent, problems

    @app.cli.command("invoices")
    def invoices_cli():
        """Check for payments, send retainers that are due and late reminders (run daily from cron)."""
        ctx.apply_zone()
        actor, today = "scheduled invoices", date.today()
        for number in check_payments(actor):
            click.echo(f"{number}: paid")
        sent, problems = run_schedules(today, actor)
        blocked = [b["name"] for b in businesses() if b["stripe_status"]]
        late, more = ([], []) if blocked else run_reminders(today, actor)  # never chase someone who may have paid
        for number, to in sent + late:
            click.echo(f"{number}: emailed to {to}")
        for problem in problems + more + [f"{name}: couldn't check for online payments" for name in blocked]:
            click.echo(problem, err=True)
        if problems or more or blocked:
            raise SystemExit(1)

    # ---------------------------------------------------------------- forms
    def block(raw, limit=400):
        """A few lines of text, such as an address, with each line tidied."""
        lines = [" ".join(line.split()) for line in (raw or "").splitlines()]
        return "\n".join(line for line in lines if line)[:limit]

    def whole(raw, low, high, message):
        if not re.fullmatch(r"[0-9]{1,9}", (raw or "").strip()) or not low <= int(raw) <= high:
            raise ValueError(message)
        return int(raw)

    def a_date(raw, message):
        try:
            return date.fromisoformat(raw or "").isoformat()
        except ValueError:
            raise ValueError(message) from None

    def an_email(raw, message):
        return mailer.valid_address(raw) or _fail(message)

    def _fail(message):
        raise ValueError(message)

    def business_fields(form):
        prefix = (form.get("prefix") or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9-]{0,12}", prefix):
            raise ValueError("Use letters, numbers and dashes for the invoice prefix, like JC-.")
        return (label(form.get("name", ""), 120), ctx.owner_value(form.get("owner", "0")),
                an_email(form.get("email"), "Enter the email address clients should reply to."),
                " ".join((form.get("phone") or "").split())[:40], block(form.get("address")), prefix,
                whole(form.get("next_number") or "1001", 1, 99_999_999, "Enter the next invoice number, like 1001."),
                whole(form.get("terms_days") or "15", 0, 120, "Enter the days to pay, from 0 to 120."),
                block(form.get("pay_note")), 1 if form.get("remind") else 0)

    def client_fields(form):
        return (label(form.get("name", ""), 120), " ".join((form.get("contact") or "").split())[:120],
                an_email(form.get("email"), "Enter the client's email address. Invoices go there."), block(form.get("address")))

    def save_contacts(client_id, form):
        rows = []
        for name, email in zip_longest(form.getlist("contact_name"), form.getlist("contact_email"), fillvalue=""):
            name = " ".join(name.split())[:120]
            if name or email.strip():
                rows.append((name, an_email(email, f"Enter a valid email address for {name or 'each contact'}.")))
        if len(rows) > 10:
            raise ValueError("A client can have up to 10 more contacts.")
        sql("DELETE FROM business_contact WHERE client=?", (client_id,))
        for position, row in enumerate(rows):
            sql("INSERT INTO business_contact VALUES (?, ?, ?, ?, ?)", (uuid4().hex, client_id, position, *row))

    def pick_client(b, client_id):
        return dict(sql("SELECT * FROM business_client WHERE id=? AND business=? AND active=1", (client_id, b["id"])).fetchone()
                    or _fail("Choose a client."))

    def positive(raw):
        amount = cents(raw or "")
        return amount if amount > 0 else _fail("Enter an amount above zero.")

    def kind_and_unit(kind, unit):
        kind = kind or "service"
        if kind not in invoicing.KINDS:
            raise ValueError("Choose service or product.")
        return kind, " ".join((unit or "").split())[:12]

    def items(b, active=True):
        return [dict(r) for r in sql(f"""SELECT business_item.*, COALESCE(business_item_text.detail, '') AS detail FROM business_item
                                         LEFT JOIN business_item_text ON business_item_text.item=business_item.id WHERE business=? {'AND active=1' if active else ''}
                                         ORDER BY active DESC, kind DESC, LOWER(name)""", (b["id"],))]

    def form_lines(form):
        lines = []
        for description, quantity, rate, kind, unit, detail, extra in zip_longest(
                *(form.getlist(f) for f in ("description", "quantity", "rate", "kind", "unit", "detail", "extra")), fillvalue=""):
            if not description.strip() and not rate.strip():
                continue
            lines.append((label(description, 200), invoicing.quantity(quantity), positive(rate), *kind_and_unit(kind, unit),
                          " ".join(detail.split())[:300], extra))
        if len(lines) > 500:
            raise ValueError("An invoice can have up to 500 lines.")
        return lines or _fail("Add at least one line with a description and an amount.")

    # ---------------------------------------------------------------- pages
    def check_due(b):
        """Whether an open page should ask about payments: something sent is unpaid, and nobody asked just now."""
        before = (datetime.now(timezone.utc) - CHECK_EVERY).isoformat()
        return bool(b["stripe_secret"] and g.user["role"] != "viewer" and (b["stripe_checked"] or "") < before and sql(
            """SELECT 1 FROM invoice_link JOIN invoice ON invoice.id=invoice_link.invoice WHERE invoice.business=? AND invoice.test=?
               AND (invoice_link.active=1 OR invoice_link.state='processing')""",
            (b["id"], int(b["stripe_mode"] == "test"))).fetchone())

    def page(template, b, **values):
        return show(template, b=dict(b, service=service(b), check_due=check_due(b)) if b else b, businesses=businesses(), mail_ready=bool(ctx.mail_config()), **values)

    @app.route("/business", methods=["GET", "POST"])
    def business_home():
        if request.method == "POST":
            def save():
                fields, business_id = business_fields(request.form), uuid4().hex
                sql("""INSERT INTO business (id, name, owner, email, phone, address, prefix, next_number, terms_days, pay_note,
                                             remind, created) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (business_id, *fields, stamp()))
                audit("Business added", fields[0])
                session["business"] = business_id
                flash(f"{fields[0]} is set up. Add a client next.", "success")
            return mutation(save, "business_home")
        b = current()
        if not b or request.args.get("new"):
            return page("business_setup.html", None, first=not b)
        today, years = date.today(), ctx.tax_years()
        year = request.args.get("year", today.year, type=int)
        year = year if year in years else today.year
        money_in = (received(year, b["id"]) or [dict(income=0, fees=0)])[0]
        several, (mine, others) = len(businesses()) > 1, cost_lines(b, year)
        costs, loose = {}, {}
        for group, lines in ((costs, mine), (loose, others)):
            for line in lines:
                group[line["merchant"]] = group.get(line["merchant"], 0) + line["counts"]
        spent = sum(costs.values()) + money_in["fees"]
        invoices = invoice_rows("invoice.business=?", (b["id"],))
        waiting = [i for i in invoices if i["state"] in ("sent", "partial", "overdue", "processing", "sending") and not i["test"]]
        query = " ".join((request.args.get("q") or "").split())[:80]
        deposits = [dict(r) for r in sql(
            """SELECT entry.id, entry.posted, entry.memo, entry.amount, account.name AS account_name,
                      business_income.business AS counted FROM entry JOIN account ON account.id=entry.account
               LEFT JOIN excluded_entry ON excluded_entry.entry=entry.id LEFT JOIN business_income ON business_income.entry=entry.id
               WHERE excluded_entry.entry IS NULL AND entry.amount>0 AND entry.category<>'Transfer'
               AND entry.posted BETWEEN ? AND ?
               AND entry.id NOT IN (SELECT entry FROM invoice_payment WHERE entry IS NOT NULL) ORDER BY entry.posted DESC""",
            (f"{year}-01-01", f"{year}-12-31"))]
        if b["stripe_secret"]:  # its deposits are already counted through the invoices they paid
            deposits = [d for d in deposits if d["counted"] or service(b).casefold() not in d["memo"].casefold()]
        return page("business_home.html", b, glance=books.glance(b, today), year=year, years=years[:4], income=money_in["income"], fees=money_in["fees"],
                    costs=sorted(costs.items(), key=lambda c: -c[1]), loose=sorted(loose.items(), key=lambda c: -c[1]),
                    spent=spent, waiting=waiting, owed=sum(i["balance"] for i in waiting), recent=invoices[:6], several=several,
                    schedules=schedules(b), designed=bool(sql("SELECT 1 FROM business_design WHERE business=?", (b["id"],)).fetchone()), has_client=bool(clients(b)), query=query,
                    counted=[d for d in deposits if d["counted"] == b["id"]],
                    found=[d for d in deposits if not d["counted"] and query.casefold() in d["memo"].casefold()][:60] if query else [])

    def cost_lines(b, year):
        """Purchases marked Business in a year: (this business's, those not given to any business yet). With one
        business they are all its own."""
        homes, several = {r["merchant"]: r["business"] for r in sql("SELECT * FROM business_merchant")}, len(businesses()) > 1
        mine, loose = [], []
        for line in ctx.tax_summary(year)["lines"]:
            if line["kind"] == "business":
                home = homes.get(line["merchant"]) or (None if several else b["id"])
                if home in (None, b["id"]):
                    (mine if home else loose).append(line)
        return mine, loose

    def clients(b):
        return [dict(r) for r in sql("SELECT * FROM business_client WHERE business=? ORDER BY active DESC, name", (b["id"],))]

    def schedules(b):
        return [dict(r) for r in sql(
            """SELECT invoice_schedule.*, business_client.name AS client_name, business_client.active AS client_active
               FROM invoice_schedule JOIN business_client ON business_client.id=invoice_schedule.client
               WHERE invoice_schedule.business=? ORDER BY invoice_schedule.active DESC, next_date""", (b["id"],))]

    @app.route("/business/settings", methods=["GET", "POST"])
    def business_settings():
        b = current()
        if not b:
            return redirect(url_for("business_home"))
        if request.method == "POST":
            # The form names its business, in case another tab switched the current one.
            b = get_row("business", request.form.get("business", ""))

            def save():
                if request.form.get("action") == "active":
                    sql("UPDATE business SET active=? WHERE id=?", (0 if b["active"] else 1, b["id"]))
                    audit("Business " + ("closed" if b["active"] else "reopened"), b["name"])
                    if not b["active"]:
                        roll_forward(b["id"])
                    return
                fields = business_fields(request.form)
                sql("""UPDATE business SET name=?, owner=?, email=?, phone=?, address=?, prefix=?, next_number=?, terms_days=?,
                       pay_note=?, remind=? WHERE id=?""", (*fields, b["id"]))
                audit("Business updated", fields[0])
                flash("Saved.", "success")
            return mutation(save, "business_settings", b=b["id"])
        return page("business_settings.html", b)

    def roll_forward(business_id):
        """After a pause, start repeating invoices from the next date, not with a pile of missed ones."""
        for s in list(sql("SELECT * FROM invoice_schedule WHERE business=?", (business_id,))):
            sql("UPDATE invoice_schedule SET next_date=? WHERE id=?",
                (invoicing.upcoming(s["next_date"], s["anchor"], s["cadence"], date.today()), s["id"]))

    def design_fields(form, saved):
        """The design in the form, not yet saved, so it can be previewed."""
        style, accent = form.get("style"), (form.get("accent") or "").strip().lower()
        if style not in invoicing.STYLES:
            raise ValueError("Choose a style.")
        if not re.fullmatch(r"#[0-9a-f]{6}", accent):
            raise ValueError("Choose a color.")
        upload = request.files.get("logo")
        payload = upload.stream.read(invoicing.MAX_LOGO + 1) if upload and upload.filename else None
        return dict(style=style, accent=accent, title=label(form.get("title") or "Invoice", 24), message=block(form.get("message"), 300),
                    footer=block(form.get("footer"), 1500), show_name=1 if form.get("show_name") else 0,
                    show_quantity=1 if form.get("show_quantity") else 0,
                    logo=invoicing.logo_png(payload) if payload else None if form.get("remove_logo") else saved["logo"])

    @app.route("/business/design", methods=["GET", "POST"])
    def business_design():
        b = current()
        if not b:
            return redirect(url_for("business_home"))
        if request.method == "POST":
            b = get_row("business", request.form.get("business", ""))
            saved = get_design(b["id"])
            if request.form.get("action") == "preview":
                try:
                    design = design_fields(request.form, saved)
                except ValueError as exc:
                    flash(str(exc), "error")
                    return redirect(url_for("business_design", b=b["id"]))
                today = date.today()
                lines = [dict(description=d, quantity=q, rate=r, amount=invoicing.line_amount(q, r), kind=k, unit=u, detail=t) for d, q, r, k, u, t in (
                    ("Monthly services", 100, 50000, "service", "", today.strftime("%B %Y")),
                    ("On-site support", 250, 9000, "service", "hours", "Setting up new computers"),
                    ("Network switch", 200, 4500, "product", "each", ""))]
                sample = dict(number=f"{b['prefix']}{b['next_number']}", test=0, bill_to="Sample Client\n123 Main Street\nAnytown", paid=0,
                              issued=today.isoformat(), due=(today + timedelta(days=b["terms_days"])).isoformat(),
                              total=sum(l["amount"] for l in lines), note="A note to the client goes here.")
                return app.response_class(invoicing.pdf(b, sample, lines, None, design, direct_ways(sample, b["id"])), mimetype="application/pdf")

            def save():
                design = design_fields(request.form, saved)
                names = ("style", "accent", "title", "message", "footer", "show_name", "show_quantity", "logo")
                sql(f"""INSERT INTO business_design (business, {', '.join(names)}, updated) VALUES (?, {', '.join('?' * len(names))}, ?)
                        ON CONFLICT (business) DO UPDATE SET {', '.join(f'{n}=excluded.{n}' for n in names)}, updated=excluded.updated""",
                    (b["id"], *("classic" if n == "style" else design[n] for n in names), stamp()))
                sql("INSERT INTO business_layout VALUES (?, ?) ON CONFLICT (business) DO UPDATE SET style=excluded.style",
                    (b["id"], design["style"]))
                audit("Invoice design saved", b["name"])
                flash("Invoice design saved.", "success")
            return mutation(save, "business_design", b=b["id"])
        return page("business_design.html", b, design=get_design(b["id"]), styles=invoicing.STYLES)

    @app.get("/business/<business_id>/logo")
    def business_logo(business_id):
        return app.response_class(get_design(business_id)["logo"] or abort(404), mimetype="image/png")

    def item_fields(form):
        kind, unit = kind_and_unit(form.get("kind"), form.get("unit"))
        return kind, label(form.get("name", ""), 200), unit, positive(form.get("price"))

    def save_item_text(item_id):
        detail = " ".join((request.form.get("detail") or "").split())[:300]
        sql("DELETE FROM business_item_text WHERE item=?", (item_id,))
        if detail:
            sql("INSERT INTO business_item_text VALUES (?, ?)", (item_id, detail))

    @app.route("/business/items", methods=["GET", "POST"])
    def business_items():
        b = current()
        if not b:
            return redirect(url_for("business_home"))
        if request.method == "POST":
            b = get_row("business", request.form.get("business", ""))

            def save():
                fields, item_id = item_fields(request.form), uuid4().hex
                sql("INSERT INTO business_item (id, business, kind, name, unit, price, created) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (item_id, b["id"], *fields, stamp()))
                save_item_text(item_id)
                audit("Item added", f"{fields[1]} · {usd(fields[3])}")
                flash(f"{fields[1]} added.", "success")
            return mutation(save, "business_items", b=b["id"])
        return page("business_items.html", b, items=items(b, active=False))

    @app.post("/business/items/<item_id>")
    def update_item(item_id):
        item = get_row("business_item", item_id)

        def save():
            if request.form.get("action") == "active":
                sql("UPDATE business_item SET active=? WHERE id=?", (0 if item["active"] else 1, item_id))
                audit("Item " + ("archived" if item["active"] else "restored"), item["name"])
                return
            fields = item_fields(request.form)
            sql("UPDATE business_item SET kind=?, name=?, unit=?, price=? WHERE id=?", (*fields, item_id))
            save_item_text(item_id)
            audit("Item updated", f"{fields[1]} · {usd(fields[3])}")
            flash(f"{fields[1]} saved. Invoices already made keep their price.", "success")
        return mutation(save, "business_items", b=item["business"])

    @app.route("/business/payments", methods=["GET", "POST"])
    def admin_business_payments():  # the admin_ name puts it behind the admin unlock
        b = current()
        if not b:
            return redirect(url_for("business_home"))
        if request.method == "POST":
            b = get_row("business", request.form.get("business", ""))

            def save():
                open_links = sql("""SELECT COUNT(*) AS n FROM invoice_link JOIN invoice ON invoice.id=invoice_link.invoice
                                    WHERE invoice.business=? AND invoice.test=0 AND invoice.status='sent'
                                    AND (invoice_link.active=1 OR invoice_link.state='processing')""", (b["id"],)).fetchone()["n"]
                form, was = request.form, service(b)
                action = form.get("action")
                if action == "direct":
                    save_direct(b, form)
                    return
                if action == "remove":
                    if open_links:
                        raise ValueError("Some invoices still have a working pay link. Wait until they're paid, or void them first.")
                    sql("UPDATE business SET stripe_secret=NULL, stripe_mode='', stripe_status='' WHERE id=?", (b["id"],))
                    if b["stripe_mode"] == "test":
                        roll_forward(b["id"])
                    audit(f"{was or 'Online payments'} disconnected", b["name"])
                    flash(f"{was} is disconnected. Also delete its key there.", "success")
                    return
                if action == "paypal":
                    name, mode = "PayPal", form.get("mode")
                    if mode not in paypalpay.HOSTS:
                        raise ValueError("Choose Practice or Live.")
                    key = paypalpay.pack(mode, (form.get("client_id") or "").strip(), (form.get("secret") or "").strip())
                    if not key:
                        raise ValueError("Paste both the client ID and the secret from PayPal's developer dashboard.")
                else:
                    name, key, methods = "Stripe", (form.get("key") or "").strip(), form.get("methods")
                    if methods not in stripepay.METHODS:
                        raise ValueError("Choose how clients can pay.")
                    sql("UPDATE business SET stripe_methods=? WHERE id=?", (methods, b["id"]))
                    mode = stripepay.key_mode(key)
                    if key and not mode:
                        raise ValueError("That isn't a Stripe secret or restricted key. It starts with rk_ or sk_.")
                if key:
                    if open_links and (mode == "test" or was not in (None, name)):
                        raise ValueError(f"Some invoices still have a working pay link, so {'test mode' if mode == 'test' else 'changing to ' + name} "
                                         "has to wait until they're paid or voided.")
                    provider(name).check(key)
                    if b["stripe_mode"] == "test" and mode == "live":
                        roll_forward(b["id"])
                    sql("UPDATE business SET stripe_secret=?, stripe_mode=?, stripe_status='', stripe_checked=? WHERE id=?",
                        (ctx.cipher.encrypt(key.encode()).decode(), mode, stamp(), b["id"]))
                    audit(f"{name} connected", f"{b['name']} · {mode} mode")
                flash("Payment settings saved.", "success")
            return mutation(save, "admin_business_payments", b=b["id"])
        return page("business_payments.html", b, to=pay_to(b["id"]))

    def save_direct(b, form):
        """Save where Zelle and Venmo payments go. Blank takes one off invoices."""
        zelle, venmo = " ".join((form.get("zelle") or "").split()), (form.get("venmo") or "").strip().lstrip("@")
        if zelle and not mailer.valid_address(zelle):
            digits = re.sub(r"[\s().+-]", "", zelle)
            digits = digits[1:] if len(digits) == 11 and digits[0] == "1" else digits
            if not re.fullmatch(r"[0-9]{10}", digits):
                raise ValueError("Enter the email address or US mobile number you use with Zelle.")
            zelle = f"({digits[:3]}) {digits[3:6]}-{digits[6:]}"
        if venmo and not re.fullmatch(r"[A-Za-z0-9_-]{5,30}", venmo):
            raise ValueError("Enter your Venmo username, like @your-business.")
        sql("""INSERT INTO business_pay_to VALUES (?, ?, ?, ?, ?) ON CONFLICT (business) DO UPDATE SET zelle=excluded.zelle,
               zelle_name=excluded.zelle_name, venmo=excluded.venmo, updated=excluded.updated""",
            (b["id"], zelle, " ".join((form.get("zelle_name") or "").split())[:80], venmo, stamp()))
        audit("Zelle and Venmo details saved", b["name"])
        flash("Saved. Invoices you send from now on show these.", "success")

    @app.route("/business/clients", methods=["GET", "POST"])
    def business_clients():
        b = current()
        if not b:
            return redirect(url_for("business_home"))
        if request.method == "POST":
            b = get_row("business", request.form.get("business", ""))

            def save():
                fields, client_id = client_fields(request.form), uuid4().hex
                sql("INSERT INTO business_client (id, business, name, contact, email, address, created) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (client_id, b["id"], *fields, stamp()))
                save_contacts(client_id, request.form)
                audit("Client added", f"{fields[0]} · {b['name']}")
                flash(f"{fields[0]} added.", "success")
            return mutation(save, "business_clients", b=b["id"])
        return page("business_clients.html", b, clients=[dict(c, contacts=contacts(c["id"])) for c in clients(b)], cadences=CADENCES,
                    schedules=[dict(s, lines=for_form(schedule_lines(s))) for s in schedules(b)], items=items(b))

    @app.post("/business/clients/<client_id>")
    def update_client(client_id):
        client = get_row("business_client", client_id)

        def save():
            if request.form.get("action") == "active":
                sql("UPDATE business_client SET active=? WHERE id=?", (0 if client["active"] else 1, client_id))
                if not client["active"]:
                    roll_forward(client["business"])
                audit("Client " + ("archived" if client["active"] else "restored"), client["name"])
                return
            fields = client_fields(request.form)
            sql("UPDATE business_client SET name=?, contact=?, email=?, address=? WHERE id=?", (*fields, client_id))
            save_contacts(client_id, request.form)
            # Drafts haven't gone out, so they follow the client's new details.
            sql("UPDATE invoice SET bill_to=? WHERE client=? AND status='draft'",
                ("\n".join(p for p in (fields[0], fields[1], fields[3]) if p), client_id))
            audit("Client updated", fields[0])
            flash(f"{fields[0]} saved.", "success")
        return mutation(save, "business_clients", b=client["business"])

    def for_form(lines):
        return [dict(l, quantity=invoicing.quantity_text(l["quantity"])) for l in lines]

    def schedule_fields(form):
        """The invoice_schedule columns, and the lines it bills."""
        cadence = form.get("cadence")
        if cadence not in CADENCES:
            raise ValueError("Choose how often to send it.")
        next_date = a_date(form.get("next_date"), "Choose the next date to send it.")
        if next_date < date.today().isoformat():
            raise ValueError("The next invoice date can't be in the past.")
        lines = form_lines(form)
        return (" + ".join(l[0] for l in lines)[:300], sum(invoicing.line_amount(l[1], l[2]) for l in lines) or _fail("Enter an amount above zero."),
                cadence, next_date, int(next_date[-2:]), 1 if form.get("auto") else 0), lines

    def save_schedule_lines(schedule_id, lines):
        sql("DELETE FROM invoice_schedule_line WHERE schedule=?", (schedule_id,))
        for position, line in enumerate(lines):
            sql("INSERT INTO invoice_schedule_line VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", (uuid4().hex, schedule_id, position, *line[:6]))

    @app.post("/business/retainers")
    def add_schedule():
        b = get_row("business", request.form.get("business", ""))

        def save():
            client, (fields, lines), schedule_id = pick_client(b, request.form.get("client")), schedule_fields(request.form), uuid4().hex
            sql("""INSERT INTO invoice_schedule (id, business, client, description, amount, cadence, next_date, anchor, auto, created)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""", (schedule_id, b["id"], client["id"], *fields, stamp()))
            save_schedule_lines(schedule_id, lines)
            audit("Recurring invoice added", f"{client['name']} · {usd(fields[1])} {fields[2].lower()}")
            flash(f"{client['name']} will be invoiced {usd(fields[1])} {fields[2].lower()}, starting {nice(fields[3])}.", "success")
        return mutation(save, "business_clients", b=b["id"], _anchor="recurring")

    @app.post("/business/retainers/<schedule_id>")
    def update_schedule(schedule_id):
        s = get_row("invoice_schedule", schedule_id)
        action, made = request.form.get("action"), []

        def save():
            if action == "active":
                sql("UPDATE invoice_schedule SET active=?, next_date=? WHERE id=?",
                    (0 if s["active"] else 1, invoicing.upcoming(s["next_date"], s["anchor"], s["cadence"], date.today())
                     if not s["active"] else s["next_date"], schedule_id))
                audit("Recurring invoice " + ("paused" if s["active"] else "resumed"), s["description"])
            elif action == "delete":  # invoices made from it keep their own lines
                sql("DELETE FROM invoice_schedule_line WHERE schedule=?", (schedule_id,))
                sql("DELETE FROM invoice_schedule WHERE id=?", (schedule_id,))
                audit("Recurring invoice deleted", f"{s['description']} · {usd(s['amount'])}")
                flash("Recurring invoice deleted. Invoices already made from it stay.", "success")
            elif action == "now":
                b = get_row("business", s["business"])
                made.append(new_invoice(b, pick_client(b, s["client"]), date.today().isoformat(),
                                        schedule_bill(s, date.today()), g.user["name"]))
                flash("Here's a draft. The schedule isn't changed by it.", "success")
            else:
                fields, lines = schedule_fields(request.form)
                # Keep the 31st as the 31st when a short month moved this date earlier.
                anchor = s["anchor"] if fields[3] == s["next_date"] else fields[4]
                sql("""UPDATE invoice_schedule SET description=?, amount=?, cadence=?, next_date=?, anchor=?, auto=? WHERE id=?""",
                    (*fields[:4], anchor, fields[5], schedule_id))
                save_schedule_lines(schedule_id, lines)
                audit("Recurring invoice updated", f"{fields[0]} · {usd(fields[1])}")
                flash("Saved.", "success")
        response = mutation(save, "business_clients", b=s["business"], _anchor="recurring")
        return redirect(url_for("invoice_page", invoice_id=made[0])) if made else response

    @app.get("/business/invoices")
    def business_invoices():
        b = current()
        if not b:
            return redirect(url_for("business_home"))
        return page("business_invoices.html", b, invoices=invoice_rows("invoice.business=?", (b["id"],)))

    @app.route("/business/invoices/new", methods=["GET", "POST"])
    def new_invoice_page():
        b = current()
        if not b:
            return redirect(url_for("business_home"))
        if request.method == "POST":
            b, made = get_row("business", request.form.get("business", "")), []

            def save():
                issued = a_date(request.form.get("issued"), "Choose the invoice date.")
                due = (request.form.get("due") or "").strip()
                due = a_date(due, "Choose the due date.") if due else None
                if due and due < issued:
                    raise ValueError("The due date can't be before the invoice date.")
                made.append(new_invoice(b, pick_client(b, request.form.get("client")), issued, form_lines(request.form),
                                        g.user["name"], block(request.form.get("note")), due=due))
                audit("Invoice drafted", get_row("invoice", made[0])["number"])
            response = mutation(save, "new_invoice_page", b=b["id"])
            return redirect(url_for("invoice_page", invoice_id=made[0])) if made else response
        return page("invoice_form.html", b, invoice=None, lines=[], blank=LINES, items=items(b), clients=[c for c in clients(b) if c["active"]])

    @app.get("/business/invoices/<invoice_id>")
    def invoice_page(invoice_id):
        invoice = get_invoice(invoice_id)
        b = get_row("business", invoice["business"])
        session["business"] = b["id"]
        payments = [dict(r) for r in sql(
            """SELECT invoice_payment.*, entry.posted AS deposited, entry.account, account.name AS account_name
               FROM invoice_payment LEFT JOIN entry ON entry.id=invoice_payment.entry LEFT JOIN account ON account.id=entry.account
               WHERE invoice_payment.invoice=? ORDER BY paid_on""", (invoice_id,))]
        return page("invoice.html", b, invoice=invoice, groups=invoicing.groups(invoice_lines(invoice_id)), payments=payments,
                    quantity=invoicing.quantity_text, to=recipients(invoice), likely=likely_deposits(invoice),
                    waiting=extra_lines(invoice["client"]) if invoice["status"] == "draft" else [],
                    emails=list(sql("SELECT * FROM invoice_email WHERE invoice=? ORDER BY sent DESC", (invoice_id,))))

    @app.route("/business/invoices/<invoice_id>/edit", methods=["GET", "POST"])
    def edit_invoice(invoice_id):
        invoice = get_invoice(invoice_id)
        if invoice["status"] != "draft":
            flash("An invoice can't be changed after it's sent. Void it and make a new one.", "error")
            return redirect(url_for("invoice_page", invoice_id=invoice_id))
        if request.method == "POST":
            def save():
                issued = a_date(request.form.get("issued"), "Choose the invoice date.")
                due = a_date(request.form.get("due"), "Choose the due date.")
                if due < issued:
                    raise ValueError("The due date can't be before the invoice date.")
                lines = form_lines(request.form)
                if sql("UPDATE invoice SET issued=?, due=?, note=? WHERE id=? AND status='draft'",
                       (issued, due, block(request.form.get("note")), invoice_id)).rowcount != 1:
                    raise ValueError("That invoice was just sent, so it wasn't changed.")
                save_lines(invoice_id, lines)
                audit("Invoice edited", invoice["number"])
            return mutation(save, "invoice_page", invoice_id=invoice_id)
        return page("invoice_form.html", get_row("business", invoice["business"]), invoice=invoice, clients=[],
                    lines=for_form(invoice_lines(invoice_id)), blank=1,
                    items=items(dict(id=invoice["business"])))

    @app.get("/business/invoices/<invoice_id>/pdf")
    def invoice_pdf(invoice_id):
        invoice = get_invoice(invoice_id)
        response = app.response_class(invoicing.pdf(get_row("business", invoice["business"]), invoice, invoice_lines(invoice_id),
                                                    invoice["pay_url"], get_design(invoice["business"]),
                                                    direct_ways(invoice, invoice["business"])), mimetype="application/pdf")
        name = re.sub(r"[^A-Za-z0-9._-]+", "-", invoice["number"])
        response.headers["Content-Disposition"] = f'{"attachment" if request.args.get("download") else "inline"}; filename="Invoice-{name}.pdf"'
        return response

    def settle_first(invoice, b):
        """Before changing what's owed: find out about any online payment, then turn the pay link off."""
        if sql("SELECT 1 FROM invoice_link WHERE invoice=? AND (active=1 OR state='processing')", (invoice["id"],)).fetchone():
            check_payments(g.user["username"], b["id"], invoice["id"])
            if get_row("business", b["id"])["stripe_status"]:
                raise ValueError("Couldn't check for an online payment first, so nothing was changed. Try again in a few minutes.")
            invoice = get_invoice(invoice["id"])
            if invoice["state"] in ("paid", "processing"):
                raise ValueError(f"The client already paid online, so nothing was changed ({invoice['state_name'].lower()}).")
        turn_off_links(invoice, b)
        return invoice

    @app.post("/business/invoices/<invoice_id>/<action>")
    def invoice_action(invoice_id, action):
        invoice = get_invoice(invoice_id)
        b, gone = get_row("business", invoice["business"]), []

        def save():
            nonlocal invoice
            if action in ("send", "remind"):
                to = deliver(invoice_id, "reminder" if action == "remind" and invoice["status"] == "sent" else "invoice")
                flash(f"Invoice {invoice['number']} emailed to {to}." + (" Test mode: it went to you, not the client."
                      if b["stripe_mode"] == "test" else ""), "success")
            elif action == "extras":
                if invoice["status"] != "draft":
                    raise ValueError("Extras can only be added to a draft.")
                more = extra_lines(invoice["client"]) or _fail("Nothing is waiting for that client.")
                save_lines(invoice_id, [tuple(l[k] for k in ("description", "quantity", "rate", "kind", "unit", "detail", "extra"))
                                        for l in invoice_lines(invoice_id)] + more)
                audit("Extras added to invoice", invoice["number"])
                flash(f"{len(more)} line{'s' if len(more) != 1 else ''} added.", "success")
            elif action == "pay":
                if invoice["status"] not in ("sent", "sending", "draft") or not invoice["balance"] or invoice["test"]:
                    raise ValueError("That invoice has nothing to pay.")
                amount = positive(request.form.get("amount"))
                paid_on = a_date(request.form.get("paid_on"), "Choose the date it was paid.")
                if paid_on > date.today().isoformat():
                    raise ValueError("The payment date can't be in the future.")
                method = request.form.get("method")
                if method not in ("Check", "Cash", "Bank transfer", "Zelle", "Venmo", "PayPal", "Other"):
                    raise ValueError("Choose how it was paid.")
                if amount > invoice["balance"]:
                    raise ValueError(f"That's more than the {usd(invoice['balance'])} still owed.")
                fee = cents(request.form.get("fee") or "0")
                if not 0 <= fee < amount:
                    raise ValueError("Enter the fee as an amount less than the payment, or leave it blank.")
                deposit = request.form.get("deposit") or None
                if deposit and deposit not in [d["id"] for d in likely_deposits(invoice)]:
                    raise ValueError("That deposit was already used. Nothing was changed.")
                invoice = settle_first(invoice, b)
                payment = uuid4().hex
                sql("""INSERT INTO invoice_payment (id, invoice, paid_on, amount, fee, method, reference, entry, created)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""", (payment, invoice_id, paid_on, amount, fee, method, payment, deposit, stamp()))
                if deposit:
                    # Confirmed as the client's money, so it isn't a move between their own accounts.
                    sql("UPDATE entry SET category='Income' WHERE id=? AND category IN ('Uncategorized', 'Transfer')", (deposit,))
                sql("UPDATE invoice SET status='sent', auto=0, send_error='' WHERE id=?", (invoice_id,))
                audit("Invoice payment recorded", f"{invoice['number']} · {usd(amount)} · {method}")
                match_deposits()
                flash("Payment recorded." + (" The old pay link is off; send the invoice again for one with the new balance."
                                             if b["stripe_secret"] and amount < invoice["balance"] else ""), "success")
            elif action == "fee":
                fee = cents(request.form.get("fee") or "")
                if not sql("UPDATE invoice_payment SET fee=? WHERE id=? AND invoice=? AND fee IS NULL AND amount>? AND ?>=0",
                           (fee, request.form.get("payment", ""), invoice_id, fee, fee)).rowcount:
                    raise ValueError("Enter the fee as an amount less than the payment.")
                audit("Invoice payment fee entered", f"{invoice['number']} · {usd(fee)}")
                match_deposits()
            elif action == "unpay":
                if not sql("DELETE FROM invoice_payment WHERE id=? AND invoice=? AND reference=id",
                           (request.form.get("payment", ""), invoice_id)).rowcount:
                    raise ValueError("Online payments can only be refunded where they were made.")
                audit("Invoice payment removed", invoice["number"])
            elif action == "void":
                if invoice["paid"] or invoice["status"] not in ("sent", "sending"):
                    raise ValueError("Only a sent invoice with no payments can be voided.")
                settle_first(invoice, b)
                sql("UPDATE invoice SET status='void', auto=0 WHERE id=?", (invoice_id,))
                sql("UPDATE client_extra SET invoice=NULL, line=NULL WHERE invoice=?", (invoice_id,))  # still to be billed
                audit("Invoice voided", invoice["number"])
                flash(f"Invoice {invoice['number']} is void and can't be paid any more.", "success")
            elif action == "delete":
                if invoice["status"] != "draft" and not invoice["test"]:
                    raise ValueError("Only drafts and test invoices can be deleted. Void this one instead.")
                save_lines(invoice_id, [])
                for table in ("invoice_link", "invoice_payment", "invoice_email"):
                    sql(f"DELETE FROM {table} WHERE invoice=?", (invoice_id,))
                sql("DELETE FROM invoice WHERE id=?", (invoice_id,))
                audit("Invoice deleted", invoice["number"])
                gone.append(True)
                flash(f"Invoice {invoice['number']} deleted.", "success")
            else:
                abort(404)
        response = mutation(save, "invoice_page", invoice_id=invoice_id)
        return redirect(url_for("business_invoices", b=b["id"])) if gone else response

    @app.post("/business/check")
    def business_check():
        b = get_row("business", request.form.get("business", ""))
        if request.form.get("auto"):  # sent by an open page, which reloads if anything changed
            def seen():
                return [[dict(r) for r in sql(query, (b["id"],))] for query in (
                    """SELECT invoice_link.id, invoice_link.state, invoice_link.active FROM invoice_link
                       JOIN invoice ON invoice.id=invoice_link.invoice WHERE invoice.business=? ORDER BY invoice_link.id""",
                    """SELECT invoice_payment.id, invoice_payment.amount, invoice_payment.entry FROM invoice_payment
                       JOIN invoice ON invoice.id=invoice_payment.invoice WHERE invoice.business=? ORDER BY invoice_payment.id""")]
            # Claimed first, so two open tabs don't both ask.
            if not check_due(b) or sql("UPDATE business SET stripe_checked=? WHERE id=? AND COALESCE(stripe_checked, '')=?",
                                       (stamp(), b["id"], b["stripe_checked"] or "")).rowcount != 1:
                return jsonify(changed=False)
            db().commit()
            before, paid = seen(), check_payments(g.user["username"], b["id"])
            if paid:
                flash(f"Paid: invoice {', '.join(paid)}. Nice work.", "success")
            return jsonify(changed=seen() != before)
        paid = check_payments(g.user["username"], b["id"])
        problem = get_row("business", b["id"])["stripe_status"]
        if problem:
            flash(problem, "error")
        else:
            flash(f"Paid: invoice {', '.join(paid)}. Nice work." if paid else "No new payments yet.", "success")
        if request.form.get("invoice"):
            return redirect(url_for("invoice_page", invoice_id=get_row("invoice", request.form["invoice"])["id"]))
        return redirect(url_for("business_invoices" if request.form.get("back") == "invoices" else "business_home", b=b["id"]))

    @app.post("/business/income")
    def business_income():
        b = get_row("business", request.form.get("business", ""))

        def save():
            if request.form.get("remove"):
                sql("DELETE FROM business_income WHERE entry=? AND business=?", (request.form["remove"], b["id"]))
                audit("Business income removed", b["name"])
                return
            count = 0
            for entry in request.form.getlist("entry")[:200]:
                if sql("SELECT 1 FROM entry WHERE id=? AND amount>0", (entry,)).fetchone():
                    count += sql("INSERT INTO business_income VALUES (?, ?) ON CONFLICT (entry) DO NOTHING", (entry, b["id"])).rowcount
            if not count:
                raise ValueError("Tick the deposits to count first.")
            audit("Business income counted", f"{count} deposit{'s' if count != 1 else ''} · {b['name']}")
            flash(f"{count} deposit{'s' if count != 1 else ''} counted as income for {b['name']}.", "success")
        return mutation(save, "business_home", b=b["id"], year=request.form.get("year", type=int), _anchor="income")

    @app.post("/business/costs")
    def business_costs():
        b = get_row("business", request.form.get("business", ""))

        def save():
            merchant = label(request.form.get("merchant", ""), 200)
            if request.form.get("remove"):
                sql("DELETE FROM business_merchant WHERE merchant=?", (merchant,))
            else:
                sql("INSERT INTO business_merchant VALUES (?, ?) ON CONFLICT (merchant) DO UPDATE SET business=excluded.business",
                    (merchant, b["id"]))
            audit("Business costs", f"{merchant[:60]} · {'not assigned' if request.form.get('remove') else b['name']}")
        return mutation(save, "business_home", b=b["id"], year=request.form.get("year", type=int), _anchor="costs")

    books = bizbooks.register(app, ctx, SimpleNamespace(
        get_row=get_row, page=page, stamp=stamp, url=url, current=current, clients=clients, schedules=schedules, items=items,
        cost_lines=cost_lines, positive=positive, a_date=a_date, whole=whole, fail=_fail, pick_client=pick_client, form_lines=form_lines,
        extra_lines=extra_lines, new_invoice=new_invoice))
    bizdocs.register(app, ctx, SimpleNamespace(invoice_rows=invoice_rows, get_row=get_row, page=page, stamp=stamp, current=current, clients=clients))
    return SimpleNamespace(received=received, attention=attention)
