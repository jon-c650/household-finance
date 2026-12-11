import io
import time
import unittest
from datetime import date, timedelta
from unittest import mock

from fpdf import FPDF

from household import papers, receipts
from test_features import AdminBase

TODAY = date.today()
D = lambda n: (TODAY + timedelta(days=n)).isoformat()
US = lambda n: (TODAY + timedelta(days=n)).strftime("%m/%d/%Y")

APPRAISAL = f"""Uniform Residential Appraisal Report
Property Address 12 Oak St City Springfield State IL
Contract Price $ 395,000 Date of Contract {US(-30)}
Comparable sale 1 $ 388,000   Comparable sale 2 $ 412,500
my (our) opinion of the market value, as defined, of the real property that is the subject of this report is
$ 400,000 , as of {US(-9)} , which is the date of inspection and the effective date of this appraisal.
APPRAISED VALUE OF SUBJECT PROPERTY $ 400,000"""


def disclosure(closing):
    return f"""Closing Disclosure
Closing Information
Closing Date {US(closing)}
Sale Price $395,000
Lender Example Home Loans
Loan Terms
Loan Amount $300,000 NO
Interest Rate 6.125% NO
Monthly Principal & Interest $1,822.83 NO
Borrower SSN 123-45-6789 Loan ID # 1234567890
Appraisal Fee $405.00
Annual Percentage Rate (APR) 6.274%
First Payment Date {US(closing + 40)}"""

LETTER = """PRELIMINARY PAYMENT LETTER
Monthly Principal and Interest $ 1,822.83
Monthly Property Tax Reserve*** $ 312.50 *
Monthly Hazard Insurance Reserve $95 *
Monthly Flood Insurance Reserve $ *
Monthly Mortgage Insurance Reserve $ 135.62 *
Monthly City Property Taxes $ *
Total Preliminary Monthly Payment**** $2,365.95 Escrows Required"""


def pdf(text):
    doc = FPDF()
    doc.add_page()
    doc.set_font("Helvetica", size=11)
    for line in text.split("\n"):
        doc.multi_cell(0, 7, line, new_x="LMARGIN", new_y="NEXT")
    return bytes(doc.output())


def photo(text):
    from PIL import Image, ImageDraw, ImageFont
    image = Image.new("RGB", (1700, 1100), "white")
    ImageDraw.Draw(image).multiline_text((60, 60), text, fill="black", font=ImageFont.load_default(size=32), spacing=18)
    out = io.BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


class ReadingTest(unittest.TestCase):
    def test_figures_next_to_their_labels(self):
        self.assertEqual(papers.detect(APPRAISAL), "appraisal")
        self.assertEqual(papers.detect(disclosure(5)), "mortgage")
        self.assertIsNone(papers.detect("Home warranty"))
        self.assertEqual(papers.find_figures("appraisal", APPRAISAL), dict(value=40000000, valued=D(-9), price=39500000))
        self.assertEqual(papers.find_figures("mortgage", disclosure(5)), dict(
            loan_amount=30000000, rate="6.125", payment=182283, closing=D(5), first_payment=D(45), price=39500000,
            lender="Example Home Loans"))
        self.assertEqual(papers.find_figures("appraisal", "The market value is $352,000, as of then.")["value"], 35200000)
        self.assertEqual(papers.find_figures("mortgage", "Annual Interest Rate information to follow"), {})
        # The blank form's own wording isn't the appraisal's date, and dates can be written with dashes.
        form = "This form is for reports with an effective date on or after April 1, 2009. "
        self.assertNotIn("valued", papers.find_figures("appraisal", form))
        self.assertEqual(papers.find_figures("appraisal", form + "Effective Date of Appraisal: 12-8-2026")["valued"], "2026-12-08")
        self.assertEqual(papers.find_figures("other", APPRAISAL), {})

    def test_ai_sees_no_long_numbers_and_cannot_invent_figures(self):
        sent = {}

        def answer(service, prompt, schema, **_):
            sent["prompt"] = prompt
            return dict(value="", valued="", price="$395,000", closing=US(5), loan_amount="$310,000", lender="Another Bank",
                        rate="6.125%", payment="$1,822.83", first_payment="soon")
        with mock.patch.object(papers.ai, "call_json", side_effect=answer):
            found = papers.ask_ai({}, "mortgage", disclosure(5))
        self.assertEqual(found, dict(price=39500000, closing=D(5), rate="6.125", payment=182283))
        self.assertNotIn("123-45-6789", sent["prompt"])
        self.assertNotIn("1234567890", sent["prompt"])
        self.assertIn("$300,000", sent["prompt"])

    @unittest.skipUnless(receipts.tesseract_enabled(), "needs Tesseract")
    def test_scans_and_photos(self):
        text = "Closing Disclosure\nLoan Amount $300,000\nInterest Rate 6.125%"
        scan = FPDF()
        scan.add_page()
        scan.image(io.BytesIO(photo(text)), w=180)
        for payload, mime in ((photo(text), "image/png"), (bytes(scan.output()), "application/pdf")):
            found = papers.find_figures("mortgage", papers.document_text(payload, mime, time.monotonic() + 60))
            self.assertEqual((found.get("loan_amount"), found.get("rate")), (30000000, "6.125"))


