import io
import re
import unittest
from datetime import date, timedelta
from unittest import mock

from pypdf import PdfReader

from household import bizbooks
import test_business
from test_business import D, TODAY

YEAR = str(TODAY.year)


class BooksMathTest(unittest.TestCase):
    def test_estimated_tax_dates(self):
        due = lambda year: [q["due"] for q in bizbooks.quarters(year)]
        self.assertEqual(due(2026), ["2026-04-15", "2026-06-15", "2026-09-15", "2027-01-15"])
        self.assertEqual(due(2022), ["2022-04-18", "2022-06-15", "2022-09-15", "2023-01-17"])  # both moved by holidays
        self.assertEqual(due(2023)[0], "2023-04-18")
        self.assertEqual(due(2024)[1:3], ["2024-06-17", "2024-09-16"])  # weekends
        self.assertEqual(due(2027)[3], "2028-01-18")  # a Saturday, then the holiday
        periods = bizbooks.quarters(2028)
        self.assertEqual((periods[0]["start"], periods[3]["end"]), ("2028-01-01", "2028-12-31"))
        for a, b in zip(periods, periods[1:]):
            self.assertEqual(date.fromisoformat(a["end"]) + timedelta(days=1), date.fromisoformat(b["start"]))

    def test_shares_and_splits_add_up(self):
        self.assertEqual(bizbooks.share(30000, 2550), 7650)
        self.assertEqual(bizbooks.split(1000, ["b", "a", "c"]), dict(a=334, b=333, c=333))
        self.assertEqual(sum(bizbooks.split(-1001, ["a", "b"]).values()), -1001)
        self.assertEqual(bizbooks.add_months("2028-01-31", 1), "2028-02-29")
        self.assertEqual(bizbooks.add_months("2026-12-15", 12), "2027-12-15")


