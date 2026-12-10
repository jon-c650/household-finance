import io
import re
import sqlite3
import time
import unittest
import urllib.error
from datetime import date, timedelta
from unittest import mock

from PIL import Image
from pypdf import PdfReader

from household import invoicing, mailer, stripepay
from test_mvp import HouseholdCase

TODAY = date.today()
D = lambda days: (TODAY + timedelta(days=days)).isoformat()


class FakeStripe:
    """Stands in for Stripe's API: remembers links and answers with whatever the test says happened."""
    def __init__(self):
        self.links, self.calls, self.down = {}, [], False

    def call(self, key, method, path, params=(), idempotency=None):
        self.calls.append((method, path, dict(params), idempotency))
        if self.down:
            raise stripepay.StripeError("Couldn't reach Stripe. Try again in a few minutes.")
        params = dict(params)
        if path == "prices":
            return dict(id=f"price_{params['unit_amount']}")
        if path == "payment_links" and method == "POST":
            link = f"plink_{len(self.links) + 1}"
            self.links[link] = dict(active=True, amount=int(params["line_items[0][price]"][6:]), session=None)
            return dict(id=link, url=f"https://buy.stripe.com/{link}")
        if path.startswith("payment_links/"):
            self.links[path.split("/")[1]]["active"] = False
            return {}
        if path == "checkout/sessions" and "payment_link" in params:
            session = self.links[params["payment_link"]]["session"]
            return dict(data=[session] if session else [])
        return dict(data=[])

    def settle(self, link, status="paid", fee=500, refunded=0, disputed=False, intent="succeeded"):
        self.links[link]["session"] = dict(
            status="complete", payment_status=status, amount_total=self.links[link]["amount"], created=int(time.time()),
            payment_intent=dict(id=f"pi_{link}", status=intent, latest_charge=dict(
                created=int(time.time()), amount_refunded=refunded, disputed=disputed,
                balance_transaction=dict(fee=fee), payment_method_details=dict(type="us_bank_account"))))


class InvoiceMathTest(unittest.TestCase):
    def test_logo_travels_inside_the_email(self):
        with mock.patch("smtplib.SMTP") as smtp:
            server = smtp.return_value
            server.__enter__.return_value = server
            mailer.send(dict(host="h", port=25, security="none", username="", sender="a@example.com"), "", "b@example.com", "Hi", "text",
                        html='<img src="cid:logo">', attachments=[("a.pdf", b"%PDF-", "application/pdf")], pictures=[("logo", picture())])
        message = server.send_message.call_args.args[0]
        self.assertEqual([p.get_content_type() for p in message.walk()],
                         ["multipart/mixed", "multipart/alternative", "text/plain", "multipart/related", "text/html", "image/png",
                          "application/pdf"])
        self.assertIn("<logo>", [p["Content-ID"] for p in message.walk()])

    def test_quantities_and_periods(self):
        self.assertEqual([invoicing.quantity(q) for q in ("", "1", "2.5", "10")], [100, 100, 250, 1000])
        self.assertEqual([invoicing.quantity_text(q) for q in (100, 250, 1000, 125)], ["1", "2.5", "10", "1.25"])
        for bad in ("0", "-1", "x", "nan", "1.234"):
            with self.assertRaises(ValueError):
                invoicing.quantity(bad)
        self.assertEqual(invoicing.line_amount(150, 3333), 5000)
        self.assertEqual(invoicing.period_label(date(2026, 12, 1), "Monthly"), "December 2026")
        self.assertEqual(invoicing.period_label(date(2026, 11, 1), "Quarterly"), "Nov 2026 to Jan 2027")
        self.assertEqual(invoicing.upcoming("2026-01-31", 31, "Monthly", date(2026, 2, 5)), "2026-02-28")

    def test_stripe_keys_and_errors(self):
        self.assertEqual(stripepay.key_mode("rk_test_" + "a" * 24), "test")
        self.assertEqual(stripepay.key_mode("sk_live_" + "a" * 24), "live")
        self.assertIsNone(stripepay.key_mode("pk_live_" + "a" * 24))
        error = urllib.error.HTTPError("u", 400, "Bad", {}, io.BytesIO(b'{"error":{"message":"ACH is not enabled"}}'))
        with mock.patch("urllib.request.urlopen", side_effect=error), self.assertRaisesRegex(stripepay.StripeError, "ACH is not enabled"):
            stripepay.call("rk_test_x", "GET", "prices")