class PapersTest(AdminBase):
    def setUp(self):
        super().setUp()
        self.enroll(self.alex, "alex")
        self.post(self.alex, "/assets", name="New home", kind="Property", owner="0", value="400000", description="12 Oak St, Springfield, IL 62701")
        self.home = self.app_rows("SELECT id FROM account WHERE name='New home'")[0]["id"]
        self.url = f"/assets/{self.home}/documents"

    def save(self, *files, kind=""):
        self.post(self.alex, self.url, kind=kind, files=[(io.BytesIO(body), name) for name, body in files])

    def page(self, path=None):
        return self.get(self.alex, path or self.url).data.decode()

    def figures(self, **fields):
        self.post(self.alex, f"/assets/{self.home}/purchase", **{**dict(
            value="400,000", valued=D(-9), price="395,000", closing=D(5), loan_amount="300,000", lender="Example Home Loans",
            rate="6.125", payment="1822.83", first_payment=D(45), loan="new", loan_name="Mortgage"), **fields})

    def worth(self, name, on=D(0)):
        row = self.app_rows("SELECT * FROM account WHERE name=?", (name,))[0]
        return row["opening"] + sum(e["amount"] for e in self.app_rows("SELECT * FROM entry WHERE account=?", (row["id"],)) if e["posted"] <= on)

    def test_documents_are_kept_read_and_removed(self):
        self.save(("appraisal.pdf", pdf(APPRAISAL)), ("closing.pdf", pdf(disclosure(5))))
        rows = {r["filename"]: r for r in self.app_rows("SELECT * FROM asset_document")}
        self.assertEqual({n: r["kind"] for n, r in rows.items()}, {"appraisal.pdf": "appraisal", "closing.pdf": "mortgage"})
        page = self.page()
        for text in ('value="400000.00"', 'value="300000.00"', 'value="6.125"', f'value="{D(5)}"', "From appraisal", "Documents"):
            self.assertIn(text, page)
        self.assertIn("Documents (2)", self.page("/assets"))
        self.assertEqual(self.worth("New home"), 40000000)  # reading changes nothing
        doc = rows["appraisal.pdf"]["id"]
        sent = self.get(self.alex, f"/documents/{doc}/file")
        self.assertTrue(sent.data.startswith(b"%PDF-"))
        self.assertEqual(sent.mimetype, "application/pdf")
        self.assertEqual(self.app.test_client().get(f"/documents/{doc}/file", base_url="https://localhost").location, "/login")
        self.save(("notes.docx", b"PK\x03\x04 not a pdf"))
        self.assertIn("isn&#39;t a PDF or photo", self.page())
        self.save(("broken.pdf", b"%PDF-1.4 broken"), kind="mortgage")  # kept, just not read
        self.assertIn("No figures could be read", self.page())
        self.post(self.alex, f"/accounts/{self.home}/remove")
        self.assertIn("documents are saved with it", self.page())
        self.post(self.alex, f"/documents/{doc}/update", title="Appraisal 2026", kind="other")
        self.assertIn("Appraisal 2026", self.page())
        for r in self.app_rows("SELECT id FROM asset_document"):
            self.post(self.alex, f"/documents/{r['id']}/delete")
        self.assertEqual(self.app_rows("SELECT document FROM asset_document_file"), [])
        self.figures(total="2400")
        self.post(self.alex, f"/accounts/{self.home}/remove")
        self.assertEqual(self.app_rows("SELECT account FROM asset_purchase UNION ALL SELECT account FROM asset_payment"), [])

    def test_large_upload_is_allowed_here_only(self):
        big = pdf(APPRAISAL) + b"\n%" + b"x" * 16_000_000
        self.save(("big.pdf", big))
        self.assertEqual(self.app_rows("SELECT size FROM asset_document"), [{"size": len(big)}])

    def test_waits_for_closing_then_records_everything_once(self):
        self.figures(action="record", leave_out="1")  # closing is ahead, so it's only saved
        self.assertEqual(self.worth("New home"), 0)
        self.assertEqual(self.app_rows("SELECT id FROM account WHERE kind='Mortgage'"), [])
        self.assertIn("saved and waiting", self.page("/assets"))
        self.assertNotIn("record the closing", self.page("/inbox"))

        self.figures(closing=D(0), action="save")  # closing day
        self.assertIn("record the closing", self.page("/inbox"))
        self.assertEqual(self.app.test_cli_runner().invoke(args=["notify"]).exit_code, 0)  # no page address outside a request
        self.figures(closing=D(0), action="record")
        self.assertEqual((self.worth("New home"), self.worth("Mortgage")), (40000000, -30000000))
        self.assertIn("$100,000.00", self.page("/assets"))
        detail = self.app_rows("SELECT * FROM asset_detail")[0]
        self.assertEqual((detail["purchase_price"], detail["purchase_date"], detail["description"]),
                         (39500000, D(0), "12 Oak St, Springfield, IL 62701"))
        terms = self.app_rows("SELECT * FROM debt_terms WHERE account=?", (detail["loan"],))[0]
        self.assertEqual((terms["minimum"], terms["due_day"]), (182283, int(D(45)[-2:])))
        self.assertNotIn("record the closing", self.page("/inbox"))
        self.figures(closing=D(0), action="record")  # pressed twice
        self.assertIn("already linked", self.page())
        self.assertEqual(len(self.app_rows("SELECT id FROM account WHERE kind='Mortgage'")), 1)

        # A later appraisal changes the value from today, and leaves the mortgage's balance alone.
        self.figures(closing=D(0), action="record", value="420000", loan=detail["loan"], loan_amount="1")
        self.assertEqual((self.worth("New home"), self.worth("Mortgage")), (42000000, -30000000))

    def test_recorded_a_few_days_late_counts_from_closing_day(self):
        self.figures(closing=D(-3), action="record")
        self.assertEqual((self.worth("New home", D(-3)), self.worth("Mortgage", D(-3))), (40000000, -30000000))
        self.assertEqual({r["opened"] for r in self.app_rows("SELECT opened FROM account")}, {D(-3)})

    def test_an_old_purchase_starts_the_loan_today(self):
        self.figures(closing=D(-900), action="record", loan_amount="280000")
        self.assertEqual(self.app_rows("SELECT opened, opening FROM account WHERE kind='Mortgage'"), [{"opened": D(0), "opening": -28000000}])
        self.assertEqual(self.app_rows("SELECT purchase_date FROM asset_detail")[0]["purchase_date"], D(-900))

    def test_escrow_and_total_payment(self):
        self.assertEqual(papers.find_figures("mortgage", LETTER), dict(
            payment=182283, tax=31250, insurance=9500, mortgage_insurance=13562, total=236595))
        checklist = "Estimated Taxes, Insurance & Assessments $407.50 x Property Taxes YES x Homeowner's Insurance YES"
        self.assertEqual(papers.find_figures("mortgage", checklist), {})
        self.save(("letter.pdf", pdf(LETTER)), kind="mortgage")
        page = self.page()
        for text in ('value="312.50"', 'value="95.00"', 'value="135.62"', 'value="2365.95"', "Total monthly payment"):
            self.assertIn(text, page)
        self.assertNotIn("The total includes", page)  # the parts add up
        self.figures(action="save", total="2400", tax="312.50", insurance="95", mortgage_insurance="135.62")
        self.assertEqual(self.app_rows("SELECT tax, insurance, mortgage_insurance, total FROM asset_payment"),
                         [dict(tax=31250, insurance=9500, mortgage_insurance=13562, total=240000)])
        self.assertIn("The total includes $34.05 more", self.page())
        self.figures(closing=D(0), action="record", total="2400", tax="312.50", insurance="95", mortgage_insurance="135.62")
        loan = self.app_rows("SELECT loan FROM asset_detail")[0]["loan"]
        self.assertEqual(self.app_rows("SELECT minimum FROM debt_terms WHERE account=?", (loan,))[0]["minimum"], 182283)  # only P&I pays down the loan

    def test_wrong_entries_change_nothing(self):
        for bad in (dict(value="-5"), dict(rate="lots"), dict(closing=""), dict(value="", loan_amount="")):
            self.figures(**{"closing": D(0), "action": "record", **bad})
        self.assertEqual(self.app_rows("SELECT account FROM asset_purchase"), [])
        self.assertEqual(self.worth("New home"), 40000000)


if __name__ == "__main__":
    unittest.main()
