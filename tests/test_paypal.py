import json
import unittest
import urllib.error
from io import BytesIO
from unittest import mock

from pypdf import PdfReader

from household import invoicing, paypalpay
from test_business import D, TODAY, BusinessTest as Base

CLIENT, SECRET = "A" * 40, "E" * 40


class FakePayPal:
    """Stands in for PayPal's servers: keeps invoices and answers the way its published specification says."""
    def __init__(self):
        self.pages, self.calls, self.down, self.fee, self.extra = {}, [], False, "10.96", 0
        self.reject, self.host, self.refuse, self.scope = False, "www.paypal.com", False, ""

    def send(self, url, method, headers, data=None):
        host, path = url.split("/", 3)[2:]
        self.calls.append((host, method, path, data))
        if self.down:
            raise paypalpay.PayPalError("Couldn't reach PayPal. Try again in a few minutes.")
        if path == "v1/oauth2/token":
            if self.reject:
                raise paypalpay.PayPalError("PayPal said: rejected", 401)
            return dict(access_token="token", expires_in=3000, scope=self.scope)
        assert headers["Authorization"] == "Bearer token"
        if path.startswith("v2/payments/captures/"):
            if self.fee is None:
                raise paypalpay.PayPalError("PayPal said: not found", 404)
            return dict(status="COMPLETED", seller_receivable_breakdown=dict(paypal_fee=usd(self.fee)))
        if path.startswith("v1/reporting/"):
            raise paypalpay.PayPalError("PayPal said: not allowed", 403)
        parts = path.split("?")[0].split("/")[3:]
        if not parts:
            if self.refuse:
                raise paypalpay.PayPalError("PayPal said: that isn't allowed (NOT_AUTHORIZED)", 403)
            return dict(items=[])
        page = self.pages[parts[0]]
        if parts[1:] == ["send"]:
            page["status"] = "SENT"
        elif parts[1:] == ["cancel"]:
            if page["status"] != "SENT":
                raise paypalpay.PayPalError("PayPal said: Cannot cancel.", 422)
            page["status"] = "CANCELLED"
        return page

    def __call__(self, url, method, headers, data=None):
        if method == "POST" and url.endswith("/v2/invoicing/invoices") and not self.down:
            body, link = json.loads(data), f"INV2-{len(self.pages) + 1:04d}"
            self.calls.append((url.split("/")[2], method, "create", data))
            cents = round(float(body["items"][0]["unit_amount"]["value"]) * 100) + self.extra
            self.pages[link] = dict(id=link, status="DRAFT", due_amount=usd(f"{cents / 100:.2f}"), amount=usd(f"{cents / 100:.2f}"),
                                    detail=dict(body["detail"], metadata=dict(recipient_view_url=f"https://{self.host}/invoice/p/#{link}")))
            return dict(id=link)
        return self.send(url, method, headers, data)

    def settle(self, link, status="PAID", refunded=None, method="PAYPAL"):
        page = self.pages[link]
        page.update(status=status, payments=dict(paid_amount=page["amount"], transactions=[
            dict(type="PAYPAL", payment_id="TX" + link[-4:], payment_date=TODAY.isoformat(), method=method, amount=page["amount"])]))
        if refunded:
            page["refunds"] = dict(refund_amount=usd(refunded))


def usd(value):
    return dict(currency_code="USD", value=value)


class PayPalErrorTest(unittest.TestCase):
    def test_errors_never_show_the_secret(self):
        key = paypalpay.pack("test", CLIENT, SECRET)
        paypalpay._tokens.clear()
        for code, body, expected in ((401, b"{}", "rejected"), (422, b'{"details":[{"issue":"X","description":"Too long"}]}', "Too long"),
                                     (500, b"<html>", "HTTP 500"), (403, b'{"name":"NOT_AUTHORIZED","message":"No."}', r"^PayPal said: that isn't allowed \(NOT_AUTHORIZED: No\.\)"),
                                     (403, b"", "no reason given")):
            error = urllib.error.HTTPError("u", code, "Bad", {}, BytesIO(body))
            with mock.patch("urllib.request.urlopen", side_effect=error), self.assertRaisesRegex(paypalpay.PayPalError, expected) as caught:
                paypalpay.check(key)
            self.assertNotIn(SECRET, str(caught.exception))
        with mock.patch("urllib.request.urlopen", side_effect=OSError), self.assertRaisesRegex(paypalpay.PayPalError, "reach PayPal"):
            paypalpay.check(key)