def picture(color=(200, 30, 30, 255), size=(400, 200)):
    out = io.BytesIO()
    image = Image.new("RGBA", size, (0, 0, 0, 0))
    image.paste(color, (50, 50, size[0] - 50, size[1] - 50))
    image.save(out, "PNG")
    return out.getvalue()


class BusinessTest(HouseholdCase):
    def setUp(self):
        super().setUp()
        self.enroll(self.alex, "alex")
        self.stripe = FakeStripe()
        for patch in (mock.patch.object(stripepay, "call", self.stripe.call), mock.patch.object(mailer, "send")):
            started = patch.start()
            self.addCleanup(patch.stop)
        self.mail = started
        self.write("INSERT INTO mail_settings (id, host, port, security, username, sender) VALUES (1, ?, 587, ?, ?, ?)",
                   ("smtp.example.com", "starttls", "", "home@example.com"))
        self.post(self.alex, "/business", name="Gig One", owner="1", email="me@example.com", next_number="2001", prefix="G-",
                  terms_days="15", pay_note="Checks to Gig One")
        self.biz = self.app_rows("SELECT id FROM business")[0]["id"]
        self.post(self.alex, "/business/clients", business=self.biz, name="Acme Co", contact="Pat", email="pat@client.example",
                  address="1 Main St\nTown")
        self.client_id = self.app_rows("SELECT id FROM business_client")[0]["id"]

    def write(self, query, params=()):
        if self.app.config.get("DATABASE_URL"):
            import psycopg
            with psycopg.connect(self.app.config["DATABASE_URL"]) as conn:
                conn.execute(query.replace("?", "%s"), params)
        else:
            with sqlite3.connect(self.app.config["SQLITE_PATH"]) as conn:
                conn.execute(query, params)

    def connect(self, mode="live"):
        with self.alex.session_transaction(base_url="https://localhost") as state:
            state["admin_until"] = time.time() + 600
        self.post(self.alex, "/business/payments", business=self.biz, key=f"rk_{mode}_" + "a" * 24, methods="both")

    def draft(self, amount="1000", **fields):
        response = self.post(self.alex, "/business/invoices/new", business=self.biz, client=self.client_id,
                             issued=fields.pop("issued", TODAY.isoformat()), description=["Support", ""], quantity=["1", "1"],
                             rate=[amount, ""], **fields)
        return response.location

    def retainer(self, **fields):
        self.post(self.alex, "/business/retainers", **{**dict(business=self.biz, client=self.client_id, description="Retainer",
                  rate="750", cadence="Monthly", next_date=TODAY.isoformat(), auto="1"), **fields})

    def rows(self, table):
        return self.app_rows(f"SELECT * FROM {table}")

    def run_daily(self):
        return self.runner.invoke(args=["invoices"])

    def text(self, path):
        return self.get(self.alex, path).data.decode()

    def test_send_pay_and_match_the_deposit(self):
        self.connect()
        self.assertNotIn("rk_live", str(self.rows("business")[0]["stripe_secret"]))
        page = self.draft(note="Thanks!")
        self.mail.assert_not_called()  # saving a draft sends nothing
        self.assertIn("Draft", self.text(page))
        self.post(self.alex, page + "/send")
        args, kwargs = self.mail.call_args
        self.assertEqual(args[2], "pat@client.example")
        self.assertEqual((kwargs["sender_name"], kwargs["reply_to"]), ("Gig One", "me@example.com"))
        self.assertIn("https://buy.stripe.com/plink_1", args[4])
        self.assertIn("https://buy.stripe.com/plink_1", kwargs["html"])
        self.assertNotIn("Household Finance", kwargs["html"])
        name, payload, kind = kwargs["attachments"][0]
        self.assertEqual((name, kind), ("Invoice-G-2001.pdf", "application/pdf"))
        pdf = PdfReader(io.BytesIO(payload)).pages[0].extract_text()
        for expected in ("G-2001", "Acme Co", "$1,000.00", "Support"):
            self.assertIn(expected, pdf)
        create = next(c for c in self.stripe.calls if c[:2] == ("POST", "payment_links"))
        self.assertEqual(create[2]["restrictions[completed_sessions][limit]"], 1)
        self.assertTrue(create[3])
        # A bank transfer takes days: shown as on its way, and the invoice can't be sent, voided or paid again.
        self.stripe.settle("plink_1", status="unpaid", intent="processing")
        self.post(self.alex, "/business/check", business=self.biz)
        self.assertIn("Payment on its way", self.text(page))
        self.post(self.alex, page + "/void")
        self.assertEqual(self.rows("invoice")[0]["status"], "sent")
        self.stripe.settle("plink_1")
        self.run_daily()
        self.run_daily()
        payment, = self.rows("invoice_payment")
        self.assertEqual((payment["amount"], payment["fee"], payment["entry"]), (100000, 500, None))
        # Stripe deposits the amount after its fee.
        account = self.add_account(self.alex, "Checking", "1", "Checking", "0")
        self.upload(self.alex, account + "/import", f"Date,Description,Amount,ID\n{D(0)},STRIPE TRANSFER,995.00,a\n".encode(), reference="ID")
        self.assertEqual(self.run_daily().exit_code, 0)
        self.assertTrue(self.rows("invoice_payment")[0]["entry"])
        self.assertEqual(self.rows("entry")[0]["category"], "Income")
        home = self.text("/business")
        self.assertIn("$1,000.00", home)
        self.assertIn("$995.00", home)  # left after the fee
        taxes = self.text(f"/taxes?year={TODAY.year}")
        self.assertIn("Business income", taxes)
        self.assertIn("$5.00 payment fees", taxes)
        self.assertIn("Payment processing fees", self.text(f"/taxes/{TODAY.year}/export"))
        # A bank return later takes the payment back off.
        self.stripe.settle("plink_1", disputed=True)
        self.run_daily()
        self.assertEqual(self.rows("invoice_payment"), [])
        self.assertIn("go through", self.text("/inbox"))
        self.post(self.alex, page + "/send")
        self.assertIn("plink_2", self.mail.call_args.args[4])

    def test_test_mode_never_reaches_the_client(self):
        self.connect("test")
        self.retainer()
        self.run_daily()
        self.assertEqual(self.rows("invoice"), [])  # retainers wait
        page = self.draft()
        self.post(self.alex, page + "/send")
        self.assertEqual(self.mail.call_args.args[2], "me@example.com")
        self.stripe.settle("plink_1")
        self.run_daily()
        self.assertIn("Paid", self.text(page))
        self.assertNotIn("Business income", self.text(f"/taxes?year={TODAY.year}"))
        self.connect("live")
        self.post(self.alex, page + "/delete")
        self.assertEqual((self.rows("invoice"), self.rows("invoice_payment")), ([], []))

    def test_retainer_sends_once_and_retries(self):
        self.retainer()
        self.mail.side_effect = mailer.MailError("The mail server is down.")
        self.assertEqual(self.run_daily().exit_code, 1)
        self.assertIn("mail server is down", self.text("/inbox"))
        self.mail.side_effect = None
        self.mail.reset_mock()
        self.assertEqual(self.run_daily().exit_code, 0)
        self.run_daily()
        self.assertEqual(self.mail.call_count, 1)
        invoice, = self.rows("invoice")
        self.assertEqual((invoice["number"], invoice["status"]), ("G-2001", "sent"))
        self.assertEqual(self.rows("invoice_line")[0]["description"], "Retainer")
        self.assertEqual(self.rows("invoice_line_text")[0]["detail"], TODAY.strftime("%B %Y"))
        self.assertGreater(self.rows("invoice_schedule")[0]["next_date"], TODAY.isoformat())

    def test_retainer_as_a_draft_and_after_a_pause(self):
        self.retainer(auto="")
        self.run_daily()
        self.mail.assert_not_called()
        self.assertIn("ready to check and send", self.text("/inbox"))
        schedule = self.rows("invoice_schedule")[0]["id"]
        self.post(self.alex, f"/business/retainers/{schedule}", action="active")
        self.write("UPDATE invoice_schedule SET next_date=?", (D(-100),))
        self.run_daily()
        self.assertEqual(len(self.rows("invoice")), 1)
        self.post(self.alex, f"/business/retainers/{schedule}", action="active")
        self.assertGreaterEqual(self.rows("invoice_schedule")[0]["next_date"], TODAY.isoformat())
        self.assertIn("/business/invoices/", self.post(self.alex, f"/business/retainers/{schedule}", action="now").location)

    def test_late_reminders_only_when_turned_on_and_stripe_answers(self):
        self.connect()
        page = self.draft(issued=D(-40), due=D(-20))
        self.post(self.alex, page + "/send")
        self.write("UPDATE invoice_email SET sent=?", (D(-30),))
        self.assertIn("was due", self.text("/inbox"))
        self.mail.reset_mock()
        self.run_daily()
        self.mail.assert_not_called()
        self.write("UPDATE business SET remind=1")
        self.stripe.down = True
        self.assertEqual(self.run_daily().exit_code, 1)
        self.mail.assert_not_called()  # they may have paid
        self.stripe.down = False
        self.run_daily()
        self.run_daily()
        self.assertEqual(self.mail.call_count, 1)
        self.assertIn("Reminder", self.mail.call_args.args[3])
        for _ in range(5):
            self.write("UPDATE invoice_email SET sent=?", (D(-9),))
            self.run_daily()
        self.assertEqual(self.mail.call_count, 3)

    def test_check_payment_and_void_turn_the_link_off(self):
        self.connect()
        page = self.draft()
        self.post(self.alex, page + "/send")
        self.stripe.down = True
        self.post(self.alex, page + "/void")
        self.assertEqual(self.rows("invoice")[0]["status"], "sent")  # never void while it could still be paid
        self.stripe.down = False
        self.post(self.alex, page + "/pay", amount="400", paid_on=D(0), method="Check")
        self.assertFalse(self.stripe.links["plink_1"]["active"])
        self.assertIn("Partly paid", self.text(page))
        self.post(self.alex, page + "/pay", amount="700", paid_on=D(0), method="Check")
        self.assertEqual(len(self.rows("invoice_payment")), 1)  # more than is owed
        self.post(self.alex, page + "/send")
        self.assertEqual(self.stripe.links["plink_2"]["amount"], 60000)
        payment = self.rows("invoice_payment")[0]["id"]
        self.post(self.alex, page + "/unpay", payment=payment)
        self.post(self.alex, page + "/void")
        self.assertFalse(self.stripe.links["plink_2"]["active"])
        self.assertIn("Void", self.text(page))
        self.post(self.alex, page + "/delete")
        self.assertEqual(len(self.rows("invoice")), 1)

    def test_several_businesses_costs_and_earlier_income(self):
        account = self.add_account(self.alex, "Checking", "1", "Checking", "0")
        self.upload(self.alex, account + "/import", (f"Date,Description,Amount,ID\n{D(0)},INTUIT DEPOSIT,900.00,a\n"
                                                     f"{D(0)},ADOBE INC,-50.00,b\n").encode(), reference="ID")
        entries = {r["amount"]: r["id"] for r in self.rows("entry")}
        self.assertIn("INTUIT DEPOSIT", self.text("/business?q=intuit"))
        self.post(self.alex, "/business/income", business=self.biz, entry=entries[90000], year=str(TODAY.year))
        self.post(self.alex, "/taxes/mark", entry=entries[-5000], kind="business", type="Software & subscriptions")
        self.assertIn("$850.00", self.text("/business"))
        self.post(self.alex, "/business", name="Gig Two", owner="1", email="two@example.com")
        second = self.text("/business")
        self.assertIn("Which business are these for?", second)
        merchant = re.search(r'name="merchant" value="([^"]+)"', second).group(1)
        self.post(self.alex, "/business/costs", business=self.biz, merchant=merchant)
        self.assertNotIn("Which business are these for?", self.text("/business"))
        self.assertIn("$850.00", self.text(f"/business?b={self.biz}"))
        for path in ("invoices", "clients", "settings", "invoices/new"):
            self.assertEqual(self.get(self.alex, f"/business/{path}").status_code, 200)

    def design(self, logo=None, **fields):
        data = {**dict(business=self.biz, style="band", accent="#ffee88", title="Bill", show_quantity="1", message="Cheers!",
                       footer="Net terms apply."), **fields}
        if logo:
            data["logo"] = (io.BytesIO(logo), "logo.png")
        return self.post(self.alex, "/business/design", **data)

    def test_design_changes_the_pdf_and_email(self):
        self.connect()
        page = self.draft()
        preview = self.design(action="preview", title="Proforma")
        self.assertEqual(preview.mimetype, "application/pdf")
        self.assertIn("PROFORMA", PdfReader(io.BytesIO(preview.data)).pages[0].extract_text())
        self.assertEqual(self.rows("business_design"), [])  # a preview saves nothing
        self.design(logo=picture())
        row, = self.rows("business_design")
        self.assertEqual(Image.open(io.BytesIO(bytes(row["logo"]))).size, (300, 100))  # empty edges trimmed
        self.assertEqual(self.get(self.alex, f"/business/{self.biz}/logo").mimetype, "image/png")
        reader = PdfReader(io.BytesIO(self.get(self.alex, page + "/pdf").data)).pages[0]
        text = reader.extract_text()
        self.assertIn("BILL", text)
        self.assertIn("Net terms apply.", text)
        self.assertNotIn("Gig One", text.replace("Checks to Gig One", ""))  # the logo stands in for the name
        self.assertEqual(len(reader.images), 1)
        self.post(self.alex, page + "/send")
        kwargs = self.mail.call_args.kwargs
        self.assertIn("cid:logo", kwargs["html"])
        self.assertIn("Cheers!", kwargs["html"])
        self.assertIn("background:#1c2430", kwargs["html"])  # yellow is too pale for a button
        self.assertEqual(kwargs["pictures"][0][0], "logo")
        self.design(show_quantity="")  # saving again keeps the logo
        self.assertTrue(self.rows("business_design")[0]["logo"])
        self.assertNotIn("Qty", PdfReader(io.BytesIO(self.get(self.alex, page + "/pdf").data)).pages[0].extract_text())
        self.design(remove_logo="1")
        self.assertIsNone(self.rows("business_design")[0]["logo"])
        self.assertEqual(self.get(self.alex, f"/business/{self.biz}/logo").status_code, 404)
        for bad in (dict(accent="red;x"), dict(style="other"), dict(logo=b"not a picture")):
            self.design(**bad)
        self.assertEqual(self.rows("business_design")[0]["accent"], "#ffee88")
        self.assertEqual(self.text("/business/design").count("Current logo"), 0)

    def test_services_and_products(self):
        self.post(self.alex, "/business/items", business=self.biz, name="Support", kind="service", price="90", unit="hours")
        self.post(self.alex, "/business/items", business=self.biz, name="Router", kind="product", price="150", unit="each")
        self.post(self.alex, "/business/items", business=self.biz, name="Odd", kind="gift", price="5")
        self.assertEqual(len(self.rows("business_item")), 2)
        form = self.text("/business/invoices/new")
        self.assertEqual(form.count("data-pick-item"), form.count("data-line>"))  # a menu on every row, and on added ones
        self.assertGreater(form.count("data-pick-item"), 1)
        self.assertIn('data-price="90.00"', form)
        page = self.post(self.alex, "/business/invoices/new", business=self.biz, client=self.client_id, issued=D(0),
                         description=["Router", "Support", ""], kind=["product", "service", "service"], quantity=["1", "2.5", "1"],
                         unit=["each", "hours", ""], rate=["150", "90", ""]).location
        shown = self.text(page)
        for expected in ("Services", "Products", "2.5 hours", "$225.00", "$375.00"):
            self.assertIn(expected, shown)
        pdf = PdfReader(io.BytesIO(self.get(self.alex, page + "/pdf").data)).pages[0].extract_text()
        self.assertLess(pdf.index("Services"), pdf.index("Products"))
        self.assertIn("2.5 hours", pdf)
        item = next(i for i in self.rows("business_item") if i["name"] == "Support")
        self.post(self.alex, f"/business/items/{item['id']}", name="Support", kind="service", price="120", unit="hours")
        self.assertIn("$225.00", self.text(page))  # invoices keep their price
        self.post(self.alex, f"/business/items/{item['id']}", action="active")
        self.assertNotIn('data-name="Support"', self.text("/business/invoices/new"))
        self.assertIn('value="hours"', self.text(page + "/edit"))
        self.post(self.alex, page + "/delete")
        self.assertEqual((self.rows("invoice_line"), self.rows("invoice_line_detail")), ([], []))

    def test_several_contacts_get_the_invoice(self):
        edit = dict(name="Acme Co", contact="Pat", email="pat@client.example")
        path = f"/business/clients/{self.client_id}"
        self.post(self.alex, path, **edit, contact_name=["Sam", "", ""], contact_email=["sam@client.example", "PAT@client.example", ""])
        self.assertEqual(len(self.rows("business_contact")), 2)
        self.post(self.alex, path, **edit, contact_name=["Sam"], contact_email=["nope"])
        self.assertEqual(len(self.rows("business_contact")), 2)  # a bad address changes nothing
        page = self.draft()
        self.assertIn("pat@client.example, sam@client.example", self.text(page))
        self.mail.return_value = ["sam@client.example"]
        self.post(self.alex, page + "/send")
        self.assertEqual(self.mail.call_args.args[2], "pat@client.example, sam@client.example")  # each once
        self.assertEqual(self.rows("invoice_email")[0]["sent_to"], "pat@client.example")
        self.assertIn("refused sam@client.example", self.text("/inbox"))
        self.mail.return_value = []
        self.post(self.alex, page + "/send")
        self.assertNotIn("refused", self.text(page))
        self.connect("test")
        self.post(self.alex, self.draft() + "/send")
        self.assertEqual(self.mail.call_args.args[2], "me@example.com")  # still only you in test mode
        self.post(self.alex, path, **edit)
        self.assertEqual(self.rows("business_contact"), [])

    def test_delete_a_recurring_invoice(self):
        self.retainer(auto="")
        self.run_daily()
        schedule, page = self.rows("invoice_schedule")[0]["id"], "/business/invoices/" + self.rows("invoice")[0]["id"]
        self.assertNotIn("etainer<", self.text("/business/clients").replace(">Retainer<", ""))
        self.post(self.alex, f"/business/retainers/{schedule}", action="delete")
        self.assertEqual((self.rows("invoice_schedule"), self.rows("invoice_schedule_line")), ([], []))
        self.assertIn("$750.00", self.text(page))  # what it already made stays
        self.run_daily()
        self.assertEqual(len(self.rows("invoice")), 1)

    def test_retainer_with_several_lines(self):
        self.write("UPDATE business SET terms_days=0")
        self.retainer(description=["Monitoring", "Hosting"], detail=["", "Virtual servers"], quantity=["1", "2"], rate=["100", "100"])
        schedule, = self.rows("invoice_schedule")
        self.assertEqual((schedule["amount"], schedule["description"]), (30000, "Monitoring + Hosting"))
        self.assertIn('value="Virtual servers"', self.text("/business/clients"))
        self.run_daily()
        month = TODAY.strftime("%B %Y")
        self.assertIn("due on receipt", self.mail.call_args.args[4])
        self.assertIn(f"Hosting - Virtual servers ({month}): $200.00", self.mail.call_args.args[4])
        self.assertEqual(len(self.rows("invoice_line")), 2)
        self.post(self.alex, f"/business/retainers/{schedule['id']}", description="Monitoring", rate="120", cadence="Monthly",
                  next_date=schedule["next_date"] if schedule["next_date"] > D(0) else D(3), auto="1")
        self.assertEqual([r["rate"] for r in self.rows("invoice_schedule_line")], [12000])
        self.assertEqual(len(self.rows("invoice_line")), 2)  # the one already sent stays as it was

    def test_many_lines(self):
        servers = [f"Server {n}" for n in range(1, 151)]
        page = self.post(self.alex, "/business/invoices/new", business=self.biz, client=self.client_id, issued=D(0), description=servers,
                         detail=["Hosting"] * 150, quantity=["1"] * 150, rate=["200"] * 150).location
        self.assertIn("$30,000.00", self.text(page))
        pages = PdfReader(io.BytesIO(self.get(self.alex, page + "/pdf").data)).pages
        self.assertGreater(len(pages), 3)
        self.assertIn("Service or product", pages[1].extract_text())  # headings repeat on each page
        self.assertIn("Server 150", "".join(p.extract_text() for p in pages))
        self.post(self.alex, page + "/edit", issued=D(0), due=D(5), description=servers + ["Extra server"], rate=["200"] * 151)
        self.assertIn("$30,200.00", self.text(page))

    def test_panel_layout_and_paid_in_full(self):
        self.design(style="panel", logo=picture())
        self.assertIn('value="panel" selected', self.text("/business/design"))
        page = self.draft(detail=["Remote help", ""])
        self.post(self.alex, page + "/pay", amount="1000", paid_on=D(0), method="Check")
        text = PdfReader(io.BytesIO(self.get(self.alex, page + "/pdf").data)).pages[0].extract_text()
        for expected in ("Invoice details", "Terms: Net 15 days", "Remote help", "Paid in full"):
            self.assertIn(expected, text)
        self.assertEqual(text.count("Invoice details"), 1)

    def test_rules(self):
        self.assertEqual(self.get(self.alex, "/business/payments").location, "/admin/verify")
        self.connect("live")
        self.assertIn("Connected", self.text("/business/payments"))
        self.assertNotIn("rk_live_a", self.text("/business/payments"))
        self.post(self.alex, "/business/payments", business=self.biz, key="pk_live_" + "a" * 24, methods="both")
        self.assertIn("starts with rk_", self.text("/business/payments"))
        page = self.draft()
        self.post(self.alex, page + "/edit", issued=D(0), due=D(5), description="Changed — now", quantity="2.5", rate="100")
        self.assertIn("$250.00", self.text(page))
        self.assertEqual(self.get(self.alex, page + "/pdf").mimetype, "application/pdf")
        self.post(self.alex, page + "/send")
        self.post(self.alex, page + "/edit", issued=D(0), due=D(5), description="Sneaky", quantity="1", rate="1")
        self.assertNotIn("Sneaky", self.text(page))
        self.retainer(next_date=D(-1))
        self.assertEqual(self.rows("invoice_schedule"), [])
        self.write("UPDATE app_user SET role='viewer' WHERE username='alex'")
        self.assertEqual(self.post(self.alex, page + "/void").status_code, 403)


if __name__ == "__main__":
    unittest.main()