class BooksTest(test_business.BusinessTest):
    def add_client(self, name):
        self.post(self.alex, "/business/clients", business=self.biz, name=name, email="x@client.example")
        return next(c["id"] for c in self.rows("business_client") if c["name"] == name)

    def bank(self, *rows):
        account = self.add_account(self.alex, "Checking", "1", "Checking", "0")
        body = "Date,Description,Amount,ID\n" + "".join(f"{D(0)},{memo},{amount},{n}\n" for n, (memo, amount) in enumerate(rows))
        self.upload(self.alex, account + "/import", body.encode(), reference="ID")
        return {r["amount"]: r["id"] for r in self.rows("entry")}

    def mark(self, entry, type_="Software & subscriptions"):
        self.post(self.alex, "/taxes/mark", entry=entry, kind="business", type=type_)

    def extra(self, **fields):
        return self.post(self.alex, "/business/extras", **{**dict(business=self.biz, client=self.client_id, done_on=D(0),
                         description="Extra server", rate="50", quantity="2"), **fields})

    def tax(self, action, **fields):
        self.post(self.alex, "/business/tax", business=self.biz, year=YEAR, action=action, **fields)

    def test_tax_set_aside(self):
        self.assertIn("How much to put aside", self.text("/business/tax"))
        self.post(self.alex, self.draft() + "/pay", amount="1000", paid_on=D(0), method="Check")
        for bad in ("61", "x", "-1"):
            self.tax("rate", rate=bad)
        self.assertEqual(self.rows("business_tax_rate"), [])
        self.tax("rate", rate="25.5%")
        self.assertIn("$255.00", self.text("/business/tax"))
        self.assertIn("$255.00 more to put aside", self.text("/business"))
        self.tax("saved", amount="200", moved_on=D(0))
        self.assertIn("$55.00 more to put aside", self.text("/business"))
        quarter = next(q for q in bizbooks.quarters(TODAY.year) if q["start"] <= D(0) <= q["end"])
        self.tax("paid", amount="255", moved_on=D(0), quarter=str(quarter["number"]), payee="Federal")
        self.assertIn("All caught up", self.text("/business"))
        self.assertIn("Federal payment", self.text("/business/tax"))
        move = next(m for m in self.rows("business_tax_move") if m["kind"] == "paid")
        self.tax("remove", move=move["id"])
        self.assertEqual(len(self.rows("business_tax_move")), 1)
        # The Inbox mentions it near the due date, until it's recorded.
        real = date
        class Near(date):
            @classmethod
            def today(cls):
                return real.fromisoformat(quarter["due"]) - timedelta(days=5)
        with mock.patch("household.business.date", Near), mock.patch("household.bizbooks.date", Near), mock.patch("household.date", Near):
            self.assertIn("estimated tax", self.text("/inbox"))
            self.tax("none", quarter=str(quarter["number"]))
            self.assertNotIn("estimated tax", self.text("/inbox"))

    def test_profit_by_client_type_and_month(self):
        other = self.add_client("Beta LLC")
        entries = self.bank(("HOSTCO", "-30.01"), ("LICENSEHUB", "-100.00"), ("INTUIT DEPOSIT", "300.00"))
        self.mark(entries[-3001])
        self.mark(entries[-10000], "Supplies")
        self.post(self.alex, "/business/income", business=self.biz, entry=entries[30000], year=YEAR)
        self.post(self.alex, self.draft() + "/pay", amount="1000", paid_on=D(0), method="Check")
        page = self.text("/business/profit")
        for expected in ("$1,300.00", "$130.01", "$1,169.99", "Not tied to a client", "Supplies"):
            self.assertIn(expected, page)
        assign = lambda **f: self.post(self.alex, "/business/profit/assign", business=self.biz, year=YEAR, **f)
        assign(what="income", entry=entries[30000], client=other)
        assign(what="costs", entry=entries[-3001], client=[self.client_id, other], every="1")
        assign(what="costs", entry=entries[-10000], client=self.client_id)
        self.assertEqual((len(self.rows("client_cost_merchant")), len(self.rows("client_cost"))), (2, 1))
        page = self.text("/business/profit")
        self.assertNotIn("Not tied to a client", page)
        costs = re.findall(r"<tr><td>(?:Acme Co|Beta LLC)</td>.*?</tr>", page)
        self.assertEqual(len(costs), 2)
        shown = "".join(costs)
        self.assertTrue(("$115.01" in shown and "$15.00" in shown) or ("$115.00" in shown and "$15.01" in shown))
        assign(what="costs", entry=entries[-3001])  # clearing it also ends the rule
        self.assertEqual(self.rows("client_cost_merchant"), [])
        self.assertEqual(assign(what="costs", entry=entries[-3001], client="nope").status_code, 404)
        pdf = self.get(self.alex, f"/business/profit/pdf?year={YEAR}")
        text = "".join(p.extract_text() for p in PdfReader(io.BytesIO(pdf.data)).pages)
        for expected in ("Gig One", "$1,169.99", TODAY.strftime("%B"), "cash basis"):
            self.assertIn(expected, text)

    def test_extras_go_on_the_next_invoice_once(self):
        self.extra()
        self.extra(description="Late night", rate="90", quantity="1.5", unit="hours", detail="Outage", done_on=D(1))  # future: refused
        self.assertEqual(len(self.rows("client_extra")), 1)
        self.assertIn("$100.00", self.text("/business/extras"))
        self.retainer()
        self.run_daily()
        self.assertIn("Extra server", self.mail.call_args.args[4])
        self.assertIn("$850.00", self.mail.call_args.args[4])
        invoice, = self.rows("invoice")
        self.assertEqual(self.rows("client_extra")[0]["invoice"], invoice["id"])
        self.post(self.alex, f"/business/extras/{self.rows('client_extra')[0]['id']}/delete")
        self.assertEqual(len(self.rows("client_extra")), 1)  # it's on an invoice
        # Voiding the invoice puts it back to be billed again.
        self.post(self.alex, f"/business/invoices/{invoice['id']}/void")
        self.assertIsNone(self.rows("client_extra")[0]["invoice"])

    def test_extras_on_a_draft(self):
        page = self.draft()
        self.extra()
        self.assertIn("waiting to be billed", self.text(page))
        self.post(self.alex, page + "/extras")
        self.post(self.alex, page + "/extras")  # nothing more to add
        self.assertEqual(len(self.rows("invoice_line")), 2)
        extra = self.rows("client_extra")[0]["id"]
        form = self.text(page + "/edit")
        self.assertIn(f'name="extra" value="{extra}"', form)
        # Kept while editing, and released when its line is taken off.
        self.post(self.alex, page + "/edit", issued=D(0), due=D(5), description=["Support", "Extra server"], rate=["10", "60"], extra=["", extra])
        self.assertTrue(self.rows("client_extra")[0]["invoice"])
        second = self.post(self.alex, "/business/invoices/new", business=self.biz, client=self.client_id, issued=D(0), description="Sneaky",
                           rate="5", extra=extra).location
        self.assertIn("/business/invoices/new", second)  # can't be on two invoices
        self.assertEqual(len(self.rows("invoice")), 1)
        self.post(self.alex, page + "/edit", issued=D(0), due=D(5), description="Support", rate="10")
        self.assertIsNone(self.rows("client_extra")[0]["invoice"])
        only = self.post(self.alex, f"/business/extras/invoice/{self.client_id}").location
        self.assertIn("$100.00", self.text(only))
        self.post(self.alex, only + "/delete")
        self.assertIsNone(self.rows("client_extra")[0]["invoice"])
        self.write("UPDATE client_extra SET done_on=?", (D(-40),))
        self.assertIn("1 item to bill", self.text("/inbox"))

    def test_extra_for_a_purchase(self):
        entries = self.bank(("LICENSEHUB", "-80.00"), ("GROCERY", "-9.00"))
        self.mark(entries[-8000])
        self.assertIn("Licensehub", self.text("/business/extras"))
        self.extra(entry=entries[-900])  # not a business purchase
        self.assertEqual(self.rows("client_extra"), [])
        self.extra(entry=entries[-8000], rate="100", quantity="1")
        self.assertEqual(self.rows("client_cost")[0]["client"], self.client_id)
        self.assertIn("cost you $80.00", self.text("/business/extras"))
        self.extra(entry=entries[-8000])  # each purchase once
        self.assertEqual(len(self.rows("client_extra")), 1)

    def test_renewals(self):
        fields = dict(business=self.biz, client=self.client_id, kind="Domain", name="client.example", expires=D(20), months="12",
                      remind_days="30", price="25")
        self.post(self.alex, "/business/renewals", **fields)
        self.post(self.alex, "/business/renewals", **{**fields, "name": "Far away", "expires": D(90)})
        self.post(self.alex, "/business/renewals", **{**fields, "name": "Bad", "months": "7"})
        self.assertEqual(len(self.rows("business_renewal")), 2)
        self.text("/business/renewals")  # shows the "added" messages
        inbox = self.text("/inbox")
        self.assertIn("Domain: client.example", inbox)
        self.assertNotIn("Far away", inbox)
        renewal = next(r for r in self.rows("business_renewal") if r["name"] == "client.example")
        path, until = f"/business/renewals/{renewal['id']}", bizbooks.add_months(D(20), 12)
        self.assertIn(f'value="{until}"', self.text("/business/renewals"))
        for _ in range(2):  # a double tap bills once
            self.post(self.alex, path, action="renewed", until=until, was=D(20), bill="1")
        extra, = self.rows("client_extra")
        self.assertEqual((extra["rate"], extra["description"]), (2500, "Domain renewal: client.example"))
        self.assertNotIn("Domain: client.example", self.text("/inbox"))
        self.post(self.alex, path, **{**fields, "expires": D(-2), "renews_itself": "1"})
        self.assertIn("Check that it went through", self.text("/inbox"))
        self.post(self.alex, path, action="stop")
        self.text("/business/renewals")  # shows the message naming it
        self.assertNotIn("client.example", self.text("/business/renewals"))

    def test_viewers_can_only_look(self):
        self.write("UPDATE app_user SET role='viewer' WHERE username='alex'")
        for path in ("tax", "extras", "renewals"):
            self.assertEqual(self.get(self.alex, f"/business/{path}").status_code, 200)
            self.assertEqual(self.post(self.alex, f"/business/{path}", business=self.biz).status_code, 403)


# The shared setup comes from BusinessTest; its own tests run in test_business.
for name in [n for n in dir(test_business.BusinessTest) if n.startswith("test_") and n not in vars(BooksTest)]:
    setattr(BooksTest, name, None)


if __name__ == "__main__":
    unittest.main()