class PayPalTest(Base):
    def setUp(self):
        super().setUp()
        self.paypal = FakePayPal()
        paypalpay._tokens.clear()
        patch = mock.patch.object(paypalpay, "_send", self.paypal)
        patch.start()
        self.addCleanup(patch.stop)

    def join(self, mode="live", **fields):
        super().connect()  # opens the admin area, with Stripe connected first
        return self.post(self.alex, "/business/payments", **{**dict(business=self.biz, action="paypal", mode=mode, client_id=CLIENT,
                                                                    secret=SECRET), **fields})

    def direct(self, **fields):
        super().connect()
        self.post(self.alex, "/business/payments", business=self.biz, action="remove")
        self.post(self.alex, "/business/payments", business=self.biz, action="direct", **fields)

    def deposit(self, memo, amount, kind="Checking", day=0):
        account = self.add_account(self.alex, f"{kind} {memo[:8].strip()}", "1", kind, "0")
        self.upload(self.alex, account + "/import", f"Date,Description,Amount,ID\n{D(day)},{memo},{amount},a\n".encode(), reference="ID")

    def sent(self, amount="300", **fields):
        page = self.draft(amount, **fields)
        self.post(self.alex, page + "/send")
        return page

    def test_send_pay_and_match(self):
        self.join()
        stored = self.rows("business")[0]
        self.assertNotIn(SECRET, stored["stripe_secret"])
        self.assertNotIn(SECRET, self.text("/business/payments"))
        page = self.sent()
        args, kwargs = self.mail.call_args
        self.assertEqual(args[2], "pat@client.example")
        self.assertIn("https://www.paypal.com/invoice/p/#INV2-0001", args[4])
        self.assertIn("secure page by PayPal", kwargs["html"])
        self.assertNotIn("Stripe", kwargs["html"])
        create = json.loads(next(c[3] for c in self.paypal.calls if c[2] == "create"))
        self.assertEqual(create["items"][0]["unit_amount"], usd("300.00"))
        self.assertLessEqual(len(create["detail"]["invoice_number"]), 24)
        self.assertNotIn("primary_recipients", create)  # the client's details stay here
        quiet = json.loads(next(c[3] for c in self.paypal.calls if c[2].endswith("/send")))
        self.assertEqual(quiet, dict(send_to_recipient=False, send_to_invoicer=False))
        self.assertEqual({c[0] for c in self.paypal.calls}, {"api-m.paypal.com"})
        self.run_daily()
        self.assertEqual(self.rows("invoice_payment"), [])
        self.paypal.settle("INV2-0001", "PAYMENT_PENDING")
        self.run_daily()
        self.assertIn("Payment on its way", self.text(page))
        self.paypal.settle("INV2-0001")
        self.run_daily()
        self.run_daily()
        payment, = self.rows("invoice_payment")
        self.assertEqual((payment["amount"], payment["fee"], payment["method"]), (30000, 1096, "PayPal online"))
        self.deposit("SOMETHING ELSE", "289.04")
        self.run_daily()
        self.assertIsNone(self.rows("invoice_payment")[0]["entry"])
        self.deposit("PAYPAL TRANSFER", "289.04")
        self.run_daily()
        matched = self.rows("invoice_payment")[0]["entry"]
        self.assertIn("PAYPAL", next(e["memo"] for e in self.rows("entry") if e["id"] == matched))
        self.paypal.settle("INV2-0001", "PARTIALLY_REFUNDED", refunded="100.00")
        self.run_daily()
        self.assertEqual(self.rows("invoice_payment")[0]["amount"], 20000)
        self.paypal.settle("INV2-0001", "REFUNDED")
        self.run_daily()
        self.assertEqual(self.rows("invoice_payment"), [])

    def test_open_pages_check_for_payments(self):
        self.join()
        page, auto = self.sent(), dict(business=self.biz, auto="1")
        self.write("UPDATE business SET stripe_checked=NULL")
        for path in ("/business", "/business/invoices", page):
            text = self.text(path)
            self.assertIn("Check for payments", text)
            self.assertIn("data-auto-check", text)
        self.assertEqual(self.post(self.alex, "/business/check", **auto).json, dict(changed=False))
        self.assertNotIn("data-auto-check", self.text(page))  # asked just now
        self.paypal.settle("INV2-0001")
        asked = len(self.paypal.calls)
        self.assertEqual(self.post(self.alex, "/business/check", **auto).json, dict(changed=False))
        self.assertEqual(len(self.paypal.calls), asked)
        self.write("UPDATE business SET stripe_checked='2020-01-01T00:00:00+00:00'")
        self.assertEqual(self.post(self.alex, "/business/check", **auto).json, dict(changed=True))
        self.assertEqual(len(self.rows("invoice_payment")), 1)
        text = self.text(page)
        self.assertIn("Paid: invoice G-2001", text)
        self.assertNotIn("Check for payments", text)
        self.write("UPDATE business SET stripe_checked=NULL")
        self.assertNotIn("data-auto-check", self.text("/business/invoices"))  # nothing is unpaid
        # The button goes back to the page it was pressed on.
        for fields, place in ((dict(back="invoices"), "/business/invoices?"), (dict(invoice=page.rsplit("/", 1)[-1]), page), ({}, "/business?")):
            self.assertIn(place, self.post(self.alex, "/business/check", business=self.biz, **fields).location)

    def test_fee_entered_by_hand_when_paypal_wont_say(self):
        self.join()
        page = self.sent()
        self.paypal.fee = None
        self.paypal.settle("INV2-0001", method="BANK_TRANSFER")
        self.deposit("Payment from Acme", "297.00", kind="PayPal")
        self.deposit("PAYPAL TRANSFER", "297.00")
        self.assertEqual(self.run_daily().exit_code, 0)
        payment, = self.rows("invoice_payment")
        self.assertEqual((payment["fee"], payment["entry"], payment["method"]), (None, None, "Bank transfer (PayPal)"))
        self.assertIn("Save fee", self.text(page))
        for bad in ("-1", "300", "x"):
            self.post(self.alex, page + "/fee", payment=payment["id"], fee=bad)
        self.assertIsNone(self.rows("invoice_payment")[0]["fee"])
        self.post(self.alex, page + "/fee", payment=payment["id"], fee="3.00")
        self.run_daily()
        payment, = self.rows("invoice_payment")
        self.assertEqual(payment["fee"], 300)  # the daily check keeps it
        entry = next(e for e in self.rows("entry") if e["id"] == payment["entry"])
        self.assertEqual(entry["memo"], "Payment from Acme")  # where the money landed, not its later move to the bank

    def test_void_cancel_and_changed_balance(self):
        self.join()
        page = self.sent()
        self.paypal.down = True
        self.post(self.alex, page + "/void")
        self.assertEqual(self.rows("invoice")[0]["status"], "sent")
        self.paypal.down = False
        self.post(self.alex, page + "/pay", amount="100", paid_on=D(0), method="Zelle")
        self.assertEqual(self.paypal.pages["INV2-0001"]["status"], "CANCELLED")
        self.post(self.alex, page + "/send")
        self.assertEqual(self.paypal.pages["INV2-0002"]["amount"], usd("200.00"))
        self.paypal.pages["INV2-0002"]["status"] = "CANCELLED"  # by hand, at PayPal
        self.assertEqual(self.run_daily().exit_code, 0)
        self.post(self.alex, page + "/send")
        self.assertIn("INV2-0003", self.mail.call_args.args[4])
        self.paypal.settle("INV2-0003")
        self.post(self.alex, page + "/pay", amount="200", paid_on=D(0), method="Check")
        self.run_daily()
        # Paid online meanwhile: that is found first, and the check isn't recorded on top of it.
        self.assertEqual(sorted((p["amount"], p["method"]) for p in self.rows("invoice_payment")),
                         [(10000, "Zelle"), (20000, "PayPal online")])

    def test_a_page_that_does_not_match_is_never_sent(self):
        self.join()
        self.mail.reset_mock()
        self.paypal.extra = 2400  # tax added by the account's settings
        self.sent()
        self.paypal.extra, self.paypal.host = 0, "paypal.com.example"
        self.sent()
        self.mail.assert_not_called()
        self.assertEqual([i["status"] for i in self.rows("invoice")], ["draft", "draft"])
        self.assertEqual({p["status"] for p in self.paypal.pages.values()}, {"CANCELLED"})

    def test_connecting_and_changing_service(self):
        self.join(client_id="short")
        self.join(mode="other")
        self.paypal.reject = True
        self.join()
        self.assertIn("rejected", self.text("/business/payments"))
        self.paypal.reject = False
        audit = [a["action"] for a in self.rows("audit")]
        self.assertNotIn("PayPal connected", audit)
        page = self.sent()  # still Stripe
        self.assertIn("buy.stripe.com", self.mail.call_args.args[4])
        self.join()
        self.assertIn("has to wait", self.text("/business/payments"))
        self.post(self.alex, page + "/void")
        self.join()
        self.assertIn("PayPal connected", [a["action"] for a in self.rows("audit")])
        self.assertEqual(self.run_daily().exit_code, 0)  # PayPal is never asked about Stripe's old link
        self.sent()
        self.assertIn("paypal.com", self.mail.call_args.args[4])
        self.post(self.alex, "/business/payments", business=self.biz, action="remove")
        self.assertTrue(self.rows("business")[0]["stripe_secret"])  # an open page blocks it

    def test_why_paypal_refuses_is_explained(self):
        self.paypal.refuse = True
        for scope, expected in (("openid https://uri.paypal.com/services/payments/refund", "given this app Invoicing yet"),
                                (f"openid {paypalpay.INVOICING}", "the app has Invoicing, but"), ("", "(NOT_AUTHORIZED)")):
            self.paypal.scope = scope
            with self.assertRaises(paypalpay.PayPalError) as caught:
                paypalpay.check(f"paypal:live:{CLIENT}:{SECRET}")
            self.assertIn(expected, str(caught.exception))
            self.assertNotIn(SECRET, str(caught.exception))
        self.paypal.scope = "openid"
        self.join()
        self.assertIn("about 1 hour, or create a new Live app", self.text("/business/payments"))
        self.assertNotIn("PayPal connected", [a["action"] for a in self.rows("audit")])

    def test_practice_mode(self):
        self.join("test")
        self.retainer()
        self.run_daily()
        self.assertEqual(self.rows("invoice"), [])
        self.assertIn("PayPal test mode", self.text("/business"))
        page = self.sent()
        self.assertEqual(self.mail.call_args.args[2], "me@example.com")
        self.assertEqual({c[0] for c in self.paypal.calls}, {"api-m.sandbox.paypal.com"})
        self.paypal.settle("INV2-0001")
        self.run_daily()
        self.assertIn("Paid", self.text(page))
        self.assertNotIn("Business income", self.text(f"/taxes?year={TODAY.year}"))

    def test_zelle_and_venmo_on_invoices(self):
        self.direct(zelle="+1 555.010.0199", zelle_name="Gig One LLC", venmo="@gig-one")
        self.post(self.alex, "/business/payments", business=self.biz, action="direct", zelle="call me", venmo="x")
        row, = self.rows("business_pay_to")
        self.assertEqual((row["zelle"], row["venmo"]), ("(555) 010-0199", "gig-one"))
        page = self.sent()
        args, kwargs = self.mail.call_args
        for body in (args[4], kwargs["html"]):
            self.assertIn("(555) 010-0199 (Gig One LLC)", body.replace("&#39;", "'"))
            self.assertIn("https://venmo.com/gig-one?txn=pay", body)
        self.assertIn("amount=300.00&note=Invoice+G-2001", args[4])
        self.assertIn("Dear Pat,", kwargs["html"])
        self.assertIn(">Pay with Venmo</a>", kwargs["html"])
        self.assertIn("Zelle to (555) 010-0199", kwargs["html"])
        self.assertIn("$300.00", kwargs["html"])
        self.assertEqual([a[0] for a in kwargs["attachments"]], ["Invoice-G-2001.pdf"])
        pdf = self.get(self.alex, page + "/pdf").data
        sheet = PdfReader(BytesIO(pdf)).pages[0]
        for expected in ("Pay with Venmo", "Zelle to (555) 010-0199", "Venmo: @gig-one"):
            self.assertIn(expected, sheet.extract_text())
        links = [a.get_object()["/A"]["/URI"] for a in sheet["/Annots"]]
        self.assertEqual(len(links), 1)
        self.assertTrue(links[0].startswith("https://venmo.com/gig-one?"))
        self.post(self.alex, page + "/pay", amount="300", paid_on=D(0), method="Venmo", fee="5.80")
        self.assertEqual(self.rows("invoice_payment")[0]["fee"], 580)
        pdf = self.get(self.alex, page + "/pdf").data
        self.assertNotIn("Pay with", PdfReader(BytesIO(pdf)).pages[0].extract_text())  # nothing left to pay

    def test_test_invoices_have_no_working_venmo_link(self):
        self.direct(venmo="gig-one")
        self.join("test")
        self.sent()
        self.assertIn("@gig-one", self.mail.call_args.args[4])
        self.assertNotIn("venmo.com", self.mail.call_args.args[4] + self.mail.call_args.kwargs["html"])

    def test_check_deposit_is_offered(self):
        for memo, method in (("MOBILE DEPOSIT : REF NUMBER :123", "Check"), ("eDeposit in Branch 01/02/26", "Check"), ("ATM CHECK DEPOSIT", "Check"),
                             ("DEPOSIT", "Check"), ("Zelle mobile deposit", "Zelle"), ("INTUIT 123 DEPOSIT", None), ("ACME DIRECT DEPOSIT", None),
                             ("ONLINE TRANSFER FROM SAVINGS", None), ("Deposit interest", None), ("SAFEWAY", None)):
            self.assertEqual(invoicing.deposit_method(memo), method, memo)
        self.write("UPDATE business SET remind=1")
        page = self.sent(issued=D(-40), due=D(-20))
        self.write("UPDATE invoice_email SET sent=?", (D(-30),))
        self.deposit("MOBILE DEPOSIT : REF NUMBER :1", "300.00")
        self.write("UPDATE entry SET category='Transfer'")
        self.mail.reset_mock()
        self.run_daily()
        self.mail.assert_not_called()  # no reminder while a check may have paid it
        self.assertIn("A check deposit of $300.00", self.text("/inbox"))
        self.assertIn('name="method" value="Check"', self.text(page))
        self.post(self.alex, page + "/pay", deposit=self.rows("entry")[0]["id"], amount="300", paid_on=D(0), method="Check")
        self.assertEqual(self.rows("invoice_payment")[0]["entry"], self.rows("entry")[0]["id"])
        self.assertEqual(self.rows("entry")[0]["category"], "Income")

    def test_check_recorded_by_hand_finds_its_deposit(self):
        page = self.sent()
        self.post(self.alex, page + "/pay", amount="300", paid_on=D(0), method="Check")
        self.deposit("MOBILE DEPOSIT : REF NUMBER :1", "300.00")
        self.write("UPDATE entry SET category='Transfer'")
        self.run_daily()
        self.assertEqual(self.rows("invoice_payment")[0]["entry"], self.rows("entry")[0]["id"])
        self.assertEqual(self.rows("entry")[0]["category"], "Income")

    def test_zelle_deposit_is_offered_and_holds_reminders(self):
        self.direct(zelle="me@example.com")
        self.write("UPDATE business SET remind=1")
        page = self.sent(issued=D(-40), due=D(-20))
        self.write("UPDATE invoice_email SET sent=?", (D(-30),))
        self.deposit("ZELLE FROM ACME", "300.00")
        self.mail.reset_mock()
        self.run_daily()
        self.mail.assert_not_called()
        self.assertEqual(self.rows("invoice_payment"), [])  # never recorded without asking
        self.assertIn("may have paid this", self.text("/inbox"))
        self.assertIn("Yes, record it", self.text(page))
        entry = self.rows("entry")[0]["id"]
        pay = dict(amount="300", paid_on=D(0), method="Zelle")
        self.post(self.alex, page + "/pay", deposit="nope", **pay)
        self.assertEqual(self.rows("invoice_payment"), [])
        self.post(self.alex, page + "/pay", deposit=entry, **pay)
        self.assertEqual(self.rows("invoice_payment")[0]["entry"], entry)
        self.assertEqual(self.rows("entry")[0]["category"], "Income")
        other = self.sent()
        self.assertNotIn("Yes, record it", self.text(other))  # one deposit pays one invoice


# The shared setup comes from test_business; its own tests run there.
for name in [n for n in dir(Base) if n.startswith("test_")]:
    if name not in PayPalTest.__dict__:
        setattr(PayPalTest, name, None)
del Base
