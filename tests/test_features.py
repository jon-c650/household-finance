import calendar
import io
import os
import sqlite3
import time
import hashlib
import json
import re
import unittest
import urllib.error
from datetime import date, timedelta
from types import SimpleNamespace
from unittest import mock

import pyotp
from PIL import Image, ImageDraw

from household import ai as ai_helpers
from household import receipts as receipt_ocr
from household import simplefin
from household import mailer
from household import websearch
from household.statements import read_statement
from household import logos
from household.finance import (recurring_flows, bill_covers, project_balance, step_flow, retirement_projection, merchant_key, add_months, pay_ahead_date, goal_speedup, allocate, budget_status, detect_recurring, flow_ratio, goal_progress,
                               guess_category, parse_ofx, savings_plan,
                               parse_receipt_text, preset_range, forecast, forecast_settled, home_office,
                               tax_deductible, cancel_check, sub_upcoming, trim_progress)

from test_mvp import HouseholdCase

TODAY = date.today()
D = lambda days: (TODAY - timedelta(days=days)).isoformat()


def jpeg():
    out = io.BytesIO()
    Image.new("RGB", (60, 90), "white").save(out, "JPEG")
    return out.getvalue()


def receipt_photo(angle=6, background=(60, 45, 35)):
    """A phone-style photo: a tilted paper receipt on a dark table."""
    paper = Image.new("RGB", (500, 1100), (246, 244, 238))
    draw = ImageDraw.Draw(paper)
    for i in range(30):
        draw.text((30, 30 + i * 34), f"ITEM {i:02d} ............ {i * 1.37:6.2f}", fill=(25, 25, 25))
    paper = paper.rotate(angle, expand=True, fillcolor=background)
    photo = Image.new("RGB", (1000, 1500), background)
    photo.paste(paper, ((1000 - paper.width) // 2, (1500 - paper.height) // 2))
    out = io.BytesIO()
    photo.save(out, "JPEG")
    return out.getvalue()


OFX = f"""OFXHEADER:100
DATA:OFXSGML
<OFX><BANKMSGSRSV1><STMTTRNRS><STMTRS><BANKTRANLIST>
<STMTTRN><TRNTYPE>DEBIT<DTPOSTED>{D(3).replace('-', '')}120000[-8:PST]<TRNAMT>-42.17<FITID>A1<NAME>SHELL OIL 1234<MEMO>SHELL OIL 1234
<STMTTRN><TRNTYPE>CREDIT<DTPOSTED>{D(2).replace('-', '')}<TRNAMT>1500.00<FITID>A2<NAME>ACME PAYROLL<MEMO>DIRECT DEP
</BANKTRANLIST></STMTRS></STMTTRNRS></BANKMSGSRSV1></OFX>""".encode()


def statement_pdf(lines, binary=b""):
    """A minimal one-page PDF with real text, like an issuer's statement. ``binary`` is embedded as an
    extra data stream (like a statement's images) so the file stays valid at any size."""
    body = "BT /F1 11 Tf 50 750 Td 14 TL " + " ".join(f"({line}) '" for line in lines) + " ET"
    objects = ["<< /Type /Catalog /Pages 2 0 R >>", "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
               "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> "
               "/Contents 5 0 R >>", "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
               f"<< /Length {len(body)} >>\nstream\n{body}\nendstream"]
    if binary:
        objects.append(b"<< /Length %d >>\nstream\n" % len(binary) + binary + b"\nendstream")
    out, offsets = b"%PDF-1.4\n", []
    for number, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + (obj if isinstance(obj, bytes) else obj.encode()) + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{offset:010d} 00000 n \n".encode() for offset in offsets)
    return out + f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF".encode()


class ParsingTest(unittest.TestCase):
    def test_simplefin_failures_say_why(self):
        import socket
        cases = [(urllib.error.URLError(TimeoutError("timed out")), "didn't answer within 40 seconds"),
                 (urllib.error.URLError(socket.gaierror(-2, "Name or service not known")), "DNS problem"),
                 (ConnectionRefusedError(111, "refused"), "refused")]
        for error, words in cases:
            with mock.patch("urllib.request.urlopen", side_effect=error):
                with self.assertRaisesRegex(simplefin.SimpleFINError, words):
                    simplefin.fetch("https://user:pw@bridge.example/simplefin", TODAY)

    def test_statement_figures_are_read_from_pdf_text(self):
        read = lambda *lines: read_statement(statement_pdf(lines))
        self.assertEqual(read("Statement Closing Date 11/04/2026", "Previous Balance $490.21", "New Balance $378.36",
                              "Credit Limit $2,500.00", "Available Credit $2,121.64"),
                         dict(ending="2026-11-04", closing=37836, credit_limit=250000, has_text=True))
        found = read("Billing Period: 10/05/2026 - 11/04/2026", "New Balance:", "$544.26", "Total Credit Line $1,800.00")
        self.assertEqual((found["ending"], found["closing"], found["credit_limit"]), ("2026-11-04", 54426, 180000))
        found = read("Statement Date Nov 4, 2026", "New Balance -$12.50")
        self.assertEqual((found["ending"], found["closing"], found["credit_limit"]), ("2026-11-04", -1250, None))
        self.assertEqual(read("Statement Closing Date 11/04/26", "New Balance $0.00")["closing"], 0)
        # Synchrony's Amazon statements: whole-dollar limit, "from ... to ..." cycle and "as of" dates.
        found = read("New Balance: $38.09", "Total Minimum Payment Due: $38.09", "Payment Due Date: 02/08/2026",
                     "Previous Balance as of 12/17/2025 $3,120.13", "New Balance as of 01/16/2026 $38.09",
                     "31 Day Billing Cycle from 12/17/2025 to 01/16/2026", "Credit Limit $6,000",
                     "Available Credit $5,961")
        self.assertEqual((found["ending"], found["closing"], found["credit_limit"]), ("2026-01-16", 3809, 600000))
        found = read("Billing Cycle from 12/17/2025 to 01/16/2026", "New Balance $1.00", "Credit Limit 2,500.00")
        self.assertEqual((found["ending"], found["credit_limit"]), ("2026-01-16", 250000))
        self.assertEqual(read("Hello")["closing"], None)
        future = (TODAY + timedelta(days=40)).strftime("%m/%d/%Y")
        self.assertIsNone(read(f"Statement Closing Date {future}", "New Balance $1.00")["ending"])
        with self.assertRaises(ValueError):
            read_statement(b"not a pdf")

    def test_categories(self):
        self.assertEqual(guess_category("CHEVRON 0091234 SAN JOSE"), "Gas & fuel")
        self.assertEqual(guess_category("COSTCO GAS #123"), "Gas & fuel")
        self.assertEqual(guess_category("COSTCO WHSE #123"), "Shopping")
        self.assertEqual(guess_category("costco whse", [("costco whse", "Groceries")]), "Groceries")
        self.assertIsNone(guess_category("ZZQ LLC"))

    def test_receipt_text(self):
        text = "WHOLE FOODS MARKET\n123 Main\n03/14/2025 10:31\nBANANAS 1.29\nSUBTOTAL 41.00\nTAX 3.12\nTOTAL $44.12\nCHANGE 5.88"
        fields = parse_receipt_text(text)
        self.assertEqual(fields["merchant"], "WHOLE FOODS MARKET")
        self.assertEqual(fields["purchased"], "2025-03-14")
        self.assertEqual(fields["total"], 4412)
        self.assertEqual(fields["tax"], 312)

    def test_ofx(self):
        rows = parse_ofx(OFX)
        self.assertEqual(rows[0], (D(3), "SHELL OIL 1234", -4217, "A1"))
        self.assertEqual(rows[1][2], 150000)
        with self.assertRaises(ValueError):
            parse_ofx(b"Date,Amount\n")

    def test_simplefin_splits_pending_and_reads_available(self):
        stamp = lambda days: int(time.mktime((TODAY - timedelta(days=days)).timetuple())) + 43200
        payload = {"errors": [], "accounts": [{
            "id": "ACT-1", "name": "Checking", "org": {"name": "Wells Fargo"}, "currency": "USD",
            "balance": "1019.51", "available-balance": "3409.35", "balance-date": stamp(1),
            "transactions": [
                {"id": "p1", "posted": stamp(2), "amount": "-47.11", "description": "WINCO FOODS"},
                {"id": "q1", "posted": 0, "pending": True, "amount": "2938.78", "description": "PAYROLL"},
                {"id": "q2", "posted": 0, "transacted_at": stamp(0), "pending": True, "amount": "-86.52",
                 "description": "TRADER JOE S"}]}]}
        with mock.patch.object(simplefin, "_get", return_value=payload) as get:
            (account,), errors = simplefin.fetch("https://u:p@bridge.example/simplefin", TODAY - timedelta(days=5))
        self.assertEqual(get.call_args[0][1]["pending"], 1)
        self.assertEqual((account["balance"], account["available"]), (101951, 340935))
        self.assertEqual(account["transactions"], [("p1", D(2), "WINCO FOODS", -4711)])
        self.assertEqual(account["pending"], [("q2", D(0), "TRADER JOE S", -8652), ("q1", None, "PAYROLL", 293878)])
        self.assertTrue(account["refreshed"].endswith("+00:00"))  # when SimpleFIN last got data from the bank
        payload["accounts"][0].pop("available-balance")
        with mock.patch.object(simplefin, "_get", return_value=payload):
            (account,), _ = simplefin.fetch("https://u:p@bridge.example/simplefin", TODAY - timedelta(days=5))
        self.assertIsNone(account["available"])

    def test_simplefin_version_2_names_banks_and_errors(self):
        stamp = int(time.mktime(TODAY.timetuple()))
        payload = {"connections": [{"conn_id": "CON-1", "name": "Wells Fargo", "org_name": "Wells Fargo"}],
                   "errlist": [{"code": "con.auth", "msg": "Login failed", "conn_id": "CON-1"},
                               {"code": "act.missingdata", "msg": "", "conn_id": "CON-1", "account_id": "ACT-1"},
                               {"code": "gen.api", "msg": "Something else broke"}],
                   "accounts": [{"id": "ACT-1", "name": "Card", "conn_id": "CON-1", "currency": "USD",
                                 "balance": "-20.00", "balance-date": stamp, "transactions": []}]}
        with mock.patch.object(simplefin, "_get", return_value=payload) as get:
            (account,), errors = simplefin.fetch("https://u:p@bridge.example/simplefin", TODAY - timedelta(days=5))
        self.assertEqual(get.call_args[0][1]["version"], 2)
        self.assertEqual(account["org"], "Wells Fargo")
        self.assertIn("Wells Fargo: the bank sign-in needs attention. Sign in to the SimpleFIN website "
                      "and fix this connection (Login failed)", errors)
        self.assertIn("Wells Fargo · Card: SimpleFIN got only part of this account's data", errors)
        self.assertIn("Something else broke", errors)

    def test_presets(self):
        start, end = preset_range("last-year", date(2026, 3, 5))
        self.assertEqual((start, end), ("2025-01-01", "2025-12-31"))
        self.assertEqual(preset_range("last-month", date(2026, 3, 5)), ("2026-02-01", "2026-02-28"))

    def test_normalize_strips_and_rejects(self):
        content, mime = receipt_ocr.normalize(jpeg())
        self.assertEqual(mime, "image/jpeg")
        with self.assertRaises(ValueError):
            receipt_ocr.normalize(b"<html>not an image</html>")

    def test_claude_extraction(self):
        payload = {"is_receipt": True, "merchant": "Arco #42", "purchased": D(1), "total": 51.3, "tax": None,
                   "category": "Gas & fuel", "payment": "VISA 1234",
                   "items": [{"description": "Regular 11.2 gal", "amount": 51.3}], "text": "ARCO"}
        response = SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text=json.dumps(payload))])
        client = mock.Mock()
        client.beta.messages.create.return_value = response
        with mock.patch("anthropic.Anthropic", return_value=client):
            fields = receipt_ocr.ocr_claude(b"jpeg", "image/jpeg")
        self.assertEqual(fields["total"], 5130)
        self.assertEqual(fields["category"], "Gas & fuel")
        kwargs = client.beta.messages.create.call_args.kwargs
        self.assertEqual(kwargs["model"], "claude-opus-5-5")
        self.assertEqual(kwargs["output_config"]["format"]["type"], "json_schema")


class FeatureTest(HouseholdCase):
    def setUp(self):
        super().setUp()
        self.enroll(self.alex, "alex")

    def account(self, name="Visa", kind="Credit card", owner="0"):
        response = self.post(self.alex, "/accounts", name=name, owner=owner, kind=kind,
                             institution="Citi", opened=D(60), opening="0")
        self.assertEqual(response.status_code, 302)
        page = self.get(self.alex, "/").data
        return re.search(rb'href="(/accounts/[a-f0-9]+)">' + name.encode(), page).group(1).decode()

    def upload_receipt(self, fields, engine="Claude"):
        result = dict(is_receipt=True, payment=None, items=[], text="", tax=None, **fields)
        with mock.patch.object(receipt_ocr, "read_receipt", return_value=(result, engine, None)):
            response = self.alex.post("/receipts", base_url="https://localhost", data={
                "csrf": self.csrf(), "owner": "1", "file": (io.BytesIO(jpeg()), "gas.jpg")})
        self.assertEqual(response.status_code, 302)
        return response.location

    def csrf(self):
        with self.alex.session_transaction(base_url="https://localhost") as state:
            return state["csrf"]

    def test_photo_after_sign_in_ran_out_goes_to_sign_in_and_back(self):
        capture = "https://localhost/receipts/capture"
        self.assertIn(b'name="session-ends"', self.get(self.alex, "/receipts/capture").data)
        with self.alex.session_transaction(base_url="https://localhost") as state:
            state["verified_at"] -= 9 * 3600  # the phone app sat on this page past the sign-in
        response = self.alex.post("/receipts", base_url="https://localhost", headers={"Referer": capture}, data={
            "csrf": self.csrf(), "owner": "1", "file": (io.BytesIO(jpeg()), "gas.jpg")})
        self.assertEqual(response.location, "/login")
        page = self.get(self.alex, "/login").data
        self.assertIn(b"You were signed out, so that wasn&#39;t saved", page)
        self.assertNotIn(b'name="session-ends"', page)
        self.assertEqual(self.app_rows("SELECT id FROM receipt"), [])
        response = self.post(self.alex, "/login", username="alex", password="long-test-passphrase")
        self.assertEqual(response.location, "/mfa")
        self.get(self.alex, "/mfa")
        response = self.post(self.alex, "/mfa", code=pyotp.TOTP(self.seeds["alex"]).at(int(time.time()) + 30))
        self.assertEqual(response.location, "/receipts/capture")

    def test_cookie_gone_or_stale_page_is_not_a_bare_400(self):
        fresh = self.app.test_client()
        response = fresh.post("/receipts", base_url="https://localhost",
                              headers={"Referer": "https://localhost/capture"}, data={"owner": "1"})
        self.assertEqual(response.location, "/login")
        response = self.alex.post("/budgets", base_url="https://localhost",
                                  headers={"Referer": "https://localhost/budgets"}, data={"csrf": "old-token"})
        self.assertEqual(response.location, "/budgets")
        self.assertIn(b"That page was out of date", self.get(self.alex, "/budgets").data)
        response = self.alex.post("/budgets", base_url="https://localhost",
                                  headers={"Referer": "https://evil.example/x"}, data={"csrf": "old-token"})
        self.assertEqual(response.location, "/")

    def test_signed_out_page_returns_after_sign_in(self):
        self.alex.post("/logout", base_url="https://localhost", data={"csrf": self.csrf()})
        self.assertEqual(self.get(self.alex, "/budgets?view=1").location, "/login")
        self.get(self.alex, "/login")
        self.post(self.alex, "/login", username="alex", password="long-test-passphrase")
        self.get(self.alex, "/mfa")
        response = self.post(self.alex, "/mfa", code=pyotp.TOTP(self.seeds["alex"]).at(int(time.time()) + 30))
        self.assertEqual(response.location, "/budgets?view=1")

    def test_times_show_in_the_household_time_zone(self):
        before = os.environ.get("TZ")

        def restore():  # the zone is process-wide: put back what the rest of the tests run in
            if before is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = before
            time.tzset()

        self.addCleanup(restore)
        self.post(self.alex, "/admin/verify", code=pyotp.TOTP(self.seeds["alex"]).at(int(time.time()) + 30))
        from household import DEFAULT_ZONE  # the server's own zone until one is chosen
        self.assertIn(f'<option value="{DEFAULT_ZONE}" selected>'.encode(), self.get(self.alex, "/admin").data)
        self.post(self.alex, "/admin/time-zone", zone="America/Los_Angeles")
        self.assertEqual(self.app.jinja_env.filters["day"]("2026-12-06T03:58:31+00:00"), "2026-12-05")
        self.assertEqual(self.app.jinja_env.filters["when"]("2026-12-06T03:58:31+00:00"), "2026-12-05 7:58 PM")
        self.assertEqual(self.app.jinja_env.filters["clock"]("2026-12-05T19:58:31-08:00"), "7:58 PM")
        self.assertEqual(self.app.jinja_env.filters["day"]("2026-12-05"), "2026-12-05")  # plain dates stay as they are
        self.assertEqual(self.post(self.alex, "/admin/time-zone", zone="America/New_York").status_code, 302)
        self.assertEqual(self.post(self.alex, "/admin/time-zone", zone="Mars/Olympus").status_code, 400)
        page = self.get(self.alex, "/admin").data
        self.assertIn(b'<option value="America/New_York" selected>Eastern', page)
        self.assertIn(b"Time zone set to Eastern", page)
        self.assertEqual(self.app.jinja_env.filters["when"]("2026-12-06T03:58:31+00:00"), "2026-12-05 10:58 PM")
        self.assertEqual(self.app_rows("SELECT detail FROM audit WHERE action='Admin time zone' ORDER BY happened"),
                         [{"detail": "Pacific"}, {"detail": "Eastern"}])

    def test_receipt_project_counts_now_and_moves_to_the_bank_charge(self):
        self.post(self.alex, "/projects", name="Move", kind="other", status="active")
        project = self.app_rows("SELECT id FROM project")[0]["id"]
        self.assertIn(b"Move</option>", self.get(self.alex, "/receipts/capture").data)
        location = self.upload_receipt(dict(merchant="Hardware Barn", purchased=D(1), total=4218, category="Home improvement"))
        receipt = location.rsplit("/", 1)[1]
        self.assertIn(b"No project</option>", self.get(self.alex, location).data)
        self.assertEqual(self.post(self.alex, location + "/project", project=project).status_code, 302)
        page = self.get(self.alex, location).data.decode()
        self.assertIn(f'<option value="{project}" selected>Move', page)
        self.assertIn("When the bank charge arrives", page)
        page = self.get(self.alex, f"/projects/{project}").data.decode()
        self.assertIn("$42.18", page)
        self.assertIn("Receipt, waiting for the bank charge", page)
        self.assertIn("0 transactions + 1 receipt", page)
        account = self.account()
        self.upload(self.alex, account + "/import", f"Date,Description,Amount\n{D(0)},HARDWARE BARN 12,-42.18\n".encode())
        self.assertEqual(self.app_rows("SELECT project FROM receipt_project"), [])
        tagged = self.app_rows("""SELECT project_item.project FROM project_item
                                  JOIN receipt ON receipt.entry=project_item.entry WHERE receipt.id=?""", (receipt,))
        self.assertEqual(tagged, [{"project": project}])
        page = self.get(self.alex, f"/projects/{project}").data.decode()
        self.assertIn("1 transaction ·", page)
        self.assertNotIn("waiting for the bank charge", page)
        self.assertEqual(page.count("$42.18"), 2)  # spent tile and the one line, not counted twice
        self.assertIn(f'<option value="{project}" selected>Move', self.get(self.alex, location).data.decode())
        self.post(self.alex, location + "/project", project="")
        self.assertEqual(self.app_rows("SELECT * FROM project_item"), [])

    def test_receipt_photo_is_cropped_and_the_original_kept(self):
        tidy = receipt_ocr.tidy(receipt_ocr.normalize(receipt_photo())[0])
        width, height = Image.open(io.BytesIO(tidy)).size
        self.assertTrue(480 < width < 600 and 1050 < height < 1200, (width, height))  # the paper, not the table
        self.assertIsNone(receipt_ocr.tidy(jpeg()))  # nothing to find: kept as taken
        result = dict(is_receipt=True, payment=None, items=[], text="", tax=None, merchant="Hardware", purchased=D(1),
                      total=1000, category="Home improvement")
        with mock.patch.object(receipt_ocr, "read_receipt", return_value=(result, "Claude", None)) as read:
            response = self.alex.post("/receipts", base_url="https://localhost", data={
                "csrf": self.csrf(), "owner": "1", "file": (io.BytesIO(receipt_photo()), "IMG_1.jpg")})
        self.assertEqual(Image.open(io.BytesIO(read.call_args.args[0])).size, (width, height))  # OCR reads the clean one
        location = response.location
        page = self.get(self.alex, location).data
        self.assertIn(b"Cropped and cleaned up automatically", page)
        self.assertEqual(Image.open(io.BytesIO(self.get(self.alex, location + "/original").data)).size, (1000, 1500))
        self.post(self.alex, location + "/photo", use="original")
        self.assertEqual(Image.open(io.BytesIO(self.get(self.alex, location + "/file").data)).size, (1000, 1500))
        self.assertEqual(self.get(self.alex, location + "/original").status_code, 404)
        self.assertIn(b"Crop and clean up", self.get(self.alex, location).data)
        self.post(self.alex, location + "/photo", use="tidy")
        self.assertEqual(Image.open(io.BytesIO(self.get(self.alex, location + "/file").data)).size, (width, height))
        self.post(self.alex, location + "/delete")
        self.assertEqual(self.app_rows("SELECT receipt FROM receipt_original"), [])

    def test_short_money_uses_millions(self):
        short = self.app.jinja_env.filters["short_money"]
        self.assertEqual([short(150000000), short(200000000), short(125000000), short(50000000), short(99900)],
                         ["$1.5M", "$2M", "$1.25M", "$500k", "$999"])

    def test_retirement_projection_math(self):
        self.assertEqual(retirement_projection(100000, 0, 0, 3), [100000, 100000, 100000, 100000])
        self.assertEqual(retirement_projection(0, 10000, 0, 2), [0, 120000, 240000])
        grown = retirement_projection(1000000, 0, 700, 10)
        self.assertAlmostEqual(grown[-1], 1000000 * 1.07 ** 10, delta=5)  # 7% a year, compounded monthly

    def test_retirement_page(self):
        self.assertIn(b"Add one</a> with the kind Retirement", self.get(self.alex, "/retirement").data)
        k401 = self.account("Work 401k", "Retirement", owner="1")
        self.upload(self.alex, k401 + "/import", f"Date,Description,Amount\n{D(2)},PAYROLL CONTRIBUTION,500.00\n".encode())
        brokerage = self.account("Brokerage", "Investment", owner="1")
        self.upload(self.alex, brokerage + "/import", f"Date,Description,Amount\n{D(2)},DEPOSIT,1000.00\n".encode())
        page = self.get(self.alex, "/retirement").data.decode()
        self.assertIn("Work 401k", page)
        self.assertIn("$500.00", page)
        self.assertIn("Tick any investment account", page)
        brokerage_id = brokerage.rsplit("/", 1)[1]
        self.post(self.alex, "/retirement/accounts", account=brokerage_id)
        self.assertIn("$1,500.00", self.get(self.alex, "/retirement").data.decode())
        response = self.post(self.alex, "/retirement/plan/1", birth_year=str(date.today().year - 40), retire_age="65",
                             monthly="500", employer="250", return_pct="5", yearly_limit="23,000")
        self.assertEqual(response.status_code, 302)
        page = self.get(self.alex, "/retirement").data.decode()
        expected = retirement_projection(150000, 75000, 500, 25)[-1]
        self.assertIn(self.app.jinja_env.filters["money"](expected), page)
        self.assertIn("25 years from now", page)
        self.assertIn("Where it's headed", page)
        self.assertIn("of the $23,000.00 limit", page)
        self.assertIn("isn't financial advice", page)
        self.post(self.alex, "/retirement/plan/1", return_pct="40")
        self.assertIn("between -5% and 15%", self.get(self.alex, "/retirement").data.decode())
        self.assertIn(b"Retirement</a>", self.get(self.alex, "/savings").data)

    def test_receipt_counts_once_and_matches_import(self):
        location = self.upload_receipt(dict(merchant="Chevron", purchased=D(5), total=4810, category="Gas & fuel"))
        page = self.get(self.alex, location).data
        self.assertIn(b"$48.10", page)
        self.assertIn(b"Not matched yet", page)
        self.assertEqual(self.get(self.alex, location + "/file").mimetype, "image/jpeg")
        report = self.get(self.alex, f"/reports?start={D(30)}&end={D(0)}&category=Gas+%26+fuel").data
        self.assertIn(b"$48.10", report)
        self.assertIn(b"Receipt \xc2\xb7 not yet matched", report)

        account = self.account()
        payload = f"Date,Description,Amount,ID\n{D(4)},CHEVRON 0042 SAN JOSE,-48.10,t1\n{D(4)},Lunch spot,-12.00,t2\n".encode()
        self.upload(self.alex, account + "/import", payload, reference="ID")
        self.assertIn(b"1 receipt matched", self.get(self.alex, account).data)
        self.assertIn(b"Unlink", self.get(self.alex, location).data)
        report = self.get(self.alex, f"/reports?start={D(30)}&end={D(0)}&category=Gas+%26+fuel").data
        self.assertNotIn(b"not yet matched", report)
        self.assertEqual(report.count(b"-$48.10"), 1)  # one transaction row, not two
        csv = self.get(self.alex, f"/reports?start={D(30)}&end={D(0)}&format=csv").data.decode()
        self.assertIn("CHEVRON 0042 SAN JOSE,Gas & fuel", csv)
        self.assertIn(",-48.10,Ledger,yes", csv)
        self.assertIn("Lunch spot", csv)

    def test_unreadable_receipt_needs_review(self):
        location = self.upload_receipt(dict(merchant=None, purchased=None, total=None, category="Uncategorized"),
                                       engine="Manual")
        self.assertIn(b"1 quick thing to sort", self.get(self.alex, "/").data)
        self.assertIn(b"Receipts to check", self.get(self.alex, "/inbox").data)
        self.post(self.alex, location, merchant="Kwik Trip #881", purchased=D(2), total="30.00", tax="",
                  category="Gas & fuel", owner="1", notes="", remember="1")
        self.assertNotIn(b"quick thing", self.get(self.alex, "/").data)
        self.assertIn(b"kwik trip", self.get(self.alex, "/rules").data)
        cash = self.account("Wallet", "Cash")
        self.post(self.alex, location + "/record", account=cash.split("/")[-1])
        self.assertIn(b"Kwik Trip #881", self.get(self.alex, cash).data)
        self.post(self.alex, location + "/delete")
        self.assertEqual(self.get(self.alex, location).status_code, 404)

    def test_ofx_import_and_rules(self):
        account = self.account("Checking", "Checking")
        for _ in range(2):
            self.post(self.alex, account + "/import-ofx", file=(io.BytesIO(OFX), "bank.qfx"))
        page = self.get(self.alex, account).data
        self.assertIn(b"2 already present", page)
        self.assertRegex(page.decode(), r'<option[^>]*\bselected\b[^>]*>Gas\ \&amp;\ fuel')
        self.post(self.alex, "/rules", pattern="ACME PAYROLL", category="Income")
        self.post(self.alex, "/rules/apply")
        self.assertRegex(self.get(self.alex, account).data.decode(), r'<option[^>]*\bselected\b[^>]*>Income')

    def test_compare_months(self):
        from household.finance import add_months
        self.post(self.alex, "/accounts", name="Visa", owner="0", kind="Credit card", institution="Citi",
                  opened=D(120), opening="0")
        account = re.search(r'href="(/accounts/[a-f0-9]+)">Visa', self.get(self.alex, "/").data.decode()).group(1)
        first = TODAY.replace(day=1)
        last_month, before = add_months(first, -1), add_months(first, -2)
        for when, memo, amount, category in ((last_month, "SAFEWAY", "-120.00", "Groceries"),
                                             (last_month, "CHIPOTLE", "-30.00", "Dining"),
                                             (before, "SAFEWAY", "-100.00", "Groceries"),
                                             (before, "CINEMA", "-25.00", "Entertainment")):
            self.post(self.alex, account + "/entry", posted=when.replace(day=2).isoformat(), memo=memo,
                      amount=amount, category=category)
        page = self.get(self.alex, "/reports/compare").data.decode()
        self.assertIn(f"{last_month:%B %Y} vs {before:%B %Y}", page)
        self.assertIn("$150.00", page)
        self.assertIn("$125.00", page)
        self.assertIn("+$25.00", page)  # total change
        self.assertIn("+$20.00", page)  # groceries
        self.assertIn("−$25.00", page)  # entertainment dropped
        self.assertIn('href="/reports/compare"', page)  # tab in the Spending section
        swapped = self.get(self.alex, f"/reports/compare?a={before:%Y-%m}&b={last_month:%Y-%m}").data.decode()
        self.assertIn(f"{before:%B %Y} vs {last_month:%B %Y}", swapped)
        self.assertIn("−$25.00", swapped)
        current = self.get(self.alex, f"/reports/compare?a={first:%Y-%m}&b={last_month:%Y-%m}").data.decode()
        self.assertIn("isn't over yet", current)
        self.assertEqual(self.get(self.alex, "/reports/compare?a=nonsense").status_code, 200)

    def test_transaction_detail_page(self):
        account = self.account("Visa")
        for n, amount in ((40, "-30.00"), (20, "-50.00"), (3, "-40.00")):
            self.post(self.alex, account + "/entry", posted=D(n), memo=f"DOORDASH*TACOS {n}", amount=amount,
                      category="Dining")
        report = self.get(self.alex, "/reports?preset=all").data.decode()
        link = re.search(r'href="(/accounts/[a-f0-9]+/entry/[a-f0-9]+\?back=[^"]+)">DOORDASH\*TACOS 3<', report)
        self.assertIsNotNone(link, "report rows open the transaction")
        url = link.group(1).replace("&amp;", "&")
        page = self.get(self.alex, url).data.decode()
        self.assertIn("DOORDASH*TACOS 3", page)
        self.assertIn("$120.00", page)  # spent there in the last year
        self.assertIn("$40.00", page)  # typical purchase
        self.assertIn("DOORDASH*TACOS 40", page)  # other visits listed
        self.assertIn('href="/reports', page)  # back to the report
        entry_path = url.split("?")[0]
        response = self.post(self.alex, entry_path + "/category", category="Groceries", **{"from": "entry", "back": "/reports?preset=all"})
        self.assertIn(entry_path, response.headers["Location"])
        self.assertIn("back=", response.headers["Location"])
        self.assertRegex(self.get(self.alex, entry_path).data.decode(), r"<option[^>]*selected[^>]*>Groceries")
        response = self.post(self.alex, entry_path + "/category", category="Dining", **{"from": "entry", "back": "//evil.example"})
        self.assertNotIn("evil", response.headers["Location"])
        self.assertEqual(self.get(self.alex, account + "/entry/nope").status_code, 404)
        self.assertIn(entry_path, self.get(self.alex, "/").data.decode())  # Overview links too

    def test_simplefin_backfill_keeps_balance(self):
        remote = {"id": "ACT-1", "name": "Everyday Checking", "org": "Wells Fargo", "currency": "USD",
                  "balance": 100000, "balance_date": D(0),
                  "transactions": [("t1", D(10), "SAFEWAY #12", -5000), ("t2", D(3), "PAYROLL", 25000)]}
        with mock.patch.object(simplefin, "claim", return_value="https://u:p@bridge.example/simplefin"), \
                mock.patch.object(simplefin, "fetch", return_value=([remote], [])):
            self.post(self.alex, "/connections", token="dG9rZW4=")
            page = self.get(self.alex, "/connections").data
            connection = re.search(rb'/connections/([a-f0-9]+)/link', page).group(1).decode()
            self.post(self.alex, f"/connections/{connection}/link", form="links-3", **{
                "account-ACT-1": "new", "kind-ACT-1": "Checking", "owner-ACT-1": "0", "history": "30"})
        self.assertIn(b"Get older history", self.get(self.alex, "/connections").data)
        # The bank actually has two months more than the first link pulled.
        remote["transactions"] = [("t0", D(60), "OLD RENT", -80000), ("tx", D(45), "OLD PAYROLL", 30000),
                                  *remote["transactions"]]
        with mock.patch.object(simplefin, "fetch", return_value=([remote], [])) as fetch:
            self.post(self.alex, f"/connections/{connection}/backfill")
            self.assertLessEqual(fetch.call_args.args[1], TODAY - timedelta(days=365))
        page = self.get(self.alex, "/connections").data.decode()
        self.assertIn("Everyday Checking: 2 from", page)
        dashboard = self.get(self.alex, "/").data.decode()
        self.assertIn("$1,000.00", dashboard)  # today's balance unchanged
        account_id = re.search(r'/accounts/([a-f0-9-]+)"', dashboard).group(1)
        page = self.get(self.alex, f"/accounts/{account_id}").data.decode()
        self.assertIn("OLD RENT", page)
        self.assertIn("OLD PAYROLL", page)
        self.assertIn("History extended", self.get(self.alex, "/activity").data.decode())
        with mock.patch.object(simplefin, "fetch", return_value=([remote], [])):
            self.post(self.alex, f"/connections/{connection}/backfill")
        page = self.get(self.alex, "/connections").data.decode()
        self.assertIn("Nothing older was available", page)
        self.assertIn("already go back to " + (TODAY - timedelta(days=60)).strftime("%b %-d, %Y"), page)
        self.assertEqual(simplefin.WINDOW_DAYS, 45)

    def test_balance_change_without_transactions_is_flagged(self):
        remote = {"id": "ACT-1", "name": "Rewards Card", "org": "Example Bank", "currency": "USD",
                  "balance": -5000, "balance_date": D(12), "transactions": [("t1", D(20), "BOOKSTORE", -5000)]}
        with mock.patch.object(simplefin, "claim", return_value="https://u:p@bridge.example/simplefin"), \
                mock.patch.object(simplefin, "fetch", return_value=([remote], [])):
            self.post(self.alex, "/connections", token="dG9rZW4=")
            page = self.get(self.alex, "/connections").data
            connection = re.search(rb'/connections/([a-f0-9]+)/link', page).group(1).decode()
            self.post(self.alex, f"/connections/{connection}/link", form="links-3", **{
                "account-ACT-1": "new", "kind-ACT-1": "Credit card", "owner-ACT-1": "0", "history": "90"})
            remote.update(balance_date=D(5))
            self.post(self.alex, f"/connections/{connection}/sync")
        # An unused card: the same balance every day, so nothing to flag.
        self.assertNotIn("Transactions may be missing", self.get(self.alex, "/inbox").data.decode())

        # The balance moved with no transactions to explain it: flagged, with a link to SimpleFIN.
        remote.update(balance=-12500, balance_date=D(1))
        with mock.patch.object(simplefin, "fetch", return_value=([remote], [])):
            output = self.runner.invoke(args=["sync"]).output
        self.assertIn(f"Rewards Card (Example Bank): balance changed since {D(20)}", output)
        inbox = self.get(self.alex, "/inbox").data.decode()
        self.assertIn("Transactions may be missing", inbox)
        self.assertIn(f"newest transaction {D(20)} · balance -$50.00 → -$125.00 since {D(1)}", inbox)
        self.assertIn('href="https://bridge.example/"', inbox)
        self.assertIn("but no transactions came through", self.get(self.alex, "/connections").data.decode())

        # SimpleFIN reports a problem with the bank: it shows in the Inbox, not only on the connections page.
        with mock.patch.object(simplefin, "fetch", return_value=([remote], ["Example Bank: the bank sign-in needs attention"])):
            self.post(self.alex, f"/connections/{connection}/sync")
        inbox = self.get(self.alex, "/inbox").data.decode()
        self.assertIn("Bank sync needs attention", inbox)
        self.assertIn("Example Bank: the bank sign-in needs attention", inbox)

    def test_simplefin_connect_link_and_sync(self):
        remote = {"id": "ACT-1", "name": "Everyday Checking", "org": "Wells Fargo", "currency": "USD",
                  "balance": 100000, "balance_date": D(0),
                  "transactions": [("t1", D(10), "SAFEWAY #12", -5000), ("t2", D(3), "PAYROLL", 25000)]}
        with mock.patch.object(simplefin, "claim", return_value="https://u:p@bridge.example/simplefin"), \
                mock.patch.object(simplefin, "fetch", return_value=([remote], [])):
            self.post(self.alex, "/connections", token="dG9rZW4=")
            page = self.get(self.alex, "/connections").data
            self.assertIn(b"Everyday Checking", page)
            connection = re.search(rb'/connections/([a-f0-9]+)/link', page).group(1).decode()
            self.post(self.alex, f"/connections/{connection}/link", form="links-3", **{
                "account-ACT-1": "new", "kind-ACT-1": "Checking", "owner-ACT-1": "0", "history": "90"})
            self.post(self.alex, f"/connections/{connection}/sync")
            page = self.get(self.alex, "/connections").data
            self.assertIn(b"Ledger matches", page)
            self.assertIn(b"0 new transactions", page)
            dashboard = self.get(self.alex, "/").data
            self.assertIn(b"$1,000.00", dashboard)
            self.assertIn(b"Synced", dashboard)
            self.assertIn(b"SAFEWAY", dashboard)
            self.assertNotIn(b"available at bank", dashboard)  # nothing pending and no available figure
            self.cli("sync")

        # The bank reports a pending paycheck and charge: shown, but never counted.
        remote.update(available=128000, pending=[("q1", None, "ACME PAYROLL PENDING", 30000),
                                                 ("q2", D(0), "TRADER JOE S PENDING", -2000)])
        with mock.patch.object(simplefin, "fetch", return_value=([remote], [])):
            self.post(self.alex, f"/connections/{connection}/sync")
        dashboard = self.get(self.alex, "/").data.decode()
        self.assertIn("$1,000.00", dashboard)
        self.assertIn("$1,280.00 available at bank", dashboard)
        self.assertIn("$1,280.00 available at bank", self.get(self.alex, "/accounts").data.decode())
        account_id = re.search(r'/accounts/([a-f0-9-]+)"', dashboard).group(1)
        page = self.get(self.alex, f"/accounts/{account_id}").data.decode()
        self.assertIn("Pending at the bank", page)
        self.assertIn("Bank shows $1,280.00 available, including pending", page)
        self.assertIn("ACME PAYROLL PENDING", page)
        self.assertIn("$280.00", page)  # pending total
        self.assertIn("SimpleFIN last got this list from the bank on", page)
        self.assertNotIn("about once a day", page)  # fresh: no warning

        # SimpleFIN's data is a day old: say so, since the bank may have posted items since.
        from datetime import datetime as dt, timezone as tz
        remote.update(refreshed=(dt.now(tz.utc) - timedelta(hours=22)).isoformat())
        with mock.patch.object(simplefin, "fetch", return_value=([remote], [])):
            self.cli("sync")
        self.assertIn("about once a day", self.get(self.alex, f"/accounts/{account_id}").data.decode())
        self.assertNotIn("Bank data is out of date", self.get(self.alex, "/inbox").data.decode())  # within a day

        # SimpleFIN missed its daily refresh: the Inbox and the sync log say to refresh it there.
        remote.update(refreshed=(dt.now(tz.utc) - timedelta(hours=40)).isoformat())
        with mock.patch.object(simplefin, "fetch", return_value=([remote], [])):
            output = self.runner.invoke(args=["sync"]).output
        self.assertIn("Wells Fargo: SimpleFIN data is 40 hours old", output)
        inbox = self.get(self.alex, "/inbox").data.decode()
        self.assertIn("Bank data is out of date", inbox)
        self.assertIn("40 hours ago · Everyday Checking", inbox)
        del remote["refreshed"]
        self.assertNotIn("PENDING", self.get(self.alex, f"/reports?start={D(30)}&end={D(0)}").data.decode())

        # Once they post (or drop), the pending list is replaced on the next sync.
        remote.update(available=100000, pending=[])
        with mock.patch.object(simplefin, "fetch", return_value=([remote], [])):
            self.cli("sync")
        page = self.get(self.alex, f"/accounts/{account_id}").data.decode()
        self.assertNotIn("Pending at the bank", page)
        self.assertNotIn("available at bank", self.get(self.alex, "/").data.decode())

        # Disconnecting forgets what the bank last said.
        remote.update(available=128000, pending=[("q3", D(0), "LATE CHARGE", -500)])
        with mock.patch.object(simplefin, "fetch", return_value=([remote], [])):
            self.cli("sync")
        self.assertIn("Pending at the bank", self.get(self.alex, f"/accounts/{account_id}").data.decode())
        self.post(self.alex, f"/connections/{connection}/delete")
        page = self.get(self.alex, f"/accounts/{account_id}").data.decode()
        self.assertNotIn("Pending at the bank", page)
        self.assertNotIn("Bank shows", page)

    def test_credit_card_shows_available_credit(self):
        remote = {"id": "CARD-1", "name": "Reflect Visa", "org": "Wells Fargo", "currency": "USD",
                  "balance": -320068, "available": -1279900, "balance_date": D(0),
                  "transactions": [("c1", D(5), "SHELL OIL", -320068)],
                  "pending": [("p1", D(0), "NETFLIX.COM", -1549)]}
        with mock.patch.object(simplefin, "claim", return_value="https://u:p@bridge.example/simplefin"), \
                mock.patch.object(simplefin, "fetch", return_value=([remote], [])):
            self.post(self.alex, "/connections", token="dG9rZW4=")
            connection = re.search(rb'/connections/([a-f0-9]+)/link', self.get(self.alex, "/connections").data).group(1).decode()
            self.post(self.alex, f"/connections/{connection}/link", form="links-3", **{
                "account-CARD-1": "new", "kind-CARD-1": "Credit card", "owner-CARD-1": "0", "history": "90"})
        accounts = self.get(self.alex, "/accounts").data.decode()
        self.assertIn("$12,799.00 credit available · 1 pending", accounts)
        self.assertNotIn("available at bank", accounts)
        account_id = re.search(r'/accounts/([a-f0-9-]+)"', accounts).group(1)
        page = self.get(self.alex, f"/accounts/{account_id}").data.decode()
        self.assertIn("$12,799.00 credit available", page)
        self.assertNotIn("Bank shows", page)
        self.assertIn("NETFLIX.COM", page)

    def test_card_picture_and_face(self):
        remote = {"id": "VISA-1", "name": "WELLS FARGO REFLECT VISA CARD ...4821 (4821)", "org": "Wells Fargo",
                  "currency": "USD", "balance": -1000, "balance_date": D(0), "transactions": []}
        with mock.patch.object(simplefin, "claim", return_value="https://u:p@bridge.example/simplefin"), \
                mock.patch.object(simplefin, "fetch", return_value=([remote], [])):
            self.post(self.alex, "/connections", token="dG9rZW4=")
            connection = re.search(rb'/connections/([a-f0-9]+)/link', self.get(self.alex, "/connections").data).group(1).decode()
            self.post(self.alex, f"/connections/{connection}/link", form="links-3", **{
                "account-VISA-1": "new", "kind-VISA-1": "Credit card", "owner-VISA-1": "1", "name-VISA-1": "Reflect",
                "history": "90"})
        cards = self.get(self.alex, "/credit-cards").data.decode()
        account_id = re.search(r'/accounts/([a-f0-9-]+)"', cards).group(1)
        # Without a picture: a card face with the last 4 digits and the network found in the bank's name.
        self.assertIn("•••• 4821", cards)
        self.assertIn('class="face-network net-visa"', cards)
        self.assertRegex(self.get(self.alex, "/accounts").data.decode(), r'class="card-art[^"]* mini"')
        page = f"/accounts/{account_id}"
        self.post(self.alex, page + "/card", action="face", color="maroon", network="Mastercard", last4="9876")
        cards = self.get(self.alex, "/credit-cards").data.decode()
        self.assertIn("art-maroon", cards)
        self.assertIn("net-mastercard", cards)
        self.assertIn("•••• 9876", cards)
        self.post(self.alex, page + "/card", action="face", color="neon", network="Visa", last4="12")
        self.assertIn("Choose a color", self.get(self.alex, page).data.decode())

        # A picture replaces the face; PNG transparency is kept.
        image = io.BytesIO()
        Image.new("RGBA", (1200, 760), (10, 80, 40, 0)).save(image, "PNG")
        self.post(self.alex, page + "/card", action="picture", file=(io.BytesIO(image.getvalue()), "cabelas.png"))
        cards = self.get(self.alex, "/credit-cards").data.decode()
        self.assertIn(f'src="/accounts/{account_id}/card.img', cards)
        served = self.get(self.alex, f"/accounts/{account_id}/card.img")
        self.assertEqual((served.mimetype, Image.open(io.BytesIO(served.data)).size), ("image/png", (900, 570)))
        self.post(self.alex, page + "/card", action="picture", file=(io.BytesIO(b"not an image"), "x.png"))
        self.assertIn("JPEG, PNG, HEIC or WebP", self.get(self.alex, page).data.decode())
        self.post(self.alex, page + "/card", action="remove-picture")
        self.assertEqual(self.get(self.alex, f"/accounts/{account_id}/card.img").status_code, 404)
        self.assertIn("art-maroon", self.get(self.alex, "/credit-cards").data.decode())

        # Only credit cards have a card look.
        self.post(self.alex, "/accounts", name="Checking", institution="Wells Fargo", kind="Checking", owner="0",
                  opening="0", opened=D(10))
        checking = re.search(r'/accounts/([a-f0-9-]+)">Checking', self.get(self.alex, "/accounts").data.decode()).group(1)
        self.post(self.alex, f"/accounts/{checking}/card", action="face", color="red", network="", last4="")
        self.assertIn("for credit card accounts", self.get(self.alex, f"/accounts/{checking}").data.decode())

    def test_card_without_bank_credit_uses_entered_limit(self):
        # Synchrony reports available credit as 0.00, meaning "not reported".
        remote = {"id": "SYF-1", "name": "CARECREDIT / SYNCHRONY BANK (0000)", "org": "Synchrony - Credit Cards",
                  "currency": "USD", "balance": -37836, "available": 0, "balance_date": D(0),
                  "transactions": [("s1", D(5), "DENTIST", -37836)],
                  "pending": [("p1", D(0), "PHARMACY", -1000)]}
        with mock.patch.object(simplefin, "claim", return_value="https://u:p@bridge.example/simplefin"), \
                mock.patch.object(simplefin, "fetch", return_value=([remote], [])):
            self.post(self.alex, "/connections", token="dG9rZW4=")
            connection = re.search(rb'/connections/([a-f0-9]+)/link', self.get(self.alex, "/connections").data).group(1).decode()
            self.post(self.alex, f"/connections/{connection}/link", form="links-3", **{
                "account-SYF-1": "new", "kind-SYF-1": "Credit card", "owner-SYF-1": "1", "history": "90"})
        accounts = self.get(self.alex, "/accounts").data.decode()
        self.assertNotIn("$0.00 credit available", accounts)
        self.assertIn("1 pending", accounts)
        account_id = re.search(r'/accounts/([a-f0-9-]+)"', accounts).group(1)
        page = self.get(self.alex, f"/accounts/{account_id}").data.decode()
        self.assertIn("Add the credit limit", page)
        self.post(self.alex, f"/accounts/{account_id}/edit", name="CareCredit", owner="1", kind="Credit card",
                  credit_limit="2,500.00")
        page = self.get(self.alex, f"/accounts/{account_id}").data.decode()
        # 2,500.00 limit - 378.36 owed - 10.00 pending
        self.assertIn("$2,111.64 credit available of $2,500.00", page)
        self.assertIn('value="2500.00"', page)
        self.assertIn("$2,111.64 credit available · 1 pending", self.get(self.alex, "/accounts").data.decode())
        # The Credit cards page totals the cards and flags ones without a limit.
        self.post(self.alex, "/accounts", name="Store card", institution="Other", kind="Credit card", owner="2",
                  opening="-100.00", opened=D(40))
        cards = self.get(self.alex, "/credit-cards").data.decode()
        self.assertIn("$478.36", cards)  # owed on both cards
        self.assertIn("15% of the limit used", cards)  # 378.36 of 2,500.00
        self.assertIn("$2,111.64 available of $2,500.00", cards)
        self.assertIn("1 card doesn’t report a credit limit", cards)
        self.assertIn("Store card", cards)
        self.assertNotIn("Store card", self.get(self.alex, "/credit-cards?view=mine").data.decode())
        self.post(self.alex, f"/accounts/{account_id}/edit", name="CareCredit", owner="1", kind="Credit card",
                  credit_limit="")
        self.assertIn("Add the credit limit", self.get(self.alex, f"/accounts/{account_id}").data.decode())

    def test_linked_accounts_keep_owner_and_type_and_duplicates_can_be_removed(self):
        card = lambda org: {"id": f"PRIME-{org}", "name": "Prime Store Card (5517)", "org": org, "currency": "USD",
                            "balance": 0, "balance_date": D(0), "transactions": []}
        checking = {"id": "CHK", "name": "Everyday Checking", "org": "Wells Fargo", "currency": "USD",
                    "balance": 50000, "balance_date": D(0), "transactions": [("t1", D(3), "SAFEWAY", -1000)]}
        remotes = [card("Amazon Store Card"), card("Synchrony"), checking]
        with mock.patch.object(simplefin, "claim", return_value="https://u:p@bridge.example/simplefin"), \
                mock.patch.object(simplefin, "fetch", return_value=(remotes, [])):
            self.post(self.alex, "/connections", token="dG9rZW4=")
            page = self.get(self.alex, "/connections").data.decode()
            connection = re.search(r'/connections/([a-f0-9]+)/link', page).group(1)
            # A $0 card is recognised as a card from its name, not guessed as checking.
            self.assertRegex(page, r'name="kind-PRIME-Synchrony"[^>]*>(?:<option[^>]*>[^<]*</option>)*?<option selected>Credit card')
            link = lambda **extra: self.post(self.alex, f"/connections/{connection}/link", form="links-3", history="90", **extra)
            link(**{"account-PRIME-Amazon Store Card": "new", "kind-PRIME-Amazon Store Card": "Credit card",
                    "owner-PRIME-Amazon Store Card": "1",
                    "account-PRIME-Synchrony": "new", "kind-PRIME-Synchrony": "Checking", "owner-PRIME-Synchrony": "0",
                    "account-CHK": "new", "kind-CHK": "Checking", "owner-CHK": "0", "name-CHK": "Everyday Checking"})
            by_remote = {r["remote"]: r["id"] for r in
                         self.app_rows("SELECT a.id, l.remote FROM account a JOIN bank_link l ON l.account=a.id")}
            page = self.get(self.alex, "/connections").data.decode()
            self.assertIn("Also linked through another institution", page)
            self.assertIn('name="form" value="links-3"', page)
            # A save from an outdated copy of the page (no form marker) changes nothing.
            self.post(self.alex, f"/connections/{connection}/link", history="90", **{
                "account-CHK": by_remote["CHK"], "kind-CHK": "Credit card", "owner-CHK": "2"})
            self.assertIn("This page was out of date", self.get(self.alex, "/connections").data.decode())
            self.assertEqual(self.app_rows("SELECT kind FROM account WHERE id=?", (by_remote["CHK"],)), [{"kind": "Checking"}])
            # Changing owner and type of an already linked account is saved, and shown afterwards.
            link(**{"account-PRIME-Amazon Store Card": by_remote["PRIME-Amazon Store Card"],
                    "kind-PRIME-Amazon Store Card": "Credit card", "owner-PRIME-Amazon Store Card": "2",
                    "name-PRIME-Amazon Store Card": "Amazon card",
                    "account-PRIME-Synchrony": "", "kind-PRIME-Synchrony": "Checking", "owner-PRIME-Synchrony": "0",
                    "account-CHK": by_remote["CHK"], "kind-CHK": "Savings", "owner-CHK": "1"})
            rows = {r["id"]: r for r in self.app_rows("SELECT id, name, kind, owner FROM account")}
            self.assertEqual((rows[by_remote["PRIME-Amazon Store Card"]]["owner"]), 2)
            self.assertEqual((rows[by_remote["PRIME-Amazon Store Card"]]["name"]), "Amazon card")
            self.assertEqual((rows[by_remote["CHK"]]["name"]), "Everyday Checking")  # blank name keeps the old one
            self.assertEqual((rows[by_remote["CHK"]]["kind"], rows[by_remote["CHK"]]["owner"]), ("Savings", 1))
            page = self.get(self.alex, "/connections").data.decode()
            self.assertNotIn("Also linked through another institution", page)
            self.assertRegex(page, r'name="owner-CHK"[^>]*>(?:<option[^>]*>[^<]*</option>)*?<option value="1" selected>')

        # The unlinked, empty duplicate can be removed; an account with transactions can't.
        duplicate, used = by_remote["PRIME-Synchrony"], by_remote["CHK"]
        self.assertIn("Delete account", self.get(self.alex, f"/accounts/{duplicate}").data.decode())
        self.assertNotIn("Delete account", self.get(self.alex, f"/accounts/{used}").data.decode())
        self.post(self.alex, f"/accounts/{used}/remove")
        self.assertEqual(len(self.app_rows("SELECT id FROM account WHERE id=?", (used,))), 1)
        self.post(self.alex, f"/accounts/{duplicate}/remove")
        self.assertEqual(self.app_rows("SELECT id FROM account WHERE id=?", (duplicate,)), [])
        self.assertIn("Account deleted", self.get(self.alex, "/activity").data.decode())
        self.assertIn("Amazon card", self.get(self.alex, "/accounts").data.decode())  # the real one stays

        # The unlinked copy was removed on SimpleFIN: it drops off the Banks page on the next sync. An empty
        # answer (an outage) forgets nothing, and linked accounts are never dropped.
        links = lambda: {r["remote"] for r in self.app_rows("SELECT remote FROM bank_link")}
        with mock.patch.object(simplefin, "fetch", return_value=([], [])):
            self.cli("sync")
        self.assertIn("PRIME-Synchrony", links())
        with mock.patch.object(simplefin, "fetch", return_value=([checking], [])):
            self.cli("sync")
        self.assertEqual(links(), {"PRIME-Amazon Store Card", "CHK"})

    def test_statement_pdf_upload_review_and_record(self):
        self.post(self.alex, "/accounts", name="Store card", institution="Other", kind="Credit card", owner="1",
                  opening="0.00", opened=D(40))
        account_id = re.search(r'/accounts/([a-f0-9-]+)"', self.get(self.alex, "/accounts").data.decode()).group(1)
        page = f"/accounts/{account_id}"
        self.post(self.alex, page + "/entry", posted=D(10), memo="DENTIST", amount="-100.00", category="Health")
        closing = (TODAY - timedelta(days=2)).strftime("%m/%d/%Y")
        pdf = statement_pdf([f"Statement Closing Date {closing}", "New Balance $100.00", "Credit Limit $1,000.00"])

        # Real PDFs are binary; a 900 KB one used to be refused as too large.
        binary = statement_pdf(["Statement Closing Date 11/04/2026", "New Balance $1.00"], binary=os.urandom(900_000))
        self.post(self.alex, page + "/statement/upload", file=(io.BytesIO(binary), "real.pdf"))
        html = self.get(self.alex, page).data.decode()
        self.assertNotIn("too large", html)
        self.assertIn("Check the statement you uploaded", html)
        # Statements may be far larger than receipt photos (the app reads only the first pages).
        big = statement_pdf(["Statement Closing Date 11/04/2026", "New Balance $1.00"]) + b"\n%" + b"x" * 20_000_000
        self.assertEqual(self.post(self.alex, page + "/statement/upload", file=(io.BytesIO(big), "big.pdf")).status_code, 302)
        self.assertIn("Check the statement you uploaded", self.get(self.alex, page).data.decode())
        too_big = big + b"x" * 31_000_000
        response = self.post(self.alex, page + "/statement/upload", file=(io.BytesIO(too_big), "huge.pdf"))
        self.assertEqual(response.status_code, 302)
        self.assertIn("too large to upload (the limit is 50 MB)", self.get(self.alex, page).data.decode())
        # Other uploads keep the smaller limit.
        response = self.post(self.alex, page + "/import", file=(io.BytesIO(b"x" * 16_000_000), "big.csv"))
        self.assertEqual(response.status_code, 302)
        self.assertIn("the limit is 15 MB", self.get(self.alex, page).data.decode())

        self.post(self.alex, page + "/statement/upload", file=(io.BytesIO(b"hello"), "notes.txt"))
        self.assertIn("Upload the statement as a PDF", self.get(self.alex, page).data.decode())

        self.post(self.alex, page + "/statement/upload", file=(io.BytesIO(pdf), "nov.pdf"))
        html = self.get(self.alex, page).data.decode()
        self.assertIn("Check the statement you uploaded", html)
        self.assertIn(f'value="{D(2)}"', html)
        self.assertIn('value="100.00"', html)
        self.assertIn('value="1000.00"', html)
        file_id = re.search(r'/statements/([a-f0-9]+)/record', html).group(1)
        self.assertEqual(self.get(self.alex, f"/statements/{file_id}/pdf").data[:5], b"%PDF-")
        # Nothing is recorded until it's checked.
        self.assertEqual(self.app_rows("SELECT * FROM statement WHERE account=?", (account_id,)), [])

        # A statement from before the account's records begin is refused.
        self.post(self.alex, f"/statements/{file_id}/record", ending=D(60), closing="100.00")
        self.assertIn("nothing to compare it with", self.get(self.alex, page).data.decode())

        self.post(self.alex, f"/statements/{file_id}/record", ending=D(2), closing="100.00",
                  credit_limit="1000.00", save_limit="1")
        html = self.get(self.alex, page).data.decode()
        self.assertIn("matches the ledger", html)
        self.assertEqual(self.app_rows("SELECT observed FROM statement WHERE account=?", (account_id,)),
                         [{"observed": -10000}])  # owed on a card is negative in the ledger
        self.assertIn("$900.00 credit available of $1,000.00", html)
        self.assertIn(f"/statements/{file_id}/pdf", html)  # kept with the statement
        self.assertIn("Read statement", html)  # ready for the next one

        # A recorded statement can be removed; its PDF stays listed.
        self.post(self.alex, f"/accounts/{account_id}/statements/{D(2)}/remove")
        self.assertEqual(self.app_rows("SELECT * FROM statement WHERE account=?", (account_id,)), [])
        html = self.get(self.alex, page).data.decode()
        self.assertIn("Statement PDFs", html)
        self.assertIn("kept for reference, not compared", html)

        # A statement from before the account's records begin is kept without comparing, with its limit.
        old = statement_pdf(["New Balance: $38.09", "New Balance as of 01/16/2026 $38.09",
                             "31 Day Billing Cycle from 12/17/2025 to 01/16/2026", "Credit Limit $6,000"])
        self.post(self.alex, page + "/statement/upload", file=(io.BytesIO(old), "AmazonStatement.pdf"))
        html = self.get(self.alex, page).data.decode()
        self.assertIn("before this account's records in the app begin", html)
        self.assertIn("Keep the PDF without comparing", html)
        old_id = re.search(r'/statements/([a-f0-9]+)/record', html).group(1)
        self.post(self.alex, f"/statements/{old_id}/record", ending="2026-01-16", closing="38.09",
                  credit_limit="6000.00", save_limit="1", keep_only="1")
        self.assertEqual(self.app_rows("SELECT * FROM statement WHERE account=?", (account_id,)), [])
        self.assertEqual(self.app_rows("SELECT amount FROM credit_limit WHERE account=?", (account_id,)),
                         [{"amount": 600000}])
        html = self.get(self.alex, page).data.decode()
        self.assertIn("2026-01-16", html)
        self.assertIn("AmazonStatement.pdf", html)
        # A kept PDF can be deleted.
        self.post(self.alex, f"/statements/{old_id}/delete")
        self.assertNotIn(f"/statements/{old_id}/pdf", self.get(self.alex, page).data.decode())

        # A second upload can be discarded.
        self.post(self.alex, page + "/statement/upload", file=(io.BytesIO(statement_pdf(["Hello"])), "scan.pdf"))
        html = self.get(self.alex, page).data.decode()
        self.assertIn("Fill in the blanks", html)
        second = re.search(r'/statements/([a-f0-9]+)/discard', html).group(1)
        self.post(self.alex, f"/statements/{second}/discard")
        self.assertEqual(len(self.app_rows("SELECT id FROM statement_file WHERE account=?", (account_id,))), 1)


def months_ago(n, day_of_month):
    year, month = divmod(TODAY.year * 12 + TODAY.month - 1 - n, 12)
    return date(year, month + 1, day_of_month).isoformat()



class BalanceForecastMathTest(unittest.TestCase):
    def test_finds_paychecks_bills_and_ignores_one_offs(self):
        today = date(2026, 12, 12)
        e = lambda d, memo, amount: dict(posted=d, memo=memo, amount=amount)
        entries = [
            # Paid every other Friday.
            *[e((date(2026, 9, 4) + timedelta(days=14 * i)).isoformat(), "ACME PAYROLL", 250000) for i in range(8)],
            # Card autopay around the 20th, a different amount each month.
            e("2026-09-20", "CITI AUTOPAY", -41000), e("2026-10-20", "CITI AUTOPAY", -52000), e("2026-11-20", "CITI AUTOPAY", -38000),
            # A side job paid on the 1st and 15th.
            *[e(f"2026-{m:02d}-{d:02d}", "GUSTO PAY", 60000) for m in (9, 10, 11) for d in (1, 15)], e("2026-12-01", "GUSTO PAY", 60000),
            # One-off purchases and a schedule that stopped in September.
            e("2026-11-03", "BEST BUY", -89900), e("2026-12-02", "BEST BUY", -1500),
            e("2026-07-05", "OLD GYM", -4000), e("2026-08-05", "OLD GYM", -4000), e("2026-09-05", "OLD GYM", -4000),
        ]
        flows = {f["name"]: f for f in recurring_flows(entries, today)}
        self.assertEqual(set(flows), {"Acme Payroll", "Citi Autopay", "Gusto Pay"})
        self.assertEqual(flows["Acme Payroll"]["cadence"], "Every 2 weeks")
        self.assertEqual(flows["Acme Payroll"]["next"], "2026-12-25")
        self.assertEqual(flows["Citi Autopay"]["amount"], -41000)  # median of the last three
        self.assertEqual(flows["Citi Autopay"]["next"], "2026-12-20")
        self.assertEqual(flows["Gusto Pay"]["cadence"], "Twice a month")
        self.assertEqual(flows["Gusto Pay"]["next"], "2026-12-15")
        self.assertEqual(step_flow(date(2026, 12, 15), flows["Gusto Pay"]["step"]), date(2027, 1, 1))
        self.assertEqual(step_flow(date(2027, 1, 31), ("months", 1, 31)), date(2027, 2, 28))

    def test_projection_finds_the_low_point(self):
        today = date(2026, 12, 12)
        events = [dict(day="2026-12-15", amount=-90000, name="Rent"), dict(day="2026-12-18", amount=250000, name="Pay"),
                  dict(day="2026-12-18", amount=-20000, name="Phone"), dict(day="2027-03-01", amount=-1, name="Later")]
        result = project_balance(50000, events, today, 30, floor=10000)
        self.assertEqual([s["name"] for s in result["steps"]], ["Rent", "Pay", "Phone"])  # pay first on the same day
        self.assertEqual((result["low"], result["low_day"]), (-40000, "2026-12-15"))
        self.assertEqual((result["below"], result["below_amount"]), ("2026-12-15", -40000))
        self.assertEqual(result["end"], 190000)
        self.assertEqual(len(result["series"]), 31)
        self.assertIsNone(project_balance(50000, events[1:2], today, 30)["below"])


class RecurringTest(unittest.TestCase):
    def entries(self):
        rows = []
        for n in range(5, -1, -1):
            when = TODAY - timedelta(days=30 * n + 2)
            rows.append(dict(posted=when.isoformat(), memo=f"NETFLIX.COM {n}", amount=-1549 if n else -1799,
                             category="Subscriptions", account="a"))
            rows.append(dict(posted=(when - timedelta(days=5)).isoformat(), memo="PG&E WEB ONLINE",
                             amount=-(9000 + n * 1700), category="Utilities", account="a"))
        for w in range(20):
            rows.append(dict(posted=(TODAY - timedelta(days=7 * w + 2)).isoformat(), memo="SAFEWAY 1201",
                             amount=-(3000 + (w % 4) * 2500), category="Groceries", account="a"))
        for n in range(10, 6, -1):
            rows.append(dict(posted=months_ago(n, 20), memo="OLD GYM", amount=-4500, category="Health", account="a"))
        return rows

    def test_detects_subscriptions_increases_and_cancellations(self):
        found = {r["name"]: r for r in detect_recurring(self.entries(), TODAY)}
        self.assertNotIn("Safeway", found)  # weekly groceries vary too much to be a bill
        netflix = found["Netflix.Com"]
        self.assertEqual((netflix["cadence"], netflix["typical"], netflix["active"]), ("Monthly", 1549, True))
        self.assertEqual(netflix["increase"], (1549, 1799))
        self.assertTrue(found["Pg&E"]["active"])
        self.assertIsNone(found["Pg&E"]["increase"])  # utilities vary; no price-increase alert
        self.assertFalse(found["Old Gym"]["active"])

    def test_a_skipped_month_still_counts(self):
        days = [-158, -127, -61, -37, -5]  # one month paid early with two months' worth, as phone plans do
        rows = [dict(posted=(TODAY + timedelta(days=d)).isoformat(), memo="RECURRING PAYMENT XFINITY",
                     amount=-3000 if d == -61 else -1500, category="Utilities", account="a") for d in days]
        found = {r["name"]: r for r in detect_recurring(rows, TODAY)}
        self.assertEqual(found["Xfinity"]["cadence"], "Monthly")
        self.assertEqual(found["Xfinity"]["typical"], 1500)

    def test_bill_covers_needs_the_name_too(self):
        bill = dict(account="a", name="Irs Tax", amount=15200)
        self.assertFalse(bill_covers(bill, "a", "Comcast-Xfinity Cable", 15000))
        self.assertTrue(bill_covers(bill, "a", "Irs Tax Payment", 15000))
        self.assertFalse(bill_covers(bill, "b", "Irs Tax", 15200))  # another account
        self.assertFalse(bill_covers(dict(bill, name="Xfinity Cable"), "a", "Xfinity Mobile", 1500))  # same company, other amount
        self.assertTrue(bill_covers(dict(account="a", name="Rent", amount=150000, payees={"Parkside Apts"}),
                                    "a", "Parkside Apts", 150000))
        self.assertFalse(bill_covers(dict(bill, name="T-Mobile"), "a", "Xfinity Mobile", 15200))  # "mobile" alone isn't a name

    def test_budget_status(self):
        first, last = date(2026, 3, 1), date(2026, 3, 31)
        self.assertEqual(budget_status(20000, 50000, date(2026, 3, 10), first, last)["status"], "ok")
        self.assertTrue(budget_status(30000, 50000, date(2026, 3, 10), first, last)["ahead"])
        self.assertEqual(budget_status(45000, 50000, date(2026, 3, 30), first, last)["status"], "close")
        over = budget_status(60000, 50000, date(2026, 3, 30), first, last)
        self.assertEqual((over["status"], over["left"]), ("over", -10000))


class PlanningBase(HouseholdCase):
    def setUp(self):
        super().setUp()
        self.enroll(self.alex, "alex")
        self.post(self.alex, "/accounts", name="Card", owner="0", kind="Credit card",
                  institution="Citi", opened=months_ago(8, 1), opening="0")
        page = self.get(self.alex, "/accounts").data
        self.card = re.search(rb'href="(/accounts/[a-f0-9]+)">Card', page).group(1).decode()

    def importing(self, lines):
        payload = ("Date,Description,Amount,ID\n" + "".join(
            f"{d},{memo},{amount},{i}-{d}\n" for i, (d, memo, amount) in enumerate(lines))).encode()
        self.upload(self.alex, self.card + "/import", payload, reference="ID")



class SplitTest(PlanningBase):
    """One purchase split across categories counts each part in its own category everywhere."""

    def entry(self, memo):
        return self.app_rows("SELECT id FROM entry WHERE memo=?", (memo,))[0]["id"]

    def test_split_counts_each_part_in_its_category(self):
        today = TODAY.isoformat()
        self.importing([(today, "COSTCO WHSE 123", "-160.00"), (today, "TRADER JOES 5", "-30.00")])
        costco = self.entry("COSTCO WHSE 123")
        self.post(self.alex, f"{self.card}/entry/{self.entry('TRADER JOES 5')}/category", category="Groceries")
        page = self.get(self.alex, f"{self.card}/entry/{costco}").data.decode()
        self.assertIn("Split this transaction", page)

        # $120 groceries, and the blank line takes the $40 that's left.
        self.post(self.alex, f"{self.card}/entry/{costco}/split", category0="Groceries", amount0="120",
                  category1="Shopping", amount1="", note1="Paper towels", **{"from": "entry"})
        parts = self.app_rows("SELECT category, amount, note FROM entry_split WHERE entry=? ORDER BY part", (costco,))
        self.assertEqual([tuple(r.values()) for r in parts], [("Groceries", -12000, ""), ("Shopping", -4000, "Paper towels")])
        self.assertEqual(self.app_rows("SELECT category FROM entry WHERE id=?", (costco,))[0]["category"], "Groceries")
        page = self.get(self.alex, f"{self.card}/entry/{costco}").data.decode()
        self.assertIn("split into 2 parts", page)
        self.assertIn("Undo the split", page)

        # Reports, CSV and budgets all see the parts.
        report = self.get(self.alex, f"/reports?start={today}&end={today}&group=category").data.decode()
        self.assertIn("Split · part 2 of 2 · Paper towels", report)
        csv = self.get(self.alex, f"/reports?start={today}&end={today}&format=csv").data.decode()
        self.assertIn("Shopping", csv)
        self.assertIn("-40.00", csv)
        self.post(self.alex, "/budgets", category="Groceries", amount="500")
        self.post(self.alex, "/budgets", category="Shopping", amount="100")
        budgets = self.get(self.alex, "/budgets").data.decode()
        self.assertIn("$150.00", budgets)  # groceries: 120 + 30
        self.assertIn("$40.00", budgets)   # shopping: the split part only
        self.assertNotIn("$160.00", budgets)

        # The single category menu won't quietly undo a split.
        self.post(self.alex, f"{self.card}/entry/{costco}/category", category="Dining")
        self.assertEqual(self.app_rows("SELECT category FROM entry WHERE id=?", (costco,))[0]["category"], "Groceries")

        # Undo puts the whole amount back in one category.
        self.post(self.alex, f"{self.card}/entry/{costco}/split", action="undo", **{"from": "entry"})
        self.assertEqual(self.app_rows("SELECT COUNT(*) AS n FROM entry_split")[0]["n"], 0)
        self.assertIn("Split this transaction", self.get(self.alex, f"{self.card}/entry/{costco}").data.decode())
        actions = [r["action"] for r in self.app_rows("SELECT action FROM audit")]
        self.assertIn("Split saved", actions)
        self.assertIn("Split removed", actions)

    def test_split_must_add_up(self):
        self.importing([(TODAY.isoformat(), "TARGET 99", "-100.00"), (TODAY.isoformat(), "REFUND STORE", "25.00")])
        target = self.entry("TARGET 99")
        url = f"{self.card}/entry/{target}/split"

        def refused(message, **fields):
            response = self.post(self.alex, url, **{"from": "entry"}, **fields)
            self.assertEqual(response.status_code, 302)
            self.assertIn(message, self.get(self.alex, response.location).data.decode())
            self.assertEqual(self.app_rows("SELECT COUNT(*) AS n FROM entry_split")[0]["n"], 0)

        refused("$10.00 still needs a category", category0="Groceries", amount0="60", category1="Shopping", amount1="30")
        refused("That&#39;s $5.00 too much", category0="Groceries", amount0="60", category1="Shopping", amount1="45")
        refused("A split needs at least two parts", category0="Groceries", amount0="")
        refused("Only one part can leave its amount blank", category0="Groceries", category1="Shopping", category2="Kids", amount2="5")
        refused("nothing is left for the blank one", category0="Groceries", amount0="100", category1="Shopping")
        refused("Choose a category for part 2", category0="Groceries", amount0="60", amount1="40")
        refused("Choose a category for part 1", category0="Uncategorized", amount0="60", category1="Shopping", amount1="40")
        # Three exact parts work, and a refund keeps its sign.
        self.post(self.alex, url, category0="Groceries", amount0="$50.25", category1="Kids", amount1="40",
                  category2="Pets", amount2="9.75", **{"from": "entry"})
        self.assertEqual(sum(r["amount"] for r in self.app_rows("SELECT amount FROM entry_split")), -10000)
        refund = self.entry("REFUND STORE")
        self.post(self.alex, f"{self.card}/entry/{refund}/split", category0="Groceries", amount0="20",
                  category1="Shopping", **{"from": "entry"})
        self.assertEqual(sorted(r["amount"] for r in self.app_rows("SELECT amount FROM entry_split WHERE entry=?", (refund,))),
                         [500, 2000])




class TagNoteTest(PlanningBase):
    def entry(self, memo):
        return self.app_rows("SELECT id FROM entry WHERE memo=?", (memo,))[0]["id"]

    def test_tags_and_notes(self):
        today = TODAY.isoformat()
        self.importing([(today, "HILTON MAUI", "-400.00"), (today, "MAUI SNORKEL CO", "-85.50"), (today, "SAFEWAY 7", "-60.00")])
        hotel, snorkel = self.entry("HILTON MAUI"), self.entry("MAUI SNORKEL CO")
        page = self.get(self.alex, f"{self.card}/entry/{hotel}").data.decode()
        self.assertIn("Tags and note", page)
        # New tags are made from the comma list; the same name in other capitals is the same tag.
        self.post(self.alex, f"{self.card}/entry/{hotel}/labels", new_tags="Beach trip 2026, Work-ish ",
                  note="Two nights, booked with points", **{"from": "entry"})
        tags = {r["name"]: r["id"] for r in self.app_rows("SELECT id, name FROM tag")}
        self.assertEqual(set(tags), {"Beach trip 2026", "Work-ish"})
        self.post(self.alex, f"{self.card}/entry/{snorkel}/labels", new_tags="beach TRIP 2026", **{"from": "entry"})
        self.assertEqual(len(self.app_rows("SELECT * FROM tag")), 2)
        page = self.get(self.alex, f"{self.card}/entry/{hotel}").data.decode()
        self.assertIn("#Beach trip 2026", page)
        self.assertIn("Two nights, booked with points", page)

        # Reports: filter by tag, search finds notes and tags, CSV has both.
        report = self.get(self.alex, f"/reports?preset=all&tag={tags['Beach trip 2026']}").data.decode()
        self.assertIn("$485.50", report)
        self.assertNotIn("SAFEWAY", report)
        printed = self.get(self.alex, f"/reports?preset=all&tag={tags['Beach trip 2026']}&format=print").data.decode()
        self.assertIn("tagged Beach trip 2026", printed)
        self.assertIn("HILTON MAUI", self.get(self.alex, "/reports?q=booked+with").data.decode())
        self.assertIn("MAUI SNORKEL", self.get(self.alex, "/reports?q=beach+trip").data.decode())
        csv = self.get(self.alex, f"/reports?preset=all&format=csv").data.decode()
        self.assertIn("\"Beach trip 2026, Work-ish\",\"Two nights, booked with points\"", csv)
        account = self.get(self.alex, self.card).data.decode()
        self.assertIn("#Work-ish", account)
        self.assertIn("SNORKEL", self.get(self.alex, f"{self.card}?q=beach").data.decode())

        # Untick a tag and clear the note.
        self.post(self.alex, f"{self.card}/entry/{hotel}/labels", tag=tags["Beach trip 2026"], note="", **{"from": "entry"})
        self.assertEqual([r["tag"] for r in self.app_rows("SELECT tag FROM entry_tag WHERE entry=?", (hotel,))], [tags["Beach trip 2026"]])
        self.assertEqual(self.app_rows("SELECT * FROM entry_note"), [])

        # Tags page: totals, rename, merge, delete.
        page = self.get(self.alex, "/tags").data.decode()
        self.assertIn("2 transactions · $485.50 spent", page)
        self.post(self.alex, f"/tags/{tags['Work-ish']}", name="Maui")
        self.assertIn("Maui", [r["name"] for r in self.app_rows("SELECT name FROM tag")])
        self.post(self.alex, f"/tags/{tags['Work-ish']}", name="beach trip 2026")  # merges
        self.assertEqual(len(self.app_rows("SELECT * FROM tag")), 1)
        self.post(self.alex, f"/tags/{tags['Beach trip 2026']}", action="delete")
        self.assertEqual(self.app_rows("SELECT * FROM tag"), [])
        self.assertEqual(self.app_rows("SELECT * FROM entry_tag"), [])
        self.assertEqual(len(self.app_rows("SELECT * FROM entry WHERE memo IN (?, ?)", ("HILTON MAUI", "MAUI SNORKEL CO"))), 2)
        actions = {r["action"] for r in self.app_rows("SELECT action FROM audit")}
        self.assertTrue({"Tags and note", "Tag renamed", "Tags merged", "Tag deleted"} <= actions)



class RolloverTest(PlanningBase):
    def write(self, query, params=()):
        if self.app.config.get("DATABASE_URL"):
            import psycopg
            with psycopg.connect(self.app.config["DATABASE_URL"]) as conn:
                conn.execute(query.replace("?", "%s"), params)
            return
        conn = sqlite3.connect(self.app.config["SQLITE_PATH"])
        with conn:
            conn.execute(query, params)
        conn.close()

    def test_leftover_and_overspending_carry_forward(self):
        self.importing([(months_ago(2, 5), "BISTRO ONE", "-150.00"), (months_ago(1, 5), "BISTRO ONE", "-260.00"),
                        (months_ago(3, 5), "BISTRO ONE", "-999.00"), (TODAY.replace(day=1).isoformat(), "BISTRO ONE", "-20.00")])
        self.write("UPDATE entry SET category='Dining' WHERE memo='BISTRO ONE'")
        self.post(self.alex, "/budgets", category="Dining", amount="200", rollover_shown="1", rollover="1")
        self.assertEqual(self.app_rows("SELECT since FROM budget_rollover")[0]["since"], TODAY.isoformat()[:7])
        page = self.get(self.alex, "/budgets").data.decode()
        self.assertIn("Rolls over", page)  # turned on this month: nothing carried yet
        self.assertIn("of $200.00", page)

        # Counting from two months ago: +$50 left, then $60 past it, so $10 comes off this month.
        self.write("UPDATE budget_rollover SET since=?", (months_ago(2, 1)[:7],))
        page = self.get(self.alex, "/budgets").data.decode()
        self.assertIn("less $10.00 that earlier months went past it", page)
        self.assertIn("of $190.00", page)  # the month before rollover ($999) doesn't count

        # Only the earlier month: $50 left carries in.
        self.write("UPDATE budget_rollover SET since=?", (months_ago(1, 1)[:7],))
        self.write("UPDATE entry SET amount=-18000 WHERE memo='BISTRO ONE' AND posted=?", (months_ago(1, 5),))
        page = self.get(self.alex, "/budgets").data.decode()
        self.assertIn("plus $20.00 left from earlier months", page)
        self.assertIn("of $220.00", page)

        # A suggested-budget card (no checkbox) leaves rollover alone; unticking turns it off.
        self.post(self.alex, "/budgets", category="Dining", amount="200")
        self.assertEqual(len(self.app_rows("SELECT * FROM budget_rollover")), 1)
        self.post(self.alex, "/budgets", category="Dining", amount="200", rollover_shown="1")
        self.assertEqual(self.app_rows("SELECT * FROM budget_rollover"), [])
        self.assertIn("of $200.00", self.get(self.alex, "/budgets").data.decode())
        self.post(self.alex, "/budgets", category="Dining", amount="200", rollover_shown="1", rollover="1")
        self.post(self.alex, "/budgets/delete", category="Dining")
        self.assertEqual(self.app_rows("SELECT * FROM budget_rollover"), [])

    def test_deep_overspending_shows_past_budget(self):
        self.importing([(months_ago(1, 5), "BISTRO ONE", "-700.00"), (TODAY.replace(day=1).isoformat(), "BISTRO ONE", "-20.00")])
        self.write("UPDATE entry SET category='Dining' WHERE memo='BISTRO ONE'")
        self.post(self.alex, "/budgets", category="Dining", amount="200", rollover_shown="1", rollover="1")
        self.write("UPDATE budget_rollover SET since=?", (months_ago(1, 1)[:7],))
        page = self.get(self.alex, "/budgets").data.decode()
        self.assertIn("$320.00 past budget", page)  # 200 - 500 carried = -300 available, 20 spent
        self.assertEqual(self.get(self.alex, "/").status_code, 200)


class PlanningTest(PlanningBase):
    def test_inbox_categorizes_and_remembers(self):
        self.importing([(D(3), "BLUE HERON 881", "-30.00"), (D(2), "BLUE HERON 881", "-41.00"),
                        (D(1), "ZZQ LLC", "-9.00")])
        inbox = self.get(self.alex, "/inbox").data
        self.assertIn(b"Transactions to categorize", inbox)
        self.assertIn(b"2 transactions", inbox)
        self.post(self.alex, "/inbox/categorize", memo="BLUE HERON 881", category="Gas & fuel", remember="1")
        inbox = self.get(self.alex, "/inbox").data
        self.assertIn(b"2 transactions set to Gas &amp; fuel", inbox)
        self.assertNotIn(b"BLUE HERON", inbox)
        self.importing([(D(0), "BLUE HERON 990", "-25.00")])
        self.assertRegex(self.get(self.alex, self.card).data.decode(), r'<option[^>]*\bselected\b[^>]*>Gas\ \&amp;\ fuel')

    def test_budgets_suggest_and_flag_overspending(self):
        self.importing([(months_ago(1, 5), "SAFEWAY 1", "-300.00"), (months_ago(2, 5), "SAFEWAY 2", "-240.00"),
                        (months_ago(3, 5), "SAFEWAY 3", "-270.00"), (D(0), "SAFEWAY 4", "-120.00")])
        page = self.get(self.alex, "/budgets").data
        self.assertIn(b"Suggested budgets", page)
        self.assertIn(b"$270.00", page)  # three-month average
        self.post(self.alex, "/budgets", category="Groceries", amount="100")
        page = self.get(self.alex, "/budgets").data
        self.assertIn(b"$20.00 past budget", page)
        self.assertIn(b"Budgets to keep an eye on", self.get(self.alex, "/inbox").data)
        self.assertIn(b"Over", self.get(self.alex, "/").data)
        self.post(self.alex, "/budgets/delete", category="Groceries")
        self.assertNotIn(b"past budget", self.get(self.alex, "/budgets").data)

    def test_recurring_tracked_as_bill(self):
        self.importing([(D(30 * n + 2), "SPOTIFY USA", "-11.99") for n in range(3, -1, -1)])
        self.assertIn(b"Spotify Usa", self.get(self.alex, "/recurring").data)
        self.assertIn(b"Recurring charges found", self.get(self.alex, "/inbox").data)
        self.post(self.alex, "/recurring/track", key="spotify usa")
        self.assertIn(b"Spotify Usa", self.get(self.alex, "/bills").data)
        self.assertIn(b"Tracked as bill", self.get(self.alex, "/recurring").data)
        self.assertNotIn(b"Recurring charges found", self.get(self.alex, "/inbox").data)

    def test_bill_with_a_similar_amount_does_not_hide_a_charge(self):
        self.importing([(D(30 * n + 2), "COMCAST CABLE SVCS", "-150.00") for n in range(3, -1, -1)]
                       + [(D(40), "IRS USATAXPYMT", "-152.00")])
        self.post(self.alex, "/bills", account=self.card.split("/")[-1], name="IRS tax", due=D(-5),
                  cadence="Monthly", amount="152")
        self.assertIn(b"Recurring charges found", self.get(self.alex, "/inbox").data)
        self.assertNotIn(b"Tracked as bill", self.get(self.alex, "/recurring").data)
        self.post(self.alex, "/bills", account=self.card.split("/")[-1], name="Cable", due=D(-5),
                  cadence="Monthly", amount="150")
        self.assertIn(b"Tracked as bill", self.get(self.alex, "/recurring").data)

    def test_bill_marked_paid_when_payment_arrives(self):
        self.post(self.alex, "/bills", account=self.card.split("/")[-1], name="Gym", due=D(2),
                  cadence="Monthly", amount="45")
        self.assertIn(b"Bills due this week", self.get(self.alex, "/inbox").data)
        self.importing([(D(1), "CITY GYM", "-45.00")])
        self.assertNotIn(f"Due {D(2)}".encode(), self.get(self.alex, "/bills").data)
        self.assertNotIn(b"Bills due this week", self.get(self.alex, "/inbox").data)
        self.assertIn(b"Bill paid", self.get(self.alex, "/activity").data)

    def test_other_payee_of_the_same_amount_is_not_the_bill(self):
        self.importing([(D(35), "HULU 8001", "-12.00")])
        self.post(self.alex, "/bills", account=self.card.split("/")[-1], name="Hulu", due=D(2),
                  cadence="Monthly", amount="12.00")
        self.importing([(D(1), "PAYPAL *MICROSOFT", "-12.00")])
        self.assertIn(f"Due {D(2)}".encode(), self.get(self.alex, "/bills").data)
        self.importing([(D(0), "HULU 8001", "-12.00")])
        self.assertNotIn(f"Due {D(2)}".encode(), self.get(self.alex, "/bills").data)

class SubscriptionTest(PlanningBase):
    def test_cancel_check(self):
        charges = [("2026-01-05", 1549), ("2026-02-05", 1549), ("2026-03-05", 1549)]
        self.assertEqual(cancel_check("2026-03-10", "Monthly", charges, date(2026, 3, 20))["state"], "watching")
        self.assertEqual(cancel_check("2026-03-10", "Monthly", charges, date(2026, 4, 20)),
                         dict(state="confirmed", date="2026-04-05"))
        charged = cancel_check("2026-03-01", "Monthly", charges, date(2026, 3, 20))
        self.assertEqual((charged["state"], charged["date"], charged["amount"]), ("charged", "2026-03-05", 1549))
        self.assertEqual(cancel_check("2026-03-10", "Monthly", [], date(2026, 4, 20))["state"], "unknown")
        self.assertEqual(sub_upcoming("2025-01-31", "Yearly", date(2026, 12, 8)), date(2027, 1, 31))
        self.assertEqual(sub_upcoming("2026-10-31", "Monthly", date(2026, 12, 8)), date(2026, 12, 31))

    def test_add_from_charges_cancel_and_confirm(self):
        self.importing([(D(30 * n + 2), "SPOTIFY USA", "-11.99") for n in range(3, -1, -1)])
        page = self.get(self.alex, "/recurring").data
        self.assertIn(b"Add as subscription", page)
        self.post(self.alex, "/subscriptions", key="spotify usa", next="recurring")
        self.assertIn(b"Subscription</a>", self.get(self.alex, "/recurring").data)
        page = self.get(self.alex, "/subscriptions").data.decode()
        self.assertIn("Spotify Usa", page)
        self.assertIn("$11.99", page)
        self.assertIn("$143.88", page)  # a year
        # Adding it twice is refused.
        self.post(self.alex, "/subscriptions", key="spotify usa")
        self.assertIn("already on your subscriptions list", self.get(self.alex, "/subscriptions").data.decode())
        sub_id = re.search(r'/subscriptions/([a-f0-9]{32})/status', page).group(1)
        self.post(self.alex, f"/subscriptions/{sub_id}/status", status="cancelled", cancelled_on=D(1))
        page = self.get(self.alex, "/subscriptions").data.decode()
        self.assertIn("Cut by cancelling", page)
        self.assertIn("Watching for charges until", page)
        # A charge after the cancel date is flagged in the inbox.
        self.importing([(D(0), "SPOTIFY USA", "-11.99")])
        inbox = self.get(self.alex, "/inbox").data.decode()
        self.assertIn("Subscriptions coming up", inbox)
        self.assertIn("after you cancelled", inbox)
        self.assertNotIn("Cut by cancelling", self.get(self.alex, "/subscriptions").data.decode())
        self.assertIn(b"Subscription cancelled", self.get(self.alex, "/activity").data)

    def test_confirmed_after_the_next_charge_never_comes(self):
        self.importing([(D(30 * n + 50), "HULU 877", "-17.99") for n in range(3, -1, -1)])
        self.post(self.alex, "/subscriptions", key="hulu")
        page = self.get(self.alex, "/subscriptions").data.decode()
        sub_id = re.search(r'/subscriptions/([a-f0-9]{32})/status', page).group(1)
        self.post(self.alex, f"/subscriptions/{sub_id}/status", status="cancelled", cancelled_on=D(45))
        page = self.get(self.alex, "/subscriptions").data.decode()
        self.assertIn("Confirmed: no charge since", page)
        self.assertIn("$215.88", page)  # saved a year

    def test_manual_trial_and_renewal_reminders(self):
        self.post(self.alex, "/subscriptions", name="Paramount Plus", amount="7.99", cadence="Monthly", owner="1",
                  status="review", trial_ends=(TODAY + timedelta(days=3)).isoformat(), cancel_url="https://example.com/cancel")
        self.post(self.alex, "/subscriptions", name="Costco", amount="65", cadence="Yearly", owner="0",
                  status="keep", renews=(TODAY + timedelta(days=10)).isoformat())
        self.post(self.alex, "/subscriptions", name="Bad link", amount="1", cadence="Monthly", owner="0",
                  cancel_url="javascript:alert(1)")
        page = self.get(self.alex, "/subscriptions").data.decode()
        self.assertIn("must start with https://", page)
        self.assertNotIn("Bad link</strong>", page)
        self.assertIn("Thinking about it", page)
        self.assertIn('href="https://example.com/cancel"', page)
        inbox = self.get(self.alex, "/inbox").data.decode()
        self.assertIn("Free trial ends", inbox)
        self.assertIn("Renews", inbox)
        key = re.search(r'name="key" value="([a-f0-9]{32}:renewal:[0-9-]+)"', inbox).group(1)
        self.post(self.alex, "/inbox/dismiss", kind="subscription", key=key)
        inbox = self.get(self.alex, "/inbox").data.decode()
        self.assertNotIn("Renews", inbox)
        self.assertIn("Free trial ends", inbox)
        # Editing keeps it and records a review.
        sub_id = re.search(r'/subscriptions/([a-f0-9]{32})"', page).group(1)
        self.post(self.alex, f"/subscriptions/{sub_id}", name="Paramount+", amount="8.99", cadence="Monthly", owner="1",
                  status="cancel")
        page = self.get(self.alex, "/subscriptions").data.decode()
        self.assertIn("Paramount+", page)
        self.assertIn("Plan to cancel", page)
        self.post(self.alex, f"/subscriptions/{sub_id}/delete")
        self.assertNotIn("Paramount+</strong>", self.get(self.alex, "/subscriptions").data.decode())

    def test_review_nudge_after_six_months(self):
        self.post(self.alex, "/subscriptions", name="Gym app", amount="9.99", cadence="Monthly", owner="0")
        self.assertNotIn("quick look", self.get(self.alex, "/inbox").data.decode())
        if self.app.config.get("DATABASE_URL"):
            import psycopg
            with psycopg.connect(self.app.config["DATABASE_URL"]) as conn:
                conn.execute("UPDATE subscription SET reviewed=%s", (D(200),))
        else:
            with sqlite3.connect(self.app.config["SQLITE_PATH"]) as conn:
                conn.execute("UPDATE subscription SET reviewed=?", (D(200),))
        self.assertIn("quick look at your subscriptions", self.get(self.alex, "/inbox").data.decode())
        self.post(self.alex, "/subscriptions/reviewed", next="inbox")
        self.assertNotIn("quick look", self.get(self.alex, "/inbox").data.decode())


class ExpenseReportTest(PlanningBase):
    def test_category_drilldown_shows_all_time(self):
        self.importing([(months_ago(6, 4), "HILTON CHICAGO", "-410.00"), (D(1), "MARRIOTT DENVER", "-220.00"),
                        (D(1), "SAFEWAY 9", "-50.00")])
        page = self.get(self.alex, "/").data
        self.assertIn(b'href="/reports?category=Travel&amp;preset=all"', page)
        page = self.get(self.alex, "/reports?category=Travel&preset=all").data
        self.assertIn(b'class="category-title"', page)
        self.assertIn(b"HILTON CHICAGO", page)
        self.assertIn(b"MARRIOTT DENVER", page)
        self.assertNotIn(b"SAFEWAY 9", page)

    def test_trip_report_receipts_export_and_reimbursement(self):
        trip_start, trip_end = D(5), D(2)
        self.importing([(D(4), "UNITED AIRLINES", "-389.00"), (D(4), "HILTON CHICAGO", "-612.40"),
                        (D(3), "SAFEWAY 9", "-48.00"), (D(8), "STARBUCKS", "-6.00")])
        response = self.post(self.alex, "/expenses", name="Chicago client visit", starts=trip_start,
                             ends=trip_end, purpose="Acme quarterly review")
        report = response.location
        page = self.get(self.alex, report).data.decode()
        self.assertIn("Charges during the trip", page)
        self.assertNotIn("STARBUCKS", page)  # outside the trip dates
        self.assertRegex(page, r'value="(entry:[a-f0-9]+)" id="i\d+" checked aria-label="Include UNITED AIRLINES"')
        self.assertRegex(page, r'value="entry:[a-f0-9]+" id="i\d+"  aria-label="Include SAFEWAY 9"')
        items = re.findall(r'value="(entry:[a-f0-9]+)" id="i\d+" checked', page)
        with self.alex.session_transaction(base_url="https://localhost") as state:
            token = state["csrf"]
        self.alex.post(report + "/add", base_url="https://localhost", data={"csrf": token, "item": items})
        # Snap a cash taxi receipt while on the trip.
        result = dict(is_receipt=True, payment=None, items=[], text="", tax=None, merchant="Yellow Cab",
                      purchased=D(3), total=4200, category="Transport")
        with mock.patch.object(receipt_ocr, "read_receipt", return_value=(result, "Claude", None)):
            self.alex.post("/receipts", base_url="https://localhost", data={
                "csrf": token, "owner": "1", "report": report.rsplit("/", 1)[1], "file": (io.BytesIO(jpeg()), "cab.jpg")})
        page = self.get(self.alex, report).data
        self.assertIn(b"$1,043.40", page)  # 389 + 612.40 + 42
        self.assertIn(b"Yellow Cab", page)
        csv = self.get(self.alex, report + "/export").data.decode()
        self.assertIn("UNITED AIRLINES", csv)
        self.assertIn("Yellow Cab,Transport,Cash / not yet in a bank,42.00,yes", csv)
        self.assertNotIn("SAFEWAY", csv)
        printable = self.get(self.alex, report + "/print").data
        self.assertIn(b"Acme quarterly review", printable)
        self.assertIn(b"Print or save as PDF", printable)
        spending = f"/reports?start={D(10)}&end={D(0)}"
        self.assertIn(b"$1,097.40", self.get(self.alex, spending).data)  # includes trip, safeway, coffee, cab
        self.post(self.alex, report + "/status", status="reimbursed")
        self.assertIn(b"$54.00", self.get(self.alex, spending).data)  # only the personal charges remain
        self.assertIn(b"Reimbursed", self.get(self.alex, "/expenses").data)


class CashFlowTest(PlanningBase):
    def test_ratio_math(self):
        self.assertEqual(flow_ratio(100000, 70000)["status"], "healthy")
        self.assertAlmostEqual(flow_ratio(100000, 70000)["savings_rate"], 0.3)
        self.assertEqual(flow_ratio(100000, 95000)["status"], "tight")
        self.assertEqual(flow_ratio(100000, 120000)["status"], "negative")
        self.assertIsNone(flow_ratio(0, 5000)["ratio"])

    def test_cashflow_page(self):
        first = TODAY.replace(day=1)
        self.importing([(first.isoformat(), "ACME CORP PAYROLL", "5000.00"),
                        (first.isoformat(), "SAFEWAY 1", "-2500.00"),
                        (first.isoformat(), "PAYMENT THANK YOU", "900.00"),   # transfer: ignored
                        (first.isoformat(), "VENMO CASHOUT", "250.00")])      # uncategorized deposit
        page = self.get(self.alex, "/cashflow?preset=month").data
        self.assertIn(b"Money in vs money out", page)
        self.assertIn(b"$5,000.00", page)
        self.assertIn(b"$2,500.00", page)
        self.assertIn(b"50%", page)  # savings rate
        self.assertIn(b"kept 50\xc2\xa2 of every $1", page)
        self.assertIn(b"1 deposit ($250.00) is uncategorized", page)
        self.assertIn(b"Healthy", page)
        self.assertIn(b"Money in vs money out", self.get(self.alex, "/").data)

    def test_month_end_pay_counts_toward_the_next_month(self):
        self.assertEqual([pay_ahead_date(d) for d in ("2026-11-30", "2026-11-26", "2026-11-25", "2026-12-31", "2027-02-24", "2026-12-15")],
                         ["2026-12-01", "2026-12-01", None, "2027-01-01", "2027-03-01", None])
        first = TODAY.replace(day=1)
        last = first - timedelta(days=1)  # the last day of last month
        older = last.replace(day=1) - timedelta(days=1)
        self.importing([((older - timedelta(days=40)).isoformat(), "SAFEWAY 0", "-10.00"),
                        (older.isoformat(), "ACME CORP PAYROLL", "2100.00"), (last.replace(day=14).isoformat(), "ACME CORP PAYROLL", "2200.00"),
                        (last.isoformat(), "ACME CORP PAYROLL", "2400.00"), (last.isoformat(), "ZENITH LABS PAYROLL", "900.00"),
                        (first.isoformat(), "SAFEWAY 1", "-500.00")])
        read = lambda path: self.get(self.alex, path).data.decode()
        self.assertIn("$5,500.00", read("/cashflow?preset=last-month"))  # both, plus Zenith
        self.assertIn("$0.00 in · $500.00 spent", read("/"))
        page = read("/cashflow")
        offered = re.findall(r'name="pay" value="([^"]+)"', page)
        self.assertEqual(len(offered), 2)
        acme = next(v for v in offered if "zenith" not in v.casefold())
        self.post(self.alex, "/cashflow/paychecks", pay=[acme, "made-up|Nobody"])
        self.assertEqual(len(self.app_rows("SELECT * FROM pay_ahead")), 1)
        self.assertIn("$5,200.00", read("/cashflow?preset=last-month"))  # 2,100 + 2,200 + Zenith's 900
        home = read("/")
        self.assertIn("$2,400.00 in · $500.00 spent", home)
        self.assertIn(f"Includes $2,400.00 paid {last:%B} {last.day}", home)
        self.assertIn("$1,900.00", home)  # kept so far
        self.assertIn("$2,400.00", read(f"/reports/compare?a={first:%Y-%m}&b={last:%Y-%m}"))
        # The transaction and anything by date stay as they were.
        self.assertIn(last.isoformat(), {r["posted"] for r in self.app_rows("SELECT posted FROM entry WHERE amount=240000")})
        self.assertIn("$5,500.00", read(f"/reports?start={last.replace(day=1)}&end={last}"))
        self.post(self.alex, "/cashflow/paychecks")
        self.assertIn("$0.00 in · $500.00 spent", read("/"))


class SavingsMathTest(unittest.TestCase):
    def test_plan_and_allocation(self):
        plan = savings_plan(800000, 250000, 300000, buffer_pct=5, cut_pct=10)
        self.assertEqual(plan["variable"], 270000)
        self.assertEqual(plan["buffer"], 40000)
        self.assertEqual(plan["safe"], 240000)
        self.assertEqual(savings_plan(300000, 250000, 100000)["safe"], 0)
        goals = goal_progress([
            dict(id="a", name="Emergency", target=1000000, target_date=None, account="s", saved=0, priority=1, created="1"),
            dict(id="b", name="Trip", target=300000, target_date="2027-06-15", account="s", saved=0, priority=2, created="2"),
            dict(id="c", name="Car", target=600000, target_date="2027-12-15", account=None, saved=120000, priority=3, created="3"),
        ], {"s": 1100000}, date(2026, 12, 1))
        emergency, trip, car = goals
        self.assertTrue(emergency["done"])
        self.assertEqual((trip["progress"], trip["left"], trip["months"], trip["monthly"]), (100000, 200000, 7, 28572))
        self.assertEqual((car["progress"], car["months"], car["monthly"]), (120000, 13, 36924))
        split, left = allocate(goals, 50000)
        self.assertEqual([(a["name"], a["give"], a["short"]) for a in split], [("Trip", 28572, 0), ("Car", 21428, 15496)])
        self.assertEqual(left, 0)


class SavingsPageTest(PlanningBase):
    def test_savings_accounts_goals_and_plan(self):
        self.post(self.alex, "/accounts", name="Ally Savings", owner="0", kind="Savings",
                  institution="Other", opened=months_ago(8, 1), opening="5000")
        page = self.get(self.alex, "/accounts").data
        self.assertIn(b"Savings &amp; investments", page)
        savings_acct = re.search(rb'href="/accounts/([a-f0-9]+)">Ally Savings', page).group(1).decode()
        # Everyday spending only: grocery totals vary a lot and the power bill lands on uneven days, so neither
        # looks like a fixed bill however many months fall in the recurring-charge lookback (it depends on today).
        for n, grocery, power_day in ((3, "-700.00", 3), (2, "-900.00", 25), (1, "-1100.00", 3)):
            self.importing([(months_ago(n, 1), "ACME PAYROLL", "6000.00"), (months_ago(n, 2), "SAFEWAY 1", grocery),
                            (months_ago(n, power_day), "PG&E WEB", "-200.00")])
        page = self.get(self.alex, "/savings").data
        self.assertIn(b"Ally Savings", page)
        self.assertIn(b"$5,000.00", page)
        self.assertIn(b"Emergency fund guide", page)
        self.post(self.alex, "/savings", name="Vacation", target="3000", target_date=months_ago(-10, 1),
                  account="", saved="500", priority="1")
        self.assertIn(b"Vacation", self.get(self.alex, "/savings").data)
        plan = self.get(self.alex, "/savings/plan?months=3").data
        self.assertIn(b"How much can we save each month?", plan)
        self.assertIn(b"$6,000.00", plan)  # average income
        self.assertIn(b"Putting it toward your goals", plan)
        self.assertIn(b"Vacation", plan)
        trimmed = self.get(self.alex, "/savings/plan?months=3&cut=10&buffer=0").data
        self.assertIn(b"trimmed 10%", trimmed)
        self.assertIn(b"$5,010.00", trimmed)  # 6000 - (1100 * 0.9)

        # Each person: their own accounts plus half of joint ones (the card above is joint).
        self.post(self.alex, "/accounts", name="Sam Checking", owner="2", kind="Checking",
                  institution="Other", opened=months_ago(8, 1), opening="0")
        sam = self.app_rows("SELECT id FROM account WHERE name='Sam Checking'")[0]["id"]
        for n in (3, 2, 1):
            self.post(self.alex, f"/accounts/{sam}/entry", posted=months_ago(n, 5), memo="SAM PAYROLL",
                      amount="2000.00", category="Income")
        plan = self.get(self.alex, "/savings/plan?months=3").data.decode()
        self.assertIn("$8,000.00", plan)
        self.assertIn("Each of us", plan)
        self.assertIn("See Alex's plan", plan)
        alex = self.get(self.alex, "/savings/plan?months=3&who=1").data.decode()
        self.assertIn("How much can Alex save each month?", alex)
        self.assertIn("$3,000.00", alex)  # half the joint income
        self.assertIn("plus half of anything in joint accounts", alex)
        self.assertNotIn("Each of us", alex)
        sam_plan = self.get(self.alex, "/savings/plan?months=3&who=2").data.decode()
        self.assertIn("$5,000.00", sam_plan)  # 2000 own + 3000 joint
        self.assertIn('name="who" value="2"', sam_plan)  # recalculating keeps the person

        # Ways to save: flexible categories with what cutting back would add.
        self.importing([(months_ago(n, 9), "DD *DOORDASH CHIPO", "-300.00") for n in (3, 2, 1)])
        plan = self.get(self.alex, "/savings/plan?months=3").data.decode()
        self.assertIn("Ways to save", plan)
        self.assertIn("Mostly DoorDash ($300.00)", plan)
        self.assertIn("+$150.00", plan)  # half as much
        self.assertIn("$3,600.00 a year", plan)  # stopping
        before = re.search(r'Available to save</strong></span><strong class="amount[^"]*">([^<]+)<', plan).group(1)
        # Choices are saved; from the combined view they apply to each person's own share.
        response = self.post(self.alex, "/savings/plan/trims", months="3", trim=["Dining:50", "Shopping:0"])
        self.assertEqual(response.location, "/savings/plan?months=3#ways")
        cut = self.get(self.alex, "/savings/plan?months=3").data.decode()
        after = re.search(r'Available to save</strong></span><strong class="amount[^"]*">([^<]+)<', cut).group(1)
        money_value = lambda text: float(text.replace("$", "").replace(",", "").replace("−", "-"))
        self.assertAlmostEqual(money_value(after) - money_value(before), 150.0)
        self.assertIn("Cutting back", cut)
        self.assertIn('value="Dining:50" selected', cut)
        groceries_section = plan.split('id="ways"')[1].split("</section>")[0]
        self.assertNotIn("Groceries", groceries_section)  # essentials aren't offered
        self.assertEqual(sorted((r["who"], r["category"], r["pct"]) for r in self.app_rows("SELECT * FROM plan_trim")),
                         [(1, "Dining", 50), (2, "Dining", 50)])
        # One person changes their own; the combined view keeps both choices and adds them up.
        self.post(self.alex, "/savings/plan/trims", who="1", months="3", trim="Dining:100")
        mine = self.get(self.alex, "/savings/plan?months=3&who=1").data.decode()
        self.assertIn('value="Dining:100" selected', mine)
        both = self.get(self.alex, "/savings/plan?months=3").data.decode()
        self.assertIn('value="Dining:keep" selected', both)
        self.assertIn("saves $225.00/mo", both)  # half of $300 stopped, plus half of the other half of $300
        # Leaving "Each set their own" alone keeps both; clearing from the combined view clears both.
        self.post(self.alex, "/savings/plan/trims", months="3", trim="Dining:keep")
        self.assertEqual(len(self.app_rows("SELECT * FROM plan_trim")), 2)
        self.post(self.alex, "/savings/plan/trims", months="3", clear="1")
        self.assertEqual(self.app_rows("SELECT * FROM plan_trim"), [])


class CutBackProgressTest(PlanningBase):
    def write(self, query, params=()):
        if self.app.config.get("DATABASE_URL"):
            import psycopg
            with psycopg.connect(self.app.config["DATABASE_URL"]) as conn:
                conn.execute(query.replace("?", "%s"), params)
        else:
            with sqlite3.connect(self.app.config["SQLITE_PATH"]) as conn:
                conn.execute(query, params)

    def test_progress_states(self):
        self.assertEqual(trim_progress(50, 300, 150, 0, 0, 3)["status"], "early")
        met = trim_progress(100, 300, 150, 0, 0, 30)
        self.assertEqual((met["status"], met["kept"], met["percent"]), ("met", 200, 100))
        part = trim_progress(200, 300, 150, 0, 0, 30)
        self.assertEqual((part["status"], part["kept"], part["percent"]), ("partway", 100, 67))
        self.assertEqual(trim_progress(320, 300, 150, 0, 0, 30)["status"], "not_yet")
        self.assertEqual(trim_progress(0, 300, 0, 0, 0, 30)["percent"], 100)  # stopped completely

    def test_chosen_cut_back_shows_how_it_is_going(self):
        self.importing([(months_ago(n, 9), "DD *DOORDASH CHIPO", "-300.00") for n in (3, 2, 1)])
        self.post(self.alex, "/savings/plan/trims", months="3", trim="Dining:50")
        starts = self.app_rows("SELECT * FROM plan_trim_start")
        # The card is joint, so each person's own share of it is half.
        self.assertEqual(sorted((r["who"], r["category"], r["started"], r["baseline"]) for r in starts),
                         [(1, "Dining", TODAY.isoformat(), 15000), (2, "Dining", TODAY.isoformat(), 15000)])
        plan = self.get(self.alex, "/savings/plan?months=3").data.decode()
        self.assertIn("Just started", plan)
        # 30 days in, with $100 spent instead of about $295.66 at the old pace: on track, and the kept amount leads.
        self.write("UPDATE plan_trim_start SET started=?", (D(29),))
        self.importing([(D(10), "DD *DOORDASH CHIPO", "-100.00")])
        plan = self.get(self.alex, "/savings/plan?months=3").data.decode()
        self.assertIn("On track", plan)
        self.assertIn("$195.66 kept", plan)
        self.assertIn("Your cut-backs have kept about <strong>$195.66</strong>", plan)
        # Changing how much to cut keeps the start date; choosing no change ends the tracking.
        self.post(self.alex, "/savings/plan/trims", months="3", trim="Dining:100")
        self.assertEqual({r["started"] for r in self.app_rows("SELECT started FROM plan_trim_start")}, {D(29)})
        self.assertIn("Partway there", self.get(self.alex, "/savings/plan?months=3").data.decode())
        self.post(self.alex, "/savings/plan/trims", months="3", trim="Dining:0")
        self.assertEqual(self.app_rows("SELECT * FROM plan_trim_start"), [])

    def test_cut_backs_chosen_earlier_start_tracking(self):
        self.importing([(months_ago(n, 9), "DD *DOORDASH CHIPO", "-300.00") for n in (3, 2, 1)])
        self.write("INSERT INTO plan_trim VALUES (?, ?, ?, ?)", (0, "Dining", 50, D(20) + "T12:00:00+00:00"))
        self.write("INSERT INTO plan_trim VALUES (?, ?, ?, ?)", (1, "Dining", 50, D(20) + "T12:00:00+00:00"))
        plan = self.get(self.alex, "/savings/plan?months=3&who=1").data.decode()
        self.assertIn("since " + D(20), plan)
        self.assertTrue(self.app_rows("SELECT * FROM plan_trim_start WHERE who=1"))


class SavingsChartTest(PlanningBase):
    def test_savings_trend_with_an_uneven_scale(self):
        # $15,000 puts the chart's scale step at a fraction; PostgreSQL sums come back as Decimal.
        self.post(self.alex, "/accounts", name="My Savings", owner="1", kind="Savings",
                  institution="Other", opened=months_ago(6, 1), opening="15000")
        for view in ("all", "mine"):
            response = self.get(self.alex, f"/savings?view={view}")
            self.assertEqual(response.status_code, 200)
            self.assertIn(b"$15,000.00", response.data)


class SavingsTipsTest(PlanningBase):
    def test_speedup_and_month_math(self):
        goal = dict(left=120000, monthly=10000)
        self.assertEqual(goal_speedup(goal, 20000), dict(months=4, before=12, sooner=8))
        self.assertEqual(goal_speedup(dict(left=120000, monthly=None), 30000), dict(months=4, before=None, sooner=None))
        self.assertIsNone(goal_speedup(dict(left=0, monthly=None), 30000))
        self.assertEqual(add_months(date(2026, 1, 31), 1), date(2026, 2, 28))

    def test_tips_point_repeat_spending_at_the_goal(self):
        self.importing([(D(20), "DOORDASH*TACOS", "-250.00"), (D(10), "DD *DOORDASH PIZZA", "-200.00"),
                        (D(5), "HILTON CHICAGO", "-900.00"), (D(4), "SAFEWAY 1", "-300.00")])
        for memo, category in (("DOORDASH*TACOS", "Dining"), ("DD *DOORDASH PIZZA", "Dining"),
                               ("HILTON CHICAGO", "Travel"), ("SAFEWAY 1", "Groceries")):
            entry = self.app_rows("SELECT id FROM entry WHERE memo=?", (memo,))[0]["id"]
            self.post(self.alex, f"{self.card}/entry/{entry}/category", category=category)
        page = self.get(self.alex, "/savings").data.decode()
        self.assertIn("at <strong>DoorDash</strong> in the last 30 days, over 2 purchases", page)
        self.assertNotIn("Hilton", page)  # a one-off, not a habit
        self.assertNotIn("Safeway", page)  # an essential
        self.assertIn("Set a goal", page)  # no goal yet
        self.post(self.alex, "/savings", name="Beach trip", target="1800", target_date=add_months(TODAY, 12).isoformat(),
                  account="", saved="0", priority="1")
        page = self.get(self.alex, "/savings").data.decode()
        self.assertIn("would reach <strong>Beach trip</strong>", page)
        self.assertIn("months sooner", page)

    def test_goal_wizard_steps(self):
        self.assertIn("What are you saving for?", self.get(self.alex, "/savings/new").data.decode())
        step2 = self.get(self.alex, "/savings/new?kind=vacation").data.decode()
        self.assertIn('value="Vacation"', step2)
        bad = self.get(self.alex, "/savings/new?kind=vacation&name=Trip&target=0&when=6&review=1").data.decode()
        self.assertIn("Enter how much you want to save.", bad)
        review = self.get(self.alex, "/savings/new?kind=vacation&name=Beach+trip&target=1200&when=6&review=1").data.decode()
        self.assertIn("$200.00 a month", review)  # six deposits, this month included
        last = add_months(TODAY.replace(day=1), 5)
        end = last.replace(day=calendar.monthrange(last.year, last.month)[1]).isoformat()
        self.assertIn(f'name="target_date" value="{end}"', review)
        self.post(self.alex, "/savings", name="Beach trip", target="1200.00", target_date=end, account="", saved="", priority="2")
        self.assertEqual(self.app_rows("SELECT name, target, target_date, priority FROM savings_goal"),
                         [dict(name="Beach trip", target=120000, target_date=end, priority=2)])


class PartialMonthTest(PlanningBase):
    def test_a_month_the_history_starts_partway_through_is_left_out(self):
        # The bank feed starts near the end of a month: that month's few days aren't a month of spending.
        self.importing([(months_ago(4, 27), "DD *DOORDASH ZZ", "-20.00")] +
                       [(months_ago(n, 5), "DD *DOORDASH ZZ", "-300.00") for n in (3, 2, 1)] +
                       [(months_ago(n, 2), "ACME PAYROLL", "3000.00") for n in (3, 2, 1)])
        plan = self.get(self.alex, "/savings/plan?months=6").data.decode()
        self.assertIn("Based on 3 full months", plan)
        self.assertIn("$300.00<span class=\"muted\"> /mo", plan)  # Dining averages over the full months only


class AdminBase(HouseholdCase):
    def next_code(self, username):
        return pyotp.TOTP(self.seeds[username]).at(int(time.time()) + 30)

    def unlock_admin(self, client, username):
        self.assertEqual(self.get(client, "/admin").location, "/admin/verify")
        self.assertEqual(self.post(client, "/admin/verify", code=self.next_code(username)).location, "/admin")


class UserAdminTest(AdminBase):
    def test_admin_creates_users_with_roles(self):
        self.enroll(self.alex, "alex")
        self.unlock_admin(self.alex, "alex")
        page = self.get(self.alex, "/admin").data
        self.assertIn(b'aria-current="true">People</a>', page)
        self.assertIn(b"Household member 1", page)
        created = self.post(self.alex, "/admin/users", name="Jordan", username="jordan", role="viewer", slot="").data
        temp = re.search(rb'<code class="secret">([^<]+)</code>', created).group(1).decode()
        self.assertIn(b"shown only once", created)

        jordan = self.app.test_client()
        self.get(jordan, "/login")
        self.assertEqual(self.post(jordan, "/login", username="jordan", password=temp).location, "/mfa")
        seed = re.search(rb"<code>([A-Z2-7]+)</code>", self.get(jordan, "/mfa").data).group(1).decode()
        self.post(jordan, "/mfa", code=pyotp.TOTP(seed).now())
        self.assertEqual(self.get(jordan, "/").location, "/account/settings")  # must choose a password first
        self.post(jordan, "/account/settings", action="password", current=temp,
                  new="jordans-own-passphrase", confirm="jordans-own-passphrase")
        page = self.get(jordan, "/").data
        self.assertIn(b"Hi, Jordan", page)
        self.assertNotIn(b"My accounts", page)  # not a household member
        self.assertNotIn(b'href="/admin"', page)
        self.assertEqual(self.post(jordan, "/accounts", name="X", owner="0", kind="Cash", institution="Other",
                                   opened=D(1), opening="0").status_code, 403)  # view only
        self.assertEqual(self.get(jordan, "/admin").status_code, 403)

        users = self.get(self.alex, "/admin").data.decode()
        jordan_id = re.search(r'/admin/users/([a-f0-9]+)/active', users.split("<strong>Jordan</strong>", 1)[1]).group(1)
        self.post(self.alex, f"/admin/users/{jordan_id}/active")
        self.assertEqual(self.get(jordan, "/").location, "/login")  # deactivation signs them out
        self.assertIn(b"User deactivated", self.get(self.alex, "/admin").data)

    def test_admin_guards(self):
        self.enroll(self.alex, "alex")
        self.unlock_admin(self.alex, "alex")
        users = self.get(self.alex, "/admin").data.decode()
        alex_id = re.search(r'/admin/users/([a-f0-9-]+)/edit', users).group(1)
        self.post(self.alex, f"/admin/users/{alex_id}/edit", name="Alex", role="viewer", slot="1")
        self.assertIn(b"can&#39;t change your own role", self.get(self.alex, "/admin").data)
        sam_id = re.findall(r'/admin/users/([a-f0-9-]+)/edit', users)[1]
        self.post(self.alex, f"/admin/users/{sam_id}/edit", name="Sam", role="member", slot="1")
        self.assertIn(b"already household member 1", self.get(self.alex, "/admin").data)
        self.post(self.alex, f"/admin/users/{sam_id}/edit", name="Sam", role="member", slot="2")
        self.post(self.alex, f"/admin/users/{alex_id}/active")
        self.assertIn(b"can&#39;t deactivate yourself", self.get(self.alex, "/admin").data)

    def test_existing_spouse_logins_are_migrated(self):
        if not self.app.config.get("SQLITE_PATH"):
            self.skipTest("SQLite only")
        db = sqlite3.connect(self.app.config["SQLITE_PATH"])
        db.execute("DELETE FROM app_user")
        db.execute("INSERT INTO spouse (slot, username, name, password) VALUES (1, 'old', 'Old Login', 'x')")
        db.commit()
        self.cli("init-db")
        self.cli("init-db")
        row = db.execute("SELECT username, role, slot FROM app_user").fetchall()
        self.assertEqual(row, [("old", "admin", 1)])


class LogoTest(unittest.TestCase):
    @staticmethod
    def picture(size=64, flat=False, fmt="PNG"):
        from PIL import Image, ImageDraw
        image = Image.new("RGB", (size, size), "white")
        if not flat:
            ImageDraw.Draw(image).ellipse((size // 8, size // 8, size * 7 // 8, size * 7 // 8), fill="#d33")
        out = io.BytesIO()
        image.save(out, fmt)
        return out.getvalue()

    def test_names_websites_and_pictures(self):
        self.assertEqual(logos.known_domain("COMCAST-XFINITY CABLE SVCS"), "xfinity.com")
        self.assertEqual(logos.known_domain("Paypal Microsoft"), "microsoft.com")
        self.assertEqual(logos.known_domain("T-Mobile Tmobile"), "t-mobile.com")
        self.assertIsNone(logos.known_domain("Spring Water District"))  # "ring" only as a word
        self.assertEqual(logos.known_domains("DISCOUNT TIRE / SYNCHRONY CAR CARE"), ["discounttire.com", "synchrony.com"])
        self.assertEqual(logos.clean_domain(" https://www.Example.com/pay?x=1 "), "example.com")
        for bad in ("10.0.0.1", "localhost", "a b", "", "http://"):
            self.assertIsNone(logos.clean_domain(bad))
        png = logos.to_png(self.picture())
        from PIL import Image
        self.assertEqual(Image.open(io.BytesIO(png)).size, (logos.SIZE, logos.SIZE))
        self.assertIsNotNone(logos.to_png(self.picture(48, fmt="ICO")))
        self.assertIsNone(logos.to_png(self.picture(flat=True)))  # blank
        self.assertIsNone(logos.to_png(self.picture(16)))  # too small to look good
        self.assertIsNone(logos.to_png(b"<svg></svg>"))

    def test_fetch_prefers_the_app_icon(self):
        page = (b'<link rel="icon" href="/small.png" sizes="32x32">'
                b'<link rel="apple-touch-icon" href="/touch.png" sizes="180x180">')
        asked = []

        def get(opener, url, accept):
            asked.append(url)
            if url == "https://example.com/":
                return page, url
            return (self.picture(180), url) if url.endswith("/touch.png") else (None, None)

        with mock.patch.object(logos, "_get", side_effect=get):
            self.assertIsNotNone(logos.fetch("example.com"))
        self.assertEqual(asked, ["https://example.com/", "https://example.com/touch.png"])
        with mock.patch.object(logos, "_get", return_value=(None, None)):
            self.assertIsNone(logos.fetch("example.com"))
        self.assertIsNone(logos.fetch("192.168.1.10"))


class EmailTest(AdminBase):
    def test_company_logos(self):
        self.enroll(self.alex, "alex")
        self.post(self.alex, "/accounts", name="Checking", institution="Wells Fargo", kind="Checking", owner="0",
                  opening="1000.00", opened=D(40))
        account = re.search(r'/accounts/([a-f0-9-]+)"', self.get(self.alex, "/accounts").data.decode()).group(1)
        self.post(self.alex, "/bills", account=account, name="Riverside Water", amount="40.00",
                  due=(TODAY + timedelta(days=1)).isoformat(), cadence="Monthly")
        page = self.get(self.alex, "/settings/logos").data.decode()
        self.assertIn("Riverside Water", page)
        self.assertIn("Not recognized", page)
        self.post(self.alex, "/settings/logos", name="Riverside Water", domain="not a site")
        self.assertIn("look like a website", self.get(self.alex, "/settings/logos").data.decode())
        self.logo_fetch.return_value = LogoTest.picture()
        self.post(self.alex, "/settings/logos", name="Riverside Water", domain="https://www.riverside-water.example.org/")
        self.logo_fetch.assert_called_with("riverside-water.example.org")
        page = self.get(self.alex, "/settings/logos").data.decode()
        self.assertIn("Logo from riverside-water.example.org", page)
        self.assertEqual(self.get(self.alex, "/logos/riverside-water.example.org.png").mimetype, "image/png")
        self.assertEqual(self.get(self.alex, "/logos/nothing.example.png").status_code, 404)
        self.assertIn("Company logo website set", self.get(self.alex, "/activity").data.decode())

        # The reminder email attaches the logo instead of loading it from the web.
        self.unlock_admin(self.alex, "alex")
        self.post(self.alex, "/admin/email", host="smtp.example.com", port="587", security="starttls",
                  sender="finance@example.com", username="finance@example.com", password="app-pass-123456")
        self.post(self.alex, "/account/settings", action="email", email="alex@example.com", reminders="1")
        with mock.patch.object(mailer, "send") as send:
            self.assertEqual(self.cli_output("notify", "--no-weekly"), "alex@example.com: 1 reminder(s)")
            html, pictures = send.call_args.kwargs["html"], send.call_args.kwargs["pictures"]
            self.assertEqual([cid for cid, _ in pictures], ["logo1"])
            self.assertIn('src="cid:logo1"', html)
            self.assertNotIn("https://riverside", html)

        # Clearing the website goes back to the letter.
        self.post(self.alex, "/settings/logos", name="Riverside Water", domain="")
        self.assertIn("Not recognized", self.get(self.alex, "/settings/logos").data.decode())

        # A fee billed on a store card shows the card's bank, and so does the card itself.
        self.post(self.alex, "/accounts", name="Store Card", institution="Synchrony", kind="Credit card", owner="0",
                  opening="0", opened=D(40))
        card = self.app_rows("SELECT id FROM account WHERE name='Store Card'")[0]["id"]
        self.post(self.alex, "/bills", account=card, name="Paper statement fee", amount="1.99",
                  due=(TODAY + timedelta(days=9)).isoformat(), cadence="Monthly")
        self.logo_fetch.reset_mock()
        self.post(self.alex, "/settings/logos", action="refresh")
        self.assertIn("synchrony.com", [c.args[0] for c in self.logo_fetch.call_args_list])
        page = self.get(self.alex, "/settings/logos").data.decode()
        self.assertIn("Paper statement fee", page)
        self.assertIn("Logo from synchrony.com (the card or loan", page)

        # A store card whose own site gives no logo falls back to the bank behind it.
        self.post(self.alex, "/accounts", name="Lowe's Advantage", institution="Synchrony", kind="Credit card", owner="0",
                  opening="0", opened=D(40))
        self.logo_fetch.side_effect = lambda domain: None if domain == "lowes.com" else LogoTest.picture()
        self.post(self.alex, "/settings/logos", action="refresh")
        self.assertIn("lowes.com", [c.args[0] for c in self.logo_fetch.call_args_list])
        page = self.get(self.alex, "/settings/logos").data.decode()
        row = page[page.index("Lowe&#39;s Advantage"):][:400]
        self.assertIn("Logo from synchrony.com", row)

    def test_report_print_and_email(self):
        self.enroll(self.alex, "alex")
        self.post(self.alex, "/accounts", name="Checking", institution="Wells Fargo", kind="Checking", owner="0",
                  opening="1000.00", opened=D(40))
        account = re.search(r'/accounts/([a-f0-9-]+)"', self.get(self.alex, "/accounts").data.decode()).group(1)
        for memo, amount, category in (("SAFEWAY", "-50.00", "Groceries"), ("SHELL", "-30.00", "Gas & fuel"),
                                       ("ACME PAYROLL", "900.00", "Income")):
            self.post(self.alex, f"/accounts/{account}/entry", posted=D(2), memo=memo, amount=amount, category=category)
        query = f"start={D(10)}&end={D(0)}"
        page = self.get(self.alex, f"/reports?{query}").data.decode()
        self.assertIn("format=print", page)
        self.assertIn("Email isn", page)  # not set up yet
        printed = self.get(self.alex, f"/reports?{query}&format=print").data.decode()
        self.assertIn("Print or save as PDF", printed)
        self.assertIn("SAFEWAY", printed)
        self.assertIn("$80.00", printed)  # spent

        self.unlock_admin(self.alex, "alex")
        self.post(self.alex, "/admin/email", host="smtp.example.com", port="587", security="starttls",
                  sender="finance@example.com", username="finance@example.com", password="app-pass-123456")
        self.assertIn("Nobody has an email address", self.get(self.alex, f"/reports?{query}").data.decode())
        self.post(self.alex, "/account/settings", action="email", email="alex@example.com", reminders="1", weekly="1")
        user = self.app_rows("SELECT id FROM app_user WHERE username='alex'")[0]["id"]
        with mock.patch.object(mailer, "send") as send:
            response = self.post(self.alex, f"/reports?{query}&category=Groceries", to=user)
            self.assertIn("category=Groceries", response.location)  # back to the same report
            to, subject, body = send.call_args[0][2:5]
            self.assertEqual(to, "alex@example.com")
            self.assertIn("Household Finance report:", subject)
            self.assertIn("Spent: $50.00", body)
            self.assertNotIn("SHELL", body)
            name, payload, mimetype = send.call_args.kwargs["attachments"][0]
            self.assertEqual(mimetype, "text/csv")
            self.assertIn(b"SAFEWAY", payload)
            self.assertIn("Open this report", send.call_args.kwargs["html"])
        self.assertIn("Report sent to Alex", self.get(self.alex, "/reports").data.decode())
        with mock.patch.object(mailer, "send") as send:
            self.post(self.alex, f"/reports?{query}", to="nobody")
            send.assert_not_called()

    def test_email_settings_reminders_and_weekly_status(self):
        self.enroll(self.alex, "alex")
        self.enroll(self.sam, "sam")
        # Addresses can be saved before email is set up.
        self.post(self.alex, "/account/settings", action="email", email="alex@example.com", reminders="1", weekly="1")
        self.post(self.sam, "/account/settings", action="email", email="not-an-address")
        self.assertIn("look like an email address", self.get(self.sam, "/account/settings").data.decode())
        self.assertIn("isn't set up for this app yet", self.get(self.alex, "/account/settings").data.decode().replace("&#39;", "'"))
        self.assertEqual(self.cli_output("notify"), "Email isn't set up; nothing sent.")

        self.unlock_admin(self.alex, "alex")
        self.post(self.alex, "/admin/email", host="smtp.example.com", port="587", security="starttls",
                  sender="finance@example.com", username="finance@example.com", password="app-pass-123456")
        stored = self.app_rows("SELECT * FROM mail_settings")[0]
        self.assertNotIn("app-pass", stored["secret"])  # encrypted
        with mock.patch.object(mailer, "send") as send:
            self.post(self.alex, "/admin/email", action="test")
        settings, password, to, subject, body = send.call_args[0]
        self.assertEqual((settings["host"], settings["port"], password, to), ("smtp.example.com", 587, "app-pass-123456", "alex@example.com"))
        page = self.get(self.alex, "/admin/email").data.decode()
        self.assertIn("Test email sent to alex@example.com", page)
        self.assertIn("✓ Sent", page)
        # Saving again with a blank password keeps it.
        self.post(self.alex, "/admin/email", host="smtp.example.com", port="465", security="ssl",
                  sender="finance@example.com", username="finance@example.com", password="")
        self.assertEqual(self.app_rows("SELECT secret FROM mail_settings")[0]["secret"], stored["secret"])

        # An over-budget category becomes a reminder, sent once.
        self.post(self.alex, "/accounts", name="Checking", institution="Wells Fargo", kind="Checking", owner="0",
                  opening="1000.00", opened=D(120))
        account = re.search(r'/accounts/([a-f0-9-]+)"', self.get(self.alex, "/accounts").data.decode()).group(1)
        self.post(self.alex, "/budgets", category="Groceries", amount="10.00")
        self.post(self.alex, f"/accounts/{account}/entry", posted=TODAY.isoformat(), memo="SAFEWAY", amount="-50.00",
                  category="Groceries")
        with mock.patch.object(mailer, "send") as send:
            self.assertEqual(self.cli_output("notify", "--no-weekly"), "alex@example.com: 1 reminder(s)")
            self.assertIn("Budget over: Groceries, $50.00 of $10.00", send.call_args[0][4])
            html = send.call_args.kwargs["html"]
            self.assertIn("Budget check-in", html)
            self.assertIn("$50.00 spent of a $10.00 budget, $40.00 over", html)
            self.assertIn("Open Household Finance", html)
            self.assertEqual(self.cli_output("notify", "--no-weekly"), "Nothing new to send.")
            self.assertEqual(send.call_count, 1)

            # A bill due tomorrow shows its amount and when it's due.
            self.post(self.alex, "/bills", account=account, name="Electric", amount="142.35",
                      due=(TODAY + timedelta(days=1)).isoformat(), cadence="Monthly")
            self.assertEqual(self.cli_output("notify", "--no-weekly"), "alex@example.com: 1 reminder(s)")
            html = send.call_args.kwargs["html"]
            for text in ("Heads up, Alex", "1 payment</strong> coming up in the next 3 days", "Electric", "$142.35", "Tomorrow"):
                self.assertIn(text, html)
            self.assertIn("Electric: $142.35 due", send.call_args[0][4])

            # A bill further out waits until it's within the days you chose.
            self.post(self.alex, "/bills", account=account, name="Water", amount="61.00",
                      due=(TODAY + timedelta(days=6)).isoformat(), cadence="Monthly")
            self.assertEqual(self.cli_output("notify", "--no-weekly"), "Nothing new to send.")
            self.post(self.alex, "/account/settings", action="email", email="alex@example.com", reminders="1", weekly="1",
                      remind_days="99")
            self.assertEqual(self.app_rows("SELECT * FROM reminder_lead"), [])  # not one of the choices
            self.post(self.alex, "/account/settings", action="email", email="alex@example.com", reminders="1", weekly="1",
                      remind_days="7")
            self.assertIn('<option value="7" selected>', self.get(self.alex, "/account/settings").data.decode())
            self.assertEqual(self.cli_output("notify", "--no-weekly"), "alex@example.com: 1 reminder(s)")
            html = send.call_args.kwargs["html"]
            for text in ("Water", "$61.00", "coming up in the next 7 days"):
                self.assertIn(text, html)

            # A regular charge that isn't a bill yet still gets a heads-up, marked as approximate.
            for back in (88, 58, 27):
                self.post(self.alex, f"/accounts/{account}/entry", posted=(TODAY - timedelta(days=back)).isoformat(),
                          memo="SPOTIFY USA", amount="-11.99", category="Subscriptions")
            self.assertEqual(self.cli_output("notify", "--no-weekly"), "alex@example.com: 1 reminder(s)")
            html = send.call_args.kwargs["html"]
            for text in ("Spotify Usa", "about", "$11.99", "isn’t on your Bills page yet"):
                self.assertIn(text, html)
            self.assertIn("Spotify Usa: about $11.99 usually charged around", send.call_args[0][4])
            send.reset_mock()

            # The weekly status goes to everyone who wants it, once a week.
            self.post(self.alex, "/accounts", name="Mom & Dad <joint>", institution="Other", kind="Cash", owner="0",
                      opening="0", opened=D(5))
            self.post(self.sam, "/account/settings", action="email", email="sam@example.com", weekly="1")
            self.assertEqual(self.cli_output("notify", "--weekly"),
                             "alex@example.com: weekly status\nsam@example.com: weekly status")
            body = send.call_args[0][4]
            html = send.call_args.kwargs["html"]
            self.assertTrue(html.startswith("<!doctype html>"))
            self.assertIn("$914.03", html)
            self.assertIn("· past budget</span>", html)
            self.assertIn("Mom &amp; Dad &lt;joint&gt;", html)  # names are shown, never treated as markup
            self.assertNotIn("<joint>", html)
            self.assertIn("Net worth: $914.03", body)
            self.assertIn("Checking: $914.03", body)
            self.assertIn("Groceries: $50.00 of $10.00 (over)", body)
            self.assertEqual(self.cli_output("notify", "--weekly"), "Nothing new to send.")

            # Anyone can email themselves the status now.
            self.post(self.sam, "/account/settings", action="email-now")
            self.assertEqual(send.call_args[0][2], "sam@example.com")
        self.assertIn(f"budget:Groceries:{TODAY.strftime('%Y-%m')}", {r["item"] for r in self.app_rows("SELECT item FROM mail_log")})

        # A failure is reported and shown to the admin.
        with mock.patch.object(mailer, "send", side_effect=mailer.MailError("The mail server rejected the username or password.")):
            self.post(self.alex, "/admin/email", action="test")
        self.assertIn("rejected the username or password", self.get(self.alex, "/admin/email").data.decode())

        # Turning email off for a person.
        self.post(self.sam, "/account/settings", action="email", email="")
        self.assertEqual(self.app_rows("SELECT * FROM mail_preference WHERE email='sam@example.com'"), [])

    def cli_output(self, *args):
        result = self.runner.invoke(args=list(args))
        self.assertEqual(result.exit_code, 0, result.output)
        return result.output.strip()


class AssetTest(AdminBase):
    def test_web_reading_helpers(self):
        self.assertEqual(websearch.money_mentions("Zestimate: $412,300. Redfin $405K, rent $2,100/mo, $1.2M nearby"),
                         [41230000, 40500000, 210000, 120000000])
        results = [{"title": f"r{i}", "url": f"https://r{i}.example/", "snippet": "$1"} for i in range(8)]
        with mock.patch.object(websearch, "search", return_value=results), \
                mock.patch.object(websearch, "fetch_text", return_value="Value $100,000. " + "x" * 9000):
            gathered = websearch.gather("http://searx.lan", ["q"])
        self.assertLessEqual(sum(len(g["text"]) for g in gathered), websearch.TOTAL_CHARS)
        blocked = [{"title": "2021 Honda Civic Value: $16,150-$38,100 | Honest Car Value", "url": "https://h.example/",
                    "snippet": "Prices for a used 2021 Civic"}]
        with mock.patch.object(websearch, "search", return_value=blocked), \
                mock.patch.object(websearch, "fetch_text", return_value=""):
            text = websearch.gather("http://searx.lan", ["q"])[0]["text"]
        self.assertEqual(websearch.money_mentions(text), [1615000, 3810000])  # figures in a blocked site's title count
        self.assertIn("$100,000", gathered[0]["text"])
        # A second search is sent only when the first didn't find enough, and an empty answer says so.
        hits = [dict(title=f"Home {n}", url=f"https://example.com/{n}", snippet="Worth $400,000") for n in range(8)]
        for found, searches in ((hits, 1), (hits[:2], 2)):
            with mock.patch("household.websearch.search", return_value=found) as searched, \
                    mock.patch("household.websearch.fetch_text", return_value=""):
                self.assertEqual(len(websearch.gather("http://searx.lan", ["a", "b"])), min(len(found), 6))
                self.assertEqual(searched.call_count, searches)
        with mock.patch("household.websearch.search", return_value=[]):
            with self.assertRaisesRegex(websearch.SearchError, "with no results"):
                websearch.gather("http://searx.lan", ["a", "b"])
        # For a home, pages that aren't about its address are ignored.
        self.assertEqual(websearch.address_words("12 N. Oak St, Springfield, IL 62701"), ("12", "oak"))
        self.assertEqual(websearch.address_words("Cabin by the lake"), ())
        self.assertEqual(websearch.zillow_link("12 N. Oak St. #4, Springfield, IL 62701"),
                         "https://www.zillow.com/homes/12-N-Oak-St-4,-Springfield,-IL-62701_rb/")
        self.assertIsNone(websearch.zillow_link("Cabin by the lake"))
        stray = dict(title="12 - Wikipedia", url="https://example.org/12", snippet="The number 12, $5")
        home = dict(title="Home for sale", url="https://example.com/12-N-Oak-St-Springfield", snippet="Worth $400,000")
        with mock.patch.object(websearch, "fetch_text", return_value=""):
            with mock.patch.object(websearch, "search", return_value=[stray, home]):
                self.assertEqual([s["url"] for s in websearch.gather("http://searx.lan", ["a"], must_mention=("12", "oak"))],
                                 [home["url"]])
            with mock.patch.object(websearch, "search", return_value=[stray]):
                with self.assertRaisesRegex(websearch.SearchError, "none about this address"):
                    websearch.gather("http://searx.lan", ["a", "b"], must_mention=("12", "oak"))
        self.assertEqual(websearch.fetch_text("http://example.com/"), "")  # HTTPS only
        self.assertEqual(websearch.fetch_text("https://192.168.1.20/"), "")  # never the home network
        self.assertEqual(websearch.fetch_text("https://localhost/"), "")
        payload = json.dumps({"results": [{"url": "https://www.zillow.com/x", "title": "Zillow", "content": "Zestimate $412,300"},
                                          {"url": "http://insecure.example/", "title": "No", "content": "x"}]}).encode()
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = payload
        with mock.patch("urllib.request.urlopen", return_value=response):
            self.assertEqual(websearch.search("http://searx.lan:8080", "home value"),
                             [{"title": "Zillow", "url": "https://www.zillow.com/x", "snippet": "Zestimate $412,300"}])
        with mock.patch("urllib.request.urlopen", return_value=response) as opened:
            websearch.search("http://searx.lan:8095", "q", auth=("finance", "pw"))
        self.assertEqual(opened.call_args[0][0].get_header("Authorization"), "Basic ZmluYW5jZTpwdw==")
        # A "Private Search" front end has no /search; the app falls back to POST /api/search in web mode.
        missing = urllib.error.HTTPError("http://searx.lan/search", 404, "Not Found", {}, None)
        with mock.patch("urllib.request.urlopen", side_effect=[missing, response]) as opened:
            found = websearch.search("http://searx.lan:8095", "home value", auth=("finance", "pw"))
        second = opened.call_args_list[1][0][0]
        self.assertEqual((second.full_url, second.get_method()), ("http://searx.lan:8095/api/search", "POST"))
        self.assertEqual(json.loads(second.data), {"query": "home value", "mode": "web", "messages": []})
        self.assertEqual(second.get_header("Authorization"), "Basic ZmluYW5jZTpwdw==")
        self.assertEqual(found[0]["url"], "https://www.zillow.com/x")
        with mock.patch("urllib.request.urlopen", side_effect=[missing, missing]):
            with self.assertRaisesRegex(websearch.SearchError, "no search address"):
                websearch.search("http://searx.lan:8095", "q")
        refused = urllib.error.HTTPError("http://searx.lan", 401, "Unauthorized", {}, None)
        with mock.patch("urllib.request.urlopen", side_effect=refused):
            with self.assertRaisesRegex(websearch.SearchError, "asked for a login"):
                websearch.search("http://searx.lan:8095", "q")

    def test_estimate_only_uses_figures_on_the_cited_pages(self):
        sources = [dict(n=1, title="Zillow", url="https://www.zillow.com/a", text="Zestimate $412,300 for 1 Elm St"),
                   dict(n=2, title="Redfin", url="https://www.redfin.com/a", text="Redfin Estimate $405K. Nearby sold $389,000")]
        answer = lambda **kw: dict(dict(found=True, value=410000, low=405000, high=412300, summary="Two estimates.",
                                        sources=[{"n": 1, "value": 412300}, {"n": 2, "value": 405000}]), **kw)
        with mock.patch.object(ai_helpers, "call_json", return_value=answer()):
            found = ai_helpers.estimate_asset({"kind": "ollama"}, "Property", "1 Elm St, Springfield, IL", sources)
        self.assertEqual((found["value"], found["low"], found["high"]), (41000000, 40500000, 41230000))
        self.assertEqual([c["n"] for c in found["sources"]], [1, 2])
        # A figure that isn't on the cited page is dropped; with nothing left the answer is rejected.
        with mock.patch.object(ai_helpers, "call_json", return_value=answer(sources=[{"n": 1, "value": 500000}])):
            with self.assertRaises(RuntimeError):
                ai_helpers.estimate_asset({"kind": "ollama"}, "Property", "1 Elm St", sources)
        # An estimate outside the cited figures is replaced by the middle cited figure.
        with mock.patch.object(ai_helpers, "call_json", return_value=answer(value=600000)):
            self.assertEqual(ai_helpers.estimate_asset({"kind": "ollama"}, "Property", "1 Elm St", sources)["value"], 41230000)
        with mock.patch.object(ai_helpers, "call_json", return_value=answer(found=False, summary="No value listed.")):
            with self.assertRaisesRegex(RuntimeError, "No value listed"):
                ai_helpers.estimate_asset({"kind": "ollama"}, "Property", "1 Elm St", sources)

    def test_assets_value_equity_and_lookup(self):
        self.enroll(self.alex, "alex")
        self.post(self.alex, "/accounts", name="Mortgage", institution="Other lender", kind="Mortgage", owner="0",
                  opening="-300000.00", opened=D(60))
        self.post(self.alex, "/accounts", name="Old truck", institution="Other", kind="Vehicle", owner="1",
                  opening="9000.00", opened=D(60))
        mortgage = re.search(r'/accounts/([a-f0-9-]+)">Mortgage', self.get(self.alex, "/accounts").data.decode()).group(1)
        self.post(self.alex, "/assets", name="Our house", kind="Property", owner="0", value="400,000.00",
                  description="1 Elm St, Springfield, IL 62701", loan=mortgage, purchase_price="390000", purchase_date=D(30))
        page = self.get(self.alex, "/assets").data.decode()
        self.assertIn("$409,000.00", page)  # house + truck
        self.assertIn("$109,000.00", page)  # equity: 409,000 - 300,000
        self.assertIn("up $10,000.00 since", page)
        self.assertIn("$400,000.00", self.get(self.alex, "/").data.decode())
        house = re.search(r'id="asset-([a-f0-9]+)"[^>]*>\s*<div class="section-head">\s*<div><a class="strong" href="/accounts/[a-f0-9]+">Our house',
                          page).group(1)
        truck = re.search(r'/accounts/([a-f0-9-]+)">Old truck', page).group(1)

        # A value update moves net worth without counting as income or spending.
        self.post(self.alex, f"/assets/{truck}/value", value="8000", note="Kelley Blue Book")
        rows = self.app_rows("SELECT memo, amount, category FROM entry WHERE account=?", (truck,))
        self.assertEqual(rows, [{"memo": "Value update: Kelley Blue Book", "amount": -100000, "category": "Transfer"}])
        self.post(self.alex, f"/assets/{house}/value", value="401000")  # added today: the starting value changes
        self.assertEqual(self.app_rows("SELECT opening FROM account WHERE id=?", (house,)), [{"opening": 40100000}])

        # Looking up needs web search set up first.
        self.post(self.alex, f"/assets/{house}/lookup")
        self.assertNotIn("Estimate to check", self.get(self.alex, "/assets").data.decode())
        self.unlock_admin(self.alex, "alex")
        with mock.patch.object(websearch, "search", return_value=[{"title": "t", "url": "https://a.example/", "snippet": ""}]) as search:
            self.post(self.alex, "/admin/search", url="http://searx.lan:8095/", username="finance", password="search-pass-123")
            self.assertEqual(search.call_args.kwargs["auth"], ("finance", "search-pass-123"))
            # Saving again with a blank password keeps it.
            self.post(self.alex, "/admin/search", url="http://searx.lan:8095/", username="finance", password="")
            self.assertEqual(search.call_args.kwargs["auth"], ("finance", "search-pass-123"))
        self.assertNotIn("search-pass", self.app_rows("SELECT secret FROM search_credential")[0]["secret"])  # encrypted
        page = self.get(self.alex, "/admin/ai").data.decode()
        self.assertIn("✓ Connected", page)
        self.assertIn('value="finance"', page)
        self.assertNotIn("search-pass-123", page)
        sources = [dict(n=1, title="Zillow: 1 Elm St", url="https://www.zillow.com/a", text="Zestimate $415,000")]
        answer = dict(found=True, value=415000, low=415000, high=415000, summary="Zillow estimate.",
                      sources=[{"n": 1, "value": 415000}])
        with mock.patch.dict(os.environ, {"OLLAMA_URL": "http://ollama.lan:11434"}), \
                mock.patch.object(websearch, "gather", return_value=sources) as gather, \
                mock.patch.object(ai_helpers, "call_json", return_value=answer):
            self.post(self.alex, f"/assets/{house}/lookup")
            self.assertIn("1 Elm St, Springfield, IL 62701 home value estimate", gather.call_args[0][1])
            self.assertEqual(gather.call_args.kwargs["auth"], ("finance", "search-pass-123"))
            page = self.get(self.alex, "/assets").data.decode()
        self.assertIn("Estimate to check: $415,000.00", page)
        self.assertIn("https://www.zillow.com/a", page)
        estimate = re.search(r'/estimates/([a-f0-9]+)/accept', page).group(1)
        self.assertEqual(self.app_rows("SELECT opening FROM account WHERE id=?", (house,)), [{"opening": 40100000}])
        self.post(self.alex, f"/estimates/{estimate}/accept")
        self.assertEqual(self.app_rows("SELECT opening FROM account WHERE id=?", (house,)), [{"opening": 41500000}])
        self.assertNotIn("Estimate to check", self.get(self.alex, "/assets").data.decode())
        self.assertIn("Asset value updated", self.get(self.alex, "/activity").data.decode())


class ProjectTest(AdminBase):
    def test_project_advice_only_uses_figures_on_the_cited_pages(self):
        sources = [dict(n=1, title="Cost vs Value 2026: Pacific", url="https://www.remodeling.example/cvv",
                        text="Minor kitchen remodel: job cost $27,492, resale value $26,406, cost recouped 96.1%"),
                   dict(n=2, title="Kitchen ROI", url="https://www.realestate.example/roi", text="Kitchens recoup 71.5% on average.")]
        answer = {"found": True, "summary": "Minor kitchen remodels recoup most of their cost.",
                  "figures": [{"n": 1, "kind": "cost", "amount": 27492}, {"n": 1, "kind": "value", "amount": 26406},
                              {"n": 1, "kind": "recoup", "amount": 96.1}, {"n": 2, "kind": "recoup", "amount": 71.5},
                              {"n": 2, "kind": "value", "amount": 50000}]}  # not on page 2: dropped
        with mock.patch.object(ai_helpers, "call_json", return_value=answer) as call:
            found = ai_helpers.project_advice({"kind": "ollama"}, "Kitchen remodel", "Springfield, IL 62701", sources)
        self.assertIn("Location: Springfield, IL 62701", call.call_args[0][1])
        self.assertEqual((found["cost_low"], found["value_low"], found["value_high"], found["recoup"]),
                         (2749200, 2640600, 2640600, 96))
        self.assertEqual([s["n"] for s in found["sources"]], [1, 2])
        made_up = dict(answer, figures=[{"n": 2, "kind": "value", "amount": 50000}, {"n": 1, "kind": "recoup", "amount": 80}])
        with mock.patch.object(ai_helpers, "call_json", return_value=made_up):
            with self.assertRaises(RuntimeError):
                ai_helpers.project_advice({"kind": "ollama"}, "Kitchen remodel", "", sources)

    def test_tag_transactions_from_the_account_and_search_all_history(self):
        self.enroll(self.alex, "alex")
        self.post(self.alex, "/accounts", name="Card", institution="Citi", kind="Credit card", owner="0",
                  opening="0", opened=D(800))
        card = re.search(r'/accounts/([a-f0-9-]+)">Card', self.get(self.alex, "/accounts").data.decode()).group(1)
        self.post(self.alex, f"/accounts/{card}/entry", posted=D(500), memo="LOWES #22", amount="-300.00",
                  category="Home improvement")
        self.post(self.alex, f"/accounts/{card}/entry", posted=D(5), memo="LOWES RETURN", amount="50.00",
                  category="Home improvement")
        self.post(self.alex, f"/accounts/{card}/entry", posted=D(4), memo="PAYCHECK", amount="900.00", category="Income")
        self.post(self.alex, f"/accounts/{card}/entry", posted=D(3), memo="TILE SHOP", amount="-120.00",
                  category="Shopping")
        self.assertNotIn('name="project"', self.get(self.alex, f"/accounts/{card}").data.decode())  # no projects yet
        page_url = self.post(self.alex, "/projects", name="Bathroom", kind="improvement", status="active").location
        project = page_url.rsplit("/", 1)[1]

        # Search reaches past the last 12 months and finds the return too.
        page = self.get(self.alex, page_url + "?q=lowes").data.decode()
        self.assertIn("2 matches, all dates", page)
        found = re.findall(r'name="entry" value="([a-f0-9]+)"', page)
        self.post(self.alex, page_url + "/add", entry=found)
        self.assertIn("$250.00", self.get(self.alex, page_url).data.decode())

        # Tag from the account: a picker on spending, none on income.
        account = self.get(self.alex, f"/accounts/{card}").data.decode()
        self.assertEqual(account.count('name="project"'), 3)
        tile = self.app_rows("SELECT id FROM entry WHERE memo='TILE SHOP'")[0]["id"]
        self.post(self.alex, f"/accounts/{card}/entry/{tile}/project", project=project)
        self.assertIn("$370.00", self.get(self.alex, page_url).data.decode())
        self.post(self.alex, f"/accounts/{card}/entry/{tile}/project", project="")
        self.assertEqual(len(self.app_rows("SELECT * FROM project_item")), 2)
        self.assertEqual(self.post(self.alex, f"/accounts/{card}/entry/{tile}/project", project="nope").status_code, 404)

    def test_projects_costs_advice_and_value_added(self):
        self.enroll(self.alex, "alex")
        self.post(self.alex, "/accounts", name="Card", institution="Citi", kind="Credit card", owner="0",
                  opening="0", opened=D(60))
        card = re.search(r'/accounts/([a-f0-9-]+)">Card', self.get(self.alex, "/accounts").data.decode()).group(1)
        self.post(self.alex, f"/accounts/{card}/entry", posted=D(20), memo="HOME DEPOT #4410", amount="-1200.00",
                  category="Home improvement")
        self.post(self.alex, f"/accounts/{card}/entry", posted=D(10), memo="SAFEWAY", amount="-80.00", category="Groceries")
        self.post(self.alex, "/assets", name="Our house", kind="Property", owner="0", value="400000",
                  description="1 Elm St, Springfield, IL 62701")
        house = re.search(r'/accounts/([a-f0-9-]+)">Our house', self.get(self.alex, "/assets").data.decode()).group(1)
        self.assertIn('href="/projects"', self.get(self.alex, "/savings").data.decode())  # a Goals tab

        response = self.post(self.alex, "/projects", name="Kitchen remodel", kind="improvement", status="planned",
                             asset=house, budget="5000", notes="New counters and cabinets")
        page_url = response.location
        page = self.get(self.alex, page_url).data.decode()
        self.assertLess(page.index("HOME DEPOT"), page.index("SAFEWAY"))  # home improvement first
        home_depot = re.search(r'name="entry" value="([a-f0-9]+)"[^>]*aria-label="For this project: HOME DEPOT', page).group(1)
        self.post(self.alex, page_url + "/add", entry=home_depot)
        page = self.get(self.alex, page_url).data.decode()
        self.assertIn("$1,200.00", page)
        self.assertIn("$3,800.00 left", page)
        self.assertIn("$1,200.00", self.get(self.alex, "/projects").data.decode())

        # Advice: only the city and state go into the search, never the street address.
        self.unlock_admin(self.alex, "alex")
        with mock.patch.object(websearch, "search", return_value=[{"title": "t", "url": "https://a.example/", "snippet": ""}]):
            self.post(self.alex, "/admin/search", url="http://searx.lan:8095/")
        sources = [dict(n=1, title="Cost vs Value", url="https://www.remodeling.example/cvv",
                        text="Minor kitchen remodel: cost $27,492, resale value $26,406, 96.1% recouped")]
        answer = {"found": True, "summary": "Recoups most of its cost.",
                  "figures": [{"n": 1, "kind": "value", "amount": 26406}, {"n": 1, "kind": "recoup", "amount": 96.1}]}
        with mock.patch.dict(os.environ, {"OLLAMA_URL": "http://ollama.lan:11434"}), \
                mock.patch.object(websearch, "gather", return_value=sources) as gather, \
                mock.patch.object(ai_helpers, "call_json", return_value=answer):
            self.post(self.alex, page_url + "/advise")
        queries = " ".join(gather.call_args[0][1])
        self.assertIn("Springfield", queries)
        self.assertNotIn("Elm", queries)
        page = self.get(self.alex, page_url).data.decode()
        self.assertIn("$26,406.00", page)
        self.assertIn("96%", page)
        self.post(self.alex, page_url + "/accept-advice")
        self.assertEqual(self.app_rows("SELECT value_added FROM project")[0]["value_added"], 2640600)

        # Done: add the value to the house, once.
        self.post(self.alex, page_url + "/edit", name="Kitchen remodel", kind="improvement", status="done", asset=house,
                  budget="5000", notes="New counters and cabinets", value_added="26406")
        self.assertIn("Add $26,406.00 to Our house", self.get(self.alex, page_url).data.decode())
        self.post(self.alex, page_url + "/apply-value")
        self.assertEqual(self.app_rows("SELECT opening FROM account WHERE id=?", (house,)), [{"opening": 42640600}])
        self.post(self.alex, page_url + "/apply-value")
        self.assertEqual(self.app_rows("SELECT opening FROM account WHERE id=?", (house,)), [{"opening": 42640600}])
        self.assertIn("$26,406.00", self.get(self.alex, "/projects").data.decode())
        self.post(self.alex, page_url + "/delete")
        self.assertEqual(self.app_rows("SELECT * FROM project_item"), [])


class AIServicesTest(AdminBase):
    def test_ai_services_configure_order_and_use(self):
        self.enroll(self.alex, "alex")
        self.unlock_admin(self.alex, "alex")
        with mock.patch.object(receipt_ocr, "test_ollama", return_value="Connected · qwen2.5vl:7b is installed"), \
                mock.patch.object(receipt_ocr, "test_claude", return_value="Connected · Claude"):
            self.post(self.alex, "/admin/ai", kind="ollama", name="Home AI server", url="http://10.0.0.9:11434/",
                      model="qwen2.5vl:7b", key="", context="32k")
            self.post(self.alex, "/admin/ai", kind="claude", name="Claude", model="claude-opus-5-5", key="")
            self.post(self.alex, "/admin/ai", kind="claude", name="Claude", model="claude-opus-5-5",
                      key="sk-ant-test-1234567890abcd")
        page = self.get(self.alex, "/admin/ai").data
        self.assertIn(b"Home AI server", page)
        self.assertIn(b"http://10.0.0.9:11434", page)
        self.assertIn(b"key \xe2\x80\xa6abcd", page)
        self.assertNotIn(b"sk-ant-test", page)
        # Upload uses the first service; when it fails the next one is tried.
        seen = []

        def fake_ollama(payload, mime, url, model, token=None, context=None):
            seen.append(("ollama", url, model, context))
            raise RuntimeError("down")

        def fake_claude(payload, mime, api_key=None, model=None):
            seen.append(("claude", api_key, model))
            return dict(is_receipt=True, merchant="Arco", purchased=D(1), total=4000, tax=None,
                        category="Gas & fuel", payment=None, items=[], text="")

        with mock.patch.object(receipt_ocr, "ocr_ollama", side_effect=fake_ollama), \
                mock.patch.object(receipt_ocr, "ocr_claude", side_effect=fake_claude), \
                mock.patch.object(receipt_ocr, "tesseract_enabled", return_value=False):
            response = self.post(self.alex, "/receipts", owner="1", file=(io.BytesIO(jpeg()), "a.jpg"))
        self.assertEqual(seen[0], ("ollama", "http://10.0.0.9:11434", "qwen2.5vl:7b", 32768))
        self.assertIn(b"context 32,768", self.get(self.alex, "/admin/ai").data)
        self.assertEqual(seen[1], ("claude", "sk-ant-test-1234567890abcd", "claude-opus-5-5"))
        self.assertIn(b"Claude", self.get(self.alex, response.location).data)
        self.assertIn(b"Receipts are read by Home AI server", self.get(self.alex, "/receipts").data)
        # Claude can be moved first, and the Ollama server paused.
        page = self.get(self.alex, "/admin/ai").data.decode()
        ids = re.findall(r"/admin/ai/([a-f0-9]+)/test", page)
        self.post(self.alex, f"/admin/ai/{ids[1]}/up")
        self.post(self.alex, f"/admin/ai/{ids[1]}/toggle")
        page = self.get(self.alex, "/admin/ai").data.decode()
        self.assertLess(page.index("Claude (Anthropic cloud) \u00b7"), page.index("Your own AI server (Ollama) \u00b7"))
        self.assertIn("Paused", page)

    def test_ollama_context_window(self):
        self.enroll(self.alex, "alex")
        self.unlock_admin(self.alex, "alex")
        with mock.patch.object(receipt_ocr, "test_ollama", return_value="Connected"):
            self.post(self.alex, "/admin/ai", kind="ollama", name="Home AI server", url="http://10.0.0.9:11434",
                      model="gemma3:12b", key="", context="8,192")
            service_id = re.findall(r"/admin/ai/([a-f0-9]+)/test", self.get(self.alex, "/admin/ai").data.decode())[0]
            page = self.get(self.alex, "/admin/ai").data.decode()
            self.assertIn('name="context" inputmode="numeric" list="context-sizes" value="8192"', page)
            # Text questions send the same window, so Ollama keeps the model loaded.
            captured = {}

            def fake_request(url, path, body=None, token=None, timeout=150):
                captured.update(body=body)
                return {"message": {"content": json.dumps({"summary": "ok"})}}

            with mock.patch.object(receipt_ocr, "_ollama_request", side_effect=fake_request):
                ai_helpers.call_json(dict(kind="ollama", url="http://x", model="m", context=8192), "hi",
                                     ai_helpers.SUMMARY_SCHEMA)
            self.assertEqual(captured["body"]["options"]["num_ctx"], 8192)
            # Nonsense is refused and the saved value kept; blank goes back to Ollama's default.
            self.post(self.alex, f"/admin/ai/{service_id}/edit", name="Home AI server", url="http://10.0.0.9:11434",
                      model="gemma3:12b", key="", context="lots")
            self.assertIn("context 8,192", self.get(self.alex, "/admin/ai").data.decode())
            self.post(self.alex, f"/admin/ai/{service_id}/edit", name="Home AI server", url="http://10.0.0.9:11434",
                      model="gemma3:12b", key="", context="")
            self.assertNotIn("context 8,192", self.get(self.alex, "/admin/ai").data.decode())
            with mock.patch.object(receipt_ocr, "_ollama_request", side_effect=fake_request):
                ai_helpers.call_json(dict(kind="ollama", url="http://x", model="m"), "hi", ai_helpers.SUMMARY_SCHEMA)
            self.assertNotIn("num_ctx", captured["body"]["options"])

    def test_ollama_model_list(self):
        self.enroll(self.alex, "alex")
        self.unlock_admin(self.alex, "alex")

        def fake_request(url, path, body=None, token=None, timeout=150):
            if path == "/api/tags":
                return {"models": [{"name": "qwen4:35b-a3b", "details": {"parameter_size": "35B"}},
                                   {"name": "gemma3:12b", "details": {}}, {"name": "bad name;rm"}]}
            return {"model_info": {"general.architecture": "qwen", "qwen.context_length": 262144}}

        with mock.patch.object(receipt_ocr, "_ollama_request", side_effect=fake_request):
            answer = self.post(self.alex, "/admin/ai/models", url="http://10.0.0.9:11434", model="qwen4:35b-a3b").get_json()
        self.assertEqual(answer["models"], [dict(name="gemma3:12b", size=""), dict(name="qwen4:35b-a3b", size="35B")])
        self.assertEqual(answer["limit"], 262144)
        response = self.post(self.alex, "/admin/ai/models", url="not a url")
        self.assertEqual(response.status_code, 400)
        with mock.patch.object(receipt_ocr, "_ollama_request", side_effect=RuntimeError("Could not reach it")):
            response = self.post(self.alex, "/admin/ai/models", url="http://10.0.0.9:11434")
        self.assertEqual((response.status_code, response.get_json()["error"]), (502, "Could not reach it"))

    def test_ollama_engine_request(self):
        captured = {}

        def fake_request(url, path, body=None, token=None, timeout=150):
            captured.update(url=url, path=path, body=body, token=token)
            return {"message": {"content": json.dumps({
                "is_receipt": True, "merchant": "Shell", "purchased": D(2), "total": 52.4, "tax": 0,
                "category": "Gas & fuel", "payment": "", "items": [], "text": "SHELL"})}}

        with mock.patch.object(receipt_ocr, "_ollama_request", side_effect=fake_request):
            fields = receipt_ocr.ocr_ollama(jpeg(), "image/jpeg", "http://10.0.0.9:11434", "qwen2.5vl:7b", context=16384)
        self.assertEqual((fields["merchant"], fields["total"], fields["tax"], fields["category"]),
                         ("Shell", 5240, None, "Gas & fuel"))
        self.assertEqual(captured["path"], "/api/chat")
        self.assertEqual(captured["body"]["format"]["type"], "object")
        self.assertEqual(captured["body"]["options"]["num_predict"], 3000)
        self.assertEqual(captured["body"]["options"]["num_ctx"], 16384)
        self.assertIs(captured["body"]["think"], False)
        self.assertEqual(len(captured["body"]["messages"][0]["images"]), 1)
        with mock.patch.object(receipt_ocr, "_ollama_request", return_value={"models": [{"name": "llava:latest"}]}):
            with self.assertRaisesRegex(RuntimeError, "ollama pull qwen2.5vl:7b"):
                receipt_ocr.test_ollama("http://10.0.0.9:11434", "qwen2.5vl:7b")
            self.assertIn("installed", receipt_ocr.test_ollama("http://10.0.0.9:11434", "llava"))


class BenefitTest(PlanningBase):
    def test_fsa_claims_from_purchase_to_reimbursement(self):
        year = TODAY.year
        response = self.post(self.alex, "/benefits", name="Sam's Health FSA", kind="Health FSA", owner="2",
                             provider="WEX", starts=f"{year}-01-01", ends=f"{year}-12-31",
                             deadline=f"{year + 1}-03-31", election="3000")
        account = response.location
        self.assertTrue(account.startswith("/benefits/"))
        self.importing([(D(3), "CVS PHARMACY 112", "-40.00"), (D(3), "SAFEWAY 9", "-60.00"),
                        (D(2), "DR SMITH FAMILY MED", "-120.00")])
        page = self.get(self.alex, account).data.decode()
        self.assertRegex(page, r'value="entry:[a-f0-9]+" id="b\d+" checked aria-label="Include CVS PHARMACY 112"')
        self.assertRegex(page, r'value="entry:[a-f0-9]+" id="b\d+"  aria-label="Include DR SMITH FAMILY MED"')
        self.assertNotIn("SAFEWAY", page)  # groceries aren't offered
        items = re.findall(r'value="(entry:[a-f0-9]+)" id="b\d+"', page)
        with self.alex.session_transaction(base_url="https://localhost") as state:
            token = state["csrf"]
        self.alex.post(account + "/add", base_url="https://localhost", data={"csrf": token, "item": items})
        # A doctor's copay snapped on the phone with the FSA chosen.
        result = dict(is_receipt=True, payment=None, items=[], text="", tax=None, merchant="Bright Smile Dental",
                      purchased=D(1), total=3500, category="Health")
        with mock.patch.object(receipt_ocr, "read_receipt", return_value=(result, "Claude", None)):
            self.alex.post("/receipts", base_url="https://localhost", data={
                "csrf": token, "owner": "2", "benefit": account.rsplit("/", 1)[1], "file": (io.BytesIO(jpeg()), "d.jpg")})
        page = self.get(self.alex, account).data.decode()
        self.assertIn("$195.00", page)  # 40 + 120 + 35 to submit
        self.assertIn("Bright Smile Dental", page)
        self.assertIn("FSA / HRA claims to submit", self.get(self.alex, "/inbox").data.decode())
        packet = self.get(self.alex, account + "/print").data.decode()
        self.assertIn("Expenses to submit", packet)
        self.assertIn("$195.00", packet)
        lines = dict(re.findall(r'name="line" value="([a-f0-9]+)" form="claims" aria-label="Select ([^"]+)"', page))
        by_name = {v: k for k, v in lines.items()}
        # Only $25 of the pharmacy run was eligible.
        self.post(self.alex, f"{account}/line/{by_name['CVS PHARMACY 112']}", amount="25", claim_ref="")
        self.alex.post(account + "/status", base_url="https://localhost", data={
            "csrf": token, "status": "submitted", "claim_ref": "C-1001", "line": list(lines)})
        self.assertIn("claim C-1001", self.get(self.alex, account).data.decode())
        before = self.get(self.alex, f"/reports?start={D(10)}&end={D(0)}").data
        self.assertIn(b"$255.00", before)  # all spending still counts: 40 + 60 + 120 + 35
        self.alex.post(account + "/status", base_url="https://localhost", data={
            "csrf": token, "status": "reimbursed", "line": list(lines)})
        after = self.get(self.alex, f"/reports?start={D(10)}&end={D(0)}").data
        self.assertIn(b"$75.00", after)  # groceries 60 + the 15 of the pharmacy run that wasn't eligible
        csv = self.get(self.alex, account + "/export").data.decode()
        self.assertIn("CVS PHARMACY 112,Health,25.00,40.00,Reimbursed,C-1001,", csv)
        self.assertIn("Bright Smile Dental", csv)
        listing = self.get(self.alex, "/benefits").data.decode()
        self.assertIn("$180.00", listing)  # reimbursed
        self.assertIn("$2,820.00", listing)  # left of the 3,000 election


class AIHelpersTest(unittest.TestCase):
    service = dict(kind="ollama", name="Qwen", url="http://10.0.0.9:11434", model="qwen2.5vl:7b", secret=None)

    def test_retirement_deposits_are_never_income(self):
        answer = {"results": [{"i": 1, "category": "Income", "merchant": "401(k)"},
                              {"i": 2, "category": "Income", "merchant": "Acme"}]}
        with mock.patch.object(ai_helpers, "call_json", return_value=answer) as call:
            found = ai_helpers.suggest_categories(self.service, [("Employee Contribution BlackRock", 25999, "Retirement"),
                                                                 ("ACME PAYROLL", 250000, "Checking")])
        self.assertIn("[Retirement account]", call.call_args[0][1])
        self.assertEqual(found["Employee Contribution BlackRock"][0], "Transfer")
        self.assertEqual(found["ACME PAYROLL"][0], "Income")

    def test_category_suggestions_parse(self):
        answer = {"results": [{"i": 1, "category": "Dining", "merchant": "Blue Bottle Coffee"},
                              {"i": 2, "category": "Not a category", "merchant": "x"},
                              {"i": 9, "category": "Dining", "merchant": "out of range"}]}
        with mock.patch.object(ai_helpers, "call_json", return_value=answer) as call:
            found = ai_helpers.suggest_categories(self.service, [("SQ *BLUE BOTTLE COF", -650, "Checking"), ("ZZQ", -100, "Credit card")])
        self.assertEqual(found, {"SQ *BLUE BOTTLE COF": ("Dining", "Blue Bottle Coffee")})
        self.assertIn("1. SQ *BLUE BOTTLE COF (-$6.50)", call.call_args.args[1])

    def test_every_ollama_answer_is_capped(self):
        bodies = []

        def fake(url, path, body=None, token=None, timeout=150):
            bodies.append(body)
            return {"message": {"content": json.dumps({"results": [], "items": [], "understood": True,
                    "intent": "total", "measure": "spending", "start": "", "end": "", "compare_start": "",
                    "compare_end": "", "categories": [], "merchant": "", "account": "", "owner": "all",
                    "group_by": "category", "limit": 10})}}

        with mock.patch.object(receipt_ocr, "_ollama_request", side_effect=fake):
            ai_helpers.suggest_categories(self.service, [("A", -100, "Checking")] * 10)
            ai_helpers.check_eligibility(self.service, "Health FSA", "CVS", [{"description": "x", "amount": 1}] * 10)
            ai_helpers.interpret_question(self.service, "dining", TODAY, [], "Alex", "Sam")
        self.assertEqual([b["options"]["num_predict"] for b in bodies], [600, 700, 400])
        self.assertTrue(all(b["think"] is False for b in bodies))

    def test_runaway_answer_is_treated_as_no_answer(self):
        cut_off = {"message": {"content": '{"results": [{"i": 1, "category": "Dining", "merchant": "Blue Bottle Coffee Blue Bottle'}}
        with mock.patch.object(receipt_ocr, "_ollama_request", return_value=cut_off):
            with self.assertRaisesRegex(RuntimeError, "cut off"):
                ai_helpers.suggest_categories(self.service, [("SQ *BLUE BOTTLE", -650, "Checking")])
            with self.assertRaisesRegex(RuntimeError, "cut off"):  # Ask shows its friendly message, not a parse error
                ai_helpers.interpret_question(self.service, "dining", TODAY, [], "Alex", "Sam")

    def test_eligibility_and_amount(self):
        items = [{"description": "Ibuprofen 200mg", "amount": 899}, {"description": "Shampoo", "amount": 701},
                 {"description": "Bandages", "amount": 400}]
        answer = {"items": [{"i": 1, "eligible": True, "reason": "OTC medicine"},
                            {"i": 2, "eligible": False, "reason": "Toiletry"},
                            {"i": 3, "eligible": True, "reason": "First aid"}]}
        with mock.patch.object(ai_helpers, "call_json", return_value=answer):
            checked = ai_helpers.check_eligibility(self.service, "Health FSA", "CVS", items)
        self.assertEqual([c["eligible"] for c in checked], [True, False, True])
        self.assertEqual(ai_helpers.eligible_amount(checked, 2160, 160), 1299 + round(160 * 1299 / 2000))
        self.assertIsNone(ai_helpers.eligible_amount(checked + [{"description": "?", "amount": None,
                                                                 "eligible": True}], 2160, 0))


class AIBase(PlanningBase):
    def setUp(self):
        super().setUp()
        with mock.patch.object(receipt_ocr, "test_ollama", return_value="Connected"):
            self.post(self.alex, "/admin/verify", code=pyotp.TOTP(self.seeds["alex"]).at(int(time.time()) + 30))
            self.post(self.alex, "/admin/ai", kind="ollama", name="Qwen", url="http://10.0.0.9:11434",
                      model="qwen2.5vl:7b", key="")


class AISuggestionTest(AIBase):
    def test_inbox_suggestions_and_accept_all(self):
        found = {"SQ *BLUE BOTTLE COF 41": ("Dining", "Blue Bottle Coffee"), "TST* PAPA DELS": ("Dining", "Papa Del's")}
        with mock.patch.object(ai_helpers, "suggest_categories", return_value=found) as ask:
            self.importing([(D(2), "SQ *BLUE BOTTLE COF 41", "-6.50"), (D(1), "TST* PAPA DELS", "-31.00")])
        self.assertEqual(ask.call_args.args[0]["name"], "Qwen")
        inbox = self.get(self.alex, "/inbox").data.decode()
        self.assertIn("<strong>Blue Bottle Coffee</strong>", inbox)
        self.assertIn("AI: Dining", inbox)
        self.assertRegex(inbox, r'<option[^>]*\bselected\b[^>]*>Dining</option>')
        self.post(self.alex, "/inbox/accept-all", remember="1")
        self.assertIn("2 transactions from 2 merchants categorized. 2 rules saved", self.get(self.alex, "/inbox").data.decode())
        self.assertRegex(self.get(self.alex, self.card).data.decode(), r'<option[^>]*\bselected\b[^>]*>Dining')

    def test_same_merchant_across_months_is_one_row_and_always_is_retroactive(self):
        wf = "PURCHASE AUTHORIZED ON {d} BRIGHT SUDS 555-0100 IL S00000000000{n} CARD 0000"
        with mock.patch.object(ai_helpers, "suggest_categories", return_value={}):
            self.importing([(months_ago(2, 4), wf.format(d="08/04", n="1111"), "-12.00"),
                            (months_ago(1, 4), wf.format(d="09/04", n="2222"), "-12.00"),
                            (D(1), wf.format(d="10/04", n="3333"), "-14.00"),
                            (D(1), "PayPal Transfer PAYPAL TRANSFER 261012 1053696688374 SAM RIVERA", "-50.00"),
                            (D(2), "PayPal Transfer PAYPAL TRANSFER 261006 1053577118979 SAM RIVERA", "-25.00")])
        inbox = self.get(self.alex, "/inbox").data.decode()
        self.assertEqual(inbox.count("<strong>Bright Suds</strong>"), 1)
        self.assertIn("3 transactions across 3 descriptions", inbox)
        self.assertIn("2 merchants", inbox)
        self.post(self.alex, "/inbox/categorize", group="bright suds", category="Auto & maintenance", remember="1")
        inbox = self.get(self.alex, "/inbox").data.decode()
        self.assertIn("3 transactions set to Auto &amp; maintenance. Future and past transactions containing", inbox)
        self.assertNotIn("Bright Suds", inbox)
        # A new month's charge is categorized on import by the saved rule.
        with mock.patch.object(ai_helpers, "suggest_categories", return_value={}):
            self.importing([(D(0), wf.format(d="11/04", n="4444"), "-12.00")])
        self.assertNotIn("Bright Suds", self.get(self.alex, "/inbox").data.decode())
        self.assertIn("bright suds", self.get(self.alex, "/rules").data.decode())

    def test_ai_failure_never_breaks_import(self):
        with mock.patch.object(ai_helpers, "suggest_categories", side_effect=RuntimeError("down")):
            self.importing([(D(1), "MYSTERY SHOP 7", "-12.00")])
        self.assertIn(b"MYSTERY SHOP 7", self.get(self.alex, self.card).data)
        self.assertIn(b"Suggest categories (1)", self.get(self.alex, "/inbox").data)

    def test_fsa_receipt_eligible_amount(self):
        year = TODAY.year
        account = self.post(self.alex, "/benefits", name="FSA", kind="Health FSA", owner="2", provider="",
                            starts=f"{year}-01-01", ends=f"{year}-12-31", deadline=f"{year + 1}-03-31",
                            election="").location
        result = dict(is_receipt=True, payment=None, text="", tax=0, merchant="CVS", purchased=D(1), total=1600,
                      category="Health", items=[{"description": "Ibuprofen", "amount": 900},
                                                {"description": "Shampoo", "amount": 700}])
        checked = [dict(result["items"][0], eligible=True, reason="OTC medicine"),
                   dict(result["items"][1], eligible=False, reason="Toiletry")]
        with mock.patch.object(receipt_ocr, "read_receipt", return_value=(result, "Qwen", None)), \
                mock.patch.object(ai_helpers, "check_eligibility", return_value=checked):
            self.post(self.alex, "/receipts", owner="2", benefit=account.rsplit("/", 1)[1],
                      file=(io.BytesIO(jpeg()), "cvs.jpg"))
        page = self.get(self.alex, account).data.decode()
        self.assertIn("1 of 2 items eligible", page)
        self.assertIn("$9.00", page)
        self.assertIn("of $16.00", page)


class AskTest(AIBase):
    def spec(self, **values):
        base = dict(understood=True, intent="total", measure="spending", start=D(40), end=D(0), compare_start="",
                    compare_end="", categories=[], merchant="", account="", owner="all", group_by="category", limit=10)
        base.update(values)
        return base

    def ask(self, **values):
        with mock.patch.object(ai_helpers, "call_json", return_value=self.spec(**values)):
            return self.get(self.alex, "/ask?q=test+question").data.decode()

    def load(self):
        with mock.patch.object(ai_helpers, "suggest_categories", return_value={"AMZN Mktp US*2K45": ("Shopping", "Amazon")}):
            self.importing([(D(35), "CHIPOTLE 22", "-20.00"), (D(5), "CHIPOTLE 22", "-30.00"), (D(4), "SAFEWAY 1", "-80.00"),
                            (D(3), "AMZN Mktp US*2K45", "-45.00"), (D(2), "ACME CORP PAYROLL", "3000.00"),
                            (D(1), "PAYMENT THANK YOU", "500.00")])

    def test_total_breakdown_largest_and_list(self):
        self.load()
        page = self.ask(categories=["Dining"])
        self.assertIn("You spent $50.00 on Dining from", page)
        self.assertIn("across 2 transactions", page)
        self.assertIn("category=Dining", page)  # Open in Reports carries the filters
        page = self.ask(intent="breakdown")
        self.assertIn("You spent $175.00 from", page)  # transfer and income left out
        self.assertIn("By category", page)
        # "Where did my money go": the category links open the same accounts the answer counted.
        self.post(self.alex, "/accounts", name="Alex card", owner="1", kind="Credit card", institution="Citi",
                  opened=D(60), opening="0")
        mine = self.app_rows("SELECT id FROM account WHERE name='Alex card'")[0]["id"]
        self.post(self.alex, f"/accounts/{mine}/entry", posted=D(3), memo="TACO SHOP", amount="-12.00", category="Dining")
        page = self.ask(intent="breakdown", owner="mine")
        self.assertIn("You spent $12.00 from", page)
        dining = re.search(r'href="([^"]*category=Dining[^"]*)"', page).group(1)
        self.assertIn("view=mine", dining)
        page = self.ask(intent="largest", limit=2)
        self.assertIn("The 2 largest purchases", page)
        largest = page[page.index("<h2>Largest</h2>"):]
        largest = largest[:largest.index("</section>")]
        self.assertLess(largest.index("Safeway"), largest.index("Amzn Mktp"))
        self.assertNotIn("Chipotle", largest)
        page = self.ask(intent="transactions", merchant="Amazon")
        self.assertIn("at Amazon", page)  # matched through the AI's clean merchant name
        self.assertIn("$45.00", page)
        page = self.ask(measure="income")
        self.assertIn("You received $3,000.00 in income", page)
        report = self.get(self.alex, f"/reports?start={D(40)}&end={D(0)}&q=amazon").data.decode()
        self.assertIn("“amazon”", report)
        self.assertIn("$45.00", report)
        self.assertNotIn("SAFEWAY", report)

    def test_delivery_app_orders_group_under_the_app(self):
        self.assertEqual({merchant_key(m) for m in (
            "PURCHASE AUTHORIZED ON 11/02 DD *DOORDASH CHIPO 855-973-1040 CA S000000000000001 CARD 0000",
            "PURCHASE AUTHORIZED ON 11/07 DOORDASH*11/07-2 O 855-973-1040 CA S000000000000002 CARD 0000")}, {"DoorDash"})
        self.assertEqual(merchant_key("UBER *EATS PENDING"), "Uber Eats")
        self.assertEqual(merchant_key("UBER *TRIP HELP.UBER.COM"), "Uber Trip")  # rides aren't food delivery
        self.assertNotEqual(merchant_key("ADD *PAYMENT 4421"), "DoorDash")
        # Bank transfers are named by where the money went, so they can be told apart.
        self.assertEqual(merchant_key("Transfer to Venmo VENMO PAYMENT 261020 1234567890 ALEX"), "Transfer to Venmo")
        self.assertEqual(merchant_key("ONLINE TRANSFER REF #IB03R9HGKM TO WELLS FARGO REFLECT VISA CARD XXXXX1234 ON 10/22"),
                         "Transfer to Wells Fargo Reflect")
        self.assertEqual(merchant_key("Online Transfer to Campbell J, On 11/27/26 ONLINE TRANSFER TO CAMPBELL J"),
                         "Transfer to Campbell J")

    def test_compare_and_errors(self):
        self.load()
        page = self.ask(intent="compare", categories=["Dining"], start=D(10), end=D(0), compare_start=D(40),
                        compare_end=D(30))
        self.assertIn("You spent $30.00 on Dining in", page)
        self.assertIn("up $10.00 (50%) from $20.00", page)
        self.assertIn("What changed", page)
        with mock.patch.object(ai_helpers, "call_json", return_value=self.spec(understood=False)):
            page = self.get(self.alex, "/ask?q=what+is+the+capital+of+france").data.decode()
        self.assertIn("doesn&#39;t look like a question about your household", page)
        with mock.patch.object(ai_helpers, "call_json", side_effect=RuntimeError("down")):
            page = self.get(self.alex, "/ask?q=dining").data.decode()
        self.assertIn("Qwen couldn&#39;t answer just now", page)
        self.assertIn("Recent questions", page)
        self.assertIn("Ask about your money", self.get(self.alex, "/").data.decode())


class SummaryTest(AIBase):
    def load(self):
        first = TODAY.replace(day=1)
        prev = (first - timedelta(days=1)).replace(day=1)
        with mock.patch.object(ai_helpers, "suggest_categories", return_value={}):
            self.importing([(prev.isoformat(), "SAFEWAY 1", "-100.00"), (first.isoformat(), "SAFEWAY 2", "-150.00"),
                            (first.isoformat(), "CHIPOTLE 9", "-40.00"), (first.isoformat(), "ACME PAYROLL", "1000.00")])

    def test_plain_summary_is_always_there(self):
        self.load()
        page = self.get(self.alex, "/").data.decode()
        month = TODAY.strftime("%B")
        self.assertIn(f"{month} so far", page)
        self.assertIn(f"You&#39;ve spent $190.00 so far in {month}, 90% more than the same days last month.", page)
        self.assertIn("Groceries is the biggest category at $150.00.", page)
        self.assertIn("81% of this month&#39;s income is left after spending.", page)
        self.assertIn("Plain summary from your numbers", page)

    def test_overview_leads_with_good_news(self):
        first = TODAY.replace(day=1)
        prev = (first - timedelta(days=1)).replace(day=1)
        with mock.patch.object(ai_helpers, "suggest_categories", return_value={}):
            self.importing([(prev.isoformat(), "SAFEWAY 1", "-300.00"), (first.isoformat(), "SAFEWAY 2", "-100.00"),
                            (first.isoformat(), "ACME PAYROLL", "1000.00"),
                            (first.isoformat(), "ONLINE PAYMENT THANK YOU", "250.00")])
        page = self.get(self.alex, "/").data.decode()
        month = TODAY.strftime("%B")
        self.assertIn("Hi, Alex", page)
        self.assertIn("You&#39;ve spent $200.00 less than the same days last month.", page)
        self.assertIn("You&#39;ve kept $900.00 of this month&#39;s income so far.", page)
        self.assertIn("Groceries is $200.00 lower than the same days last month.", page)
        self.assertIn("$250.00 paid toward cards and loans this month.", page)
        self.assertIn(f"Nice work: you&#39;ve spent $100.00 so far in {month}, 67% less than the same days last month.", page)
        # Debt is still there, but folded away rather than the first thing you see.
        self.assertNotIn("Outstanding debt", page)
        self.assertIn('<details class="debt-fold">', page)

        # A month that's running higher leads with what's going right, and says the rest gently.
        with mock.patch.object(ai_helpers, "suggest_categories", return_value={}):
            self.importing([(first.isoformat(), "SAFEWAY 3", "-400.00")])
        page = self.get(self.alex, "/").data.decode()
        self.assertIn("<h2>You&#39;ve kept $500.00 of this month&#39;s income so far.</h2>", page)
        self.assertIn("Spending is $200.00 above the same days last month", page)
        self.assertIn("Every day is a fresh start.", page)

    def test_ai_summary_checked_cached_and_replaced_when_stale(self):
        self.load()
        good = {"summary": "You've spent $190.00 so far, up 90% on last month, with Groceries at $150.00 the biggest part."}
        with mock.patch.object(ai_helpers, "call_json", return_value=good):
            self.post(self.alex, "/summary/refresh")
        page = self.get(self.alex, "/").data.decode()
        self.assertIn("with Groceries at $150.00 the biggest part.", page)
        self.assertIn("Written by Qwen from your numbers", page)
        invented = {"summary": "You've spent about $200, roughly 95% more than last month."}
        with mock.patch.object(ai_helpers, "call_json", return_value=invented):
            self.post(self.alex, "/summary/refresh")
        page = self.get(self.alex, "/").data.decode()
        self.assertIn("Kept the plain summary: The AI&#39;s summary used numbers that aren&#39;t in your data", page)
        self.assertNotIn("about $200", page)
        self.assertIn("with Groceries at $150.00 the biggest part.", page)  # the earlier checked version stays
        with mock.patch.object(ai_helpers, "suggest_categories", return_value={}):
            self.importing([(TODAY.isoformat(), "SHELL OIL 4", "-30.00")])
        page = self.get(self.alex, "/").data.decode()
        self.assertNotIn("the biggest part.", page)  # numbers changed, so the old write-up is withdrawn
        self.assertIn("New transactions since the last write-up", page)

    def test_nightly_command(self):
        self.load()
        with mock.patch.object(ai_helpers, "call_json", return_value={"summary": "You've spent $190.00 so far."}):
            result = self.runner.invoke(args=["summarize"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("You've spent $190.00 so far.", result.output)


class FundTest(PlanningBase):
    def test_gift_fund_keeps_regular_cash_flow_honest(self):
        self.post(self.alex, "/accounts", name="Sam Checking", owner="2", kind="Checking", institution="Wells Fargo",
                  opened=months_ago(3, 1), opening="1000")
        self.post(self.alex, "/accounts", name="Way2Save", owner="0", kind="Savings", institution="Wells Fargo",
                  opened=months_ago(3, 1), opening="0")
        page = self.get(self.alex, "/accounts").data.decode()
        checking = re.search(r'href="(/accounts/[a-f0-9]+)">Sam Checking', page).group(1)
        savings = re.search(r'href="(/accounts/[a-f0-9]+)">Way2Save', page).group(1)
        day = TODAY.replace(day=1).isoformat()

        def load(account, lines):
            payload = ("Date,Description,Amount,ID\n" + "".join(f"{d},{m},{a},{i}\n" for i, (d, m, a) in enumerate(lines))).encode()
            with mock.patch.object(ai_helpers, "suggest_categories", return_value={}):
                self.upload(self.alex, account + "/import", payload, reference="ID")
        load(checking, [(day, "eDeposit in Branch 1601 W PARMER LN AUSTIN TX", "25000.00"),
                        (day, "Online Transfer to Rivera S WAY2SAVE SAVINGS", "-25000.00"),
                        (day, "ONLINE TRANSFER FROM RIVERA S WAY2SAVE SAVINGS", "4500.00"),
                        (day, "Check #1725 CHECK", "-4499.00"), (day, "ACME PAYROLL", "3000.00"),
                        (day, "SAFEWAY 1", "-200.00")])
        load(savings, [(day, "ONLINE TRANSFER FROM RIVERA S EVERYDAY CHECKING", "25000.00"),
                       (day, "Online Transfer to Rivera S EVERYDAY CHECKING", "-4500.00")])
        check = self.get(self.alex, checking).data.decode()
        flow = f"/cashflow?preset=month"
        self.assertIn("$4,699.00", self.get(self.alex, flow).data.decode())  # the check makes the month look bad
        funds = self.get(self.alex, "/funds").data.decode()
        deposit = re.search(r'<option value="([a-f0-9]+)">[^<]*\$25,000.00 · Sam Checking', funds).group(1)
        self.assertNotIn("$25,000.00 · Way2Save", funds)  # the savings side of the move isn't new money
        fund = self.post(self.alex, "/funds", name="Gift from Mom and Dad", source=deposit, extra="", notes="",
                         label_gift="1").location
        page = self.get(self.alex, fund).data.decode()
        entry = re.search(r'name="entry" value="([a-f0-9]+)" id="f\d+" aria-label="Paid from fund: Check #1725', page).group(1)
        self.post(self.alex, fund + "/add", entry=entry)
        page = self.get(self.alex, fund).data.decode()
        self.assertIn("$20,501.00", page)  # 25,000 received - 4,499 spent
        flow = self.get(self.alex, flow).data.decode()
        self.assertIn("$200.00", flow)  # only regular spending remains
        self.assertNotIn("$4,699.00", flow)
        self.assertIn("$4,499.00 was paid from", flow)
        self.assertIn("$4,499.00 was paid from funds and isn&#39;t counted.", self.get(self.alex, "/").data.decode())
        report = self.get(self.alex, f"/reports?start={day}&end={TODAY.isoformat()}").data.decode()
        self.assertIn("$4,499.00 paid from funds not included", report)
        self.assertNotIn("Check #1725", report)
        report = self.get(self.alex, f"/reports?start={day}&end={TODAY.isoformat()}&funds=1").data.decode()
        self.assertIn("From Gift from Mom and Dad", report)
        self.assertRegex(self.get(self.alex, checking).data.decode(), r'<option[^>]*\bselected\b[^>]*>Gift\ received</option>')

        # A check only says "Check #1725": give it a description. Importing the same file again still works.
        link = re.search(r'href="(/accounts/[a-f0-9]+/entry/[a-f0-9]+)[^"]*"[^>]*>Check #1725', self.get(self.alex, checking).data.decode()).group(1)
        self.post(self.alex, link + "/describe", memo="Down payment  for the house", **{"from": "entry"})
        page = self.get(self.alex, link).data.decode()
        self.assertIn("<h1>Down payment for the house</h1>", page)
        self.assertIn("Bank: Check #1725 CHECK", page)
        self.assertIn("Down payment for the house", self.get(self.alex, checking).data.decode())
        load(checking, [(day, "eDeposit in Branch 1601 W PARMER LN AUSTIN TX", "25000.00"),
                        (day, "Online Transfer to Rivera S WAY2SAVE SAVINGS", "-25000.00"),
                        (day, "ONLINE TRANSFER FROM RIVERA S WAY2SAVE SAVINGS", "4500.00"),
                        (day, "Check #1725 CHECK", "-4499.00")])
        self.assertNotIn("different data", self.get(self.alex, checking).data.decode())
        self.assertIn("Down payment for the house", self.get(self.alex, checking).data.decode())

        # A new check for the inspector: describe it and pay it from the fund, right on its own page.
        self.post(self.alex, checking + "/entry", posted=day, memo="Check #1042 CHECK", amount="-380.00", category="Housing")
        link = re.search(r'href="(/accounts/[a-f0-9]+/entry/[a-f0-9]+)[^"]*"[^>]*>Check #1042', self.get(self.alex, checking).data.decode()).group(1)
        page = self.get(self.alex, link).data.decode()
        self.assertIn("Paid from a fund", page)
        fund_id = fund.rsplit("/", 1)[1]
        self.post(self.alex, link + "/describe", memo="Home inspection", **{"from": "entry"})
        self.post(self.alex, link + "/fund", fund=fund_id, **{"from": "entry"})
        page = self.get(self.alex, link).data.decode()
        self.assertIn("From Gift from Mom and Dad", page)
        self.assertIn("$20,121.00", self.get(self.alex, fund).data.decode())  # 20,501 - 380
        self.assertIn("Home inspection", self.get(self.alex, fund).data.decode())
        # Clearing the box puts the bank's description back; "regular spending" takes it out of the fund.
        self.post(self.alex, link + "/describe", memo="", **{"from": "entry"})
        self.post(self.alex, link + "/fund", fund="", **{"from": "entry"})
        page = self.get(self.alex, link).data.decode()
        self.assertNotIn("Bank: ", page)
        self.assertNotIn("From Gift from Mom and Dad", page)
        self.assertIn("$20,501.00", self.get(self.alex, fund).data.decode())
        # The deposit a fund started with can't also be paid from it.
        source = re.search(r'href="(/accounts/[a-f0-9]+/entry/[a-f0-9]+)[^"]*"[^>]*>eDeposit', self.get(self.alex, checking).data.decode()).group(1)
        self.assertNotIn("Paid from a fund", self.get(self.alex, source).data.decode())


class ForecastMathTest(unittest.TestCase):
    ITEMS = [dict(kind="stop", name="Rent", amount=200000, every="month", starts="2027-02", ends=None, final=80000),
             dict(kind="cost", name="Mortgage", amount=260000, every="month", starts="2027-02", ends=None),
             dict(kind="cost", name="Home insurance", amount=120000, every="year", starts="2027-03", ends=None),
             dict(kind="income", name="Bonus", amount=500000, every="once", starts="2027-02", ends=None),
             dict(kind="cost", name="Movers", amount=150000, every="once", starts="2027-01", ends=None)]

    def test_months_apply_each_change_when_it_happens(self):
        months = {m["key"]: m for m in forecast(800000, 600000, self.ITEMS, "2026-12", 16)}
        self.assertEqual((months["2026-12"]["income"], months["2026-12"]["spending"]), (800000, 600000))
        self.assertEqual(months["2027-01"]["spending"], 750000)  # movers, rent still full
        # February: rent is prorated (paid 800 instead of 2,000), mortgage starts, bonus arrives.
        self.assertEqual(months["2027-02"]["spending"], 600000 - 200000 + 80000 + 260000)
        self.assertEqual(months["2027-02"]["income"], 1300000)
        self.assertEqual(months["2027-03"]["spending"], 600000 - 200000 + 260000 + 120000)  # yearly insurance
        self.assertEqual(months["2027-04"]["spending"], 660000)
        self.assertEqual(months["2028-03"]["spending"], 780000)  # insurance again a year later
        self.assertEqual(months["2027-01"]["running"], 200000 + 50000)
        self.assertEqual([c["item"]["name"] for c in months["2027-02"]["changes"]], ["Rent", "Mortgage", "Bonus"])

    def test_settled_month_spreads_yearly_costs_and_skips_one_time(self):
        settled = forecast_settled(800000, 600000, self.ITEMS)
        self.assertEqual(settled["key"], "2027-03")
        self.assertEqual(settled["income"], 800000)
        self.assertEqual(settled["spending"], 600000 - 200000 + 260000 + 10000)
        self.assertEqual(settled["left"], 130000)

    def test_ended_changes_drop_out(self):
        items = [dict(kind="cost", name="Daycare", amount=100000, every="month", starts="2027-01", ends="2027-06"),
                 dict(kind="stop", name="Gym", amount=5000, every="month", starts="2027-02", ends="2027-03")]
        months = {m["key"]: m for m in forecast(0, 0, items, "2027-01", 8)}
        self.assertEqual(months["2027-06"]["spending"], 100000)
        self.assertEqual(months["2027-07"]["spending"], 0)
        self.assertEqual(months["2027-03"]["spending"], 100000 - 5000)
        self.assertEqual(months["2027-04"]["spending"], 100000)  # the gym is back
        self.assertEqual([i["name"] for i in months["2027-04"]["ended"]], ["Gym"])
        self.assertEqual([i["name"] for i in months["2027-07"]["ended"]], ["Daycare"])
        self.assertEqual([c["new"] for c in months["2027-02"]["changes"]], [False, True])
        once = forecast(0, 0, [dict(kind="cost", name="Movers", amount=1, every="once", starts="2027-01")], "2027-01", 3)
        self.assertEqual(once[1]["ended"], [])
        self.assertEqual(forecast_settled(0, 0, items)["spending"], 0)


class ForecastPageTest(PlanningBase):
    def test_plan_ahead_from_start_to_bill(self):
        for n in (3, 2, 1):
            self.importing([(months_ago(n, 1), "ACME PAYROLL", "6000.00"), (months_ago(n, 2), "SAFEWAY 1", "-1000.00")])
        self.assertIn(b"No plans yet", self.get(self.alex, "/ahead").data)
        response = self.post(self.alex, "/ahead", name="Moving into the house")
        plan = response.headers["Location"].rsplit("/", 1)[1]
        first = add_months(TODAY.replace(day=1), 2).isoformat()[:7]
        url = f"/ahead/{plan}"
        self.post(self.alex, url + "/add", kind="stop", name="Rent", amount="2,000", every="once",
                  starts=first, final="800")
        self.post(self.alex, url + "/add", kind="cost", name="Mortgage", amount="2600", every="month",
                  starts=first, estimate="1", note="Loan estimate")
        self.post(self.alex, url + "/add", kind="income", name="Bonus", amount="5000", every="once", starts=first)
        self.post(self.alex, url + "/add", kind="cost", name="", amount="10", every="month", starts=first)
        self.post(self.alex, url + "/add", kind="cost", name="Way out", amount="10", every="month", starts="1999-01")
        items = self.app_rows("SELECT name, kind, amount, every, final, estimate FROM forecast_item ORDER BY name")
        self.assertEqual([(i["name"], i["kind"], i["amount"], i["every"], i["final"], i["estimate"]) for i in items],
                         [("Bonus", "income", 500000, "once", None, 0), ("Mortgage", "cost", 260000, "month", None, 1),
                          ("Rent", "stop", 200000, "month", 80000, 0)])
        html = self.get(self.alex, url).data.decode()
        self.assertIn("Moving into the house", html)
        self.assertIn("Estimate", html)
        self.assertIn("last payment $800.00", html)
        self.assertIn("Income</dt><dd class=\"amount\">$6,000.00", html)
        # Settled: income 6,000, spending 1,000 - 2,000 + 2,600 = 1,600, so 4,400 left (600 less than now).
        self.assertIn("$4,400.00", html)
        self.assertIn("−$600.00", html)
        self.assertIn("Bonus +$5,000.00", html)
        # The mortgage number moves: update it in place.
        mortgage = self.app_rows("SELECT id FROM forecast_item WHERE name='Mortgage'")[0]["id"]
        self.post(self.alex, f"{url}/item/{mortgage}/edit", name="Mortgage", amount="2450", every="month",
                  starts=first, ends="", note="After closing")
        row = self.app_rows("SELECT amount, estimate, note FROM forecast_item WHERE id=?", (mortgage,))[0]
        self.assertEqual((row["amount"], row["estimate"], row["note"]), (245000, 0, "After closing"))
        self.assertIn("$4,550.00", self.get(self.alex, url).data.decode())
        # Nothing real changed: no bills, no entries.
        self.assertEqual(self.app_rows("SELECT * FROM bill"), [])
        # When it's real, turn the mortgage into a bill.
        checking = self.card.rsplit("/", 1)[1]
        self.post(self.alex, f"{url}/item/{mortgage}/bill", account=checking, day="5")
        self.assertEqual([(b["name"], b["amount"], b["due"], b["cadence"]) for b in self.app_rows("SELECT * FROM bill")],
                         [("Mortgage", 245000, first + "-05", "Monthly")])
        self.assertIn("In Bills", self.get(self.alex, url).data.decode())
        # Copy to compare, then delete the original.
        self.post(self.alex, url + "/copy")
        self.assertEqual(len(self.app_rows("SELECT * FROM forecast")), 2)
        self.assertEqual(len(self.app_rows("SELECT * FROM forecast_item")), 6)
        self.post(self.alex, url + "/delete")
        self.assertEqual([f["name"] for f in self.app_rows("SELECT name FROM forecast")], ["Moving into the house (copy)"])
        self.assertIn(b"Moving into the house (copy)", self.get(self.alex, "/ahead").data)
        self.assertEqual(self.get(self.alex, url).status_code, 404)


class ForecastStopTest(PlanningBase):
    def test_stop_picked_from_bills(self):
        checking = self.card.rsplit("/", 1)[1]
        self.post(self.alex, "/bills", account=checking, name="Bright Park Apartments", amount="1985.40",
                  due=add_months(TODAY, 1).isoformat(), cadence="Monthly")
        plan = self.post(self.alex, "/ahead", name="Move").headers["Location"].rsplit("/", 1)[1]
        html = self.get(self.alex, f"/ahead/{plan}").data.decode()
        pick = re.search(r'<option value="(Bright Park Apartments::\d+)"', html).group(1)
        first = add_months(TODAY.replace(day=1), 2).isoformat()[:7]
        # Exactly what the browser sends: every field, blanks included, with the hidden "How often" left as is.
        response = self.post(self.alex, f"/ahead/{plan}/add", kind="stop", pick=pick, name="", amount="", every="month",
                             starts=first, ends="", final="950", note="")
        self.assertEqual(response.status_code, 302)
        rows = self.app_rows("SELECT kind, name, amount, final, starts FROM forecast_item")
        self.assertEqual([(r["kind"], r["name"], r["amount"], r["final"], r["starts"]) for r in rows],
                         [("stop", "Bright Park Apartments", 198540, 95000, first)])
        # Typing the name of something you pay now, without an amount, uses its amount too.
        self.post(self.alex, f"/ahead/{plan}/add", kind="stop", pick="", name="bright park apartments", amount="",
                  every="month", starts=first, ends="", final="", note="")
        self.assertEqual(len(self.app_rows("SELECT * FROM forecast_item")), 2)
        # A mistake is shown next to the form, and what was typed is kept.
        response = self.post(self.alex, f"/ahead/{plan}/add", kind="cost", name="Mortgage", amount="", every="month",
                             starts=first, ends="", final="", note="From the estimate")
        self.assertTrue(response.headers["Location"].endswith("#add"), response.headers["Location"])
        html = self.get(self.alex, response.headers["Location"].split("localhost")[-1]).data.decode()
        self.assertIn("Enter the amount", html)
        self.assertIn('value="Mortgage"', html)
        self.assertIn('value="From the estimate"', html)


class TaxMathTest(unittest.TestCase):
    def test_home_office_both_methods(self):
        office = home_office(150, 1500, 12, 600000)
        self.assertEqual((office["simplified"], office["regular"], office["better"], office["amount"]),
                         (75000, 60000, "simplified", 75000))
        # Simplified stops at 300 square feet; part of a year counts that share of both.
        office = home_office(400, 2000, 6, 3000000)
        self.assertEqual((office["simplified"], office["regular"], office["better"]), (75000, 300000, "regular"))
        self.assertIsNone(home_office(0, 1500, 12, 100))
        self.assertIsNone(home_office(150, 0, 12, 100)["regular"])

    def test_deductible_share_and_meals(self):
        self.assertEqual(tax_deductible(10000, "business", "Phone & internet", 50), 5000)
        self.assertEqual(tax_deductible(6000, "business", "Meals", 100), 3000)
        self.assertEqual(tax_deductible(6000, "charity", "", 100), 6000)


class TaxPageTest(PlanningBase):
    def test_mark_business_expenses_and_total_the_year(self):
        today = TODAY.isoformat()
        year = TODAY.year
        self.importing([(today, "STAPLES 0042", "-45.00"), (today, "STAPLES 0042", "-20.00"),
                        (today, "VERIZON WIRELESS", "-100.00"), (today, "OLIVE GARDEN 12", "-60.00"),
                        (today, "BRIGHT POWER CO", "-80.00")])
        ids = {r["memo"] + str(r["amount"]): r["id"] for r in self.app_rows("SELECT id, memo, amount FROM entry")}
        page = f"/taxes?year={year}"
        self.assertIn("Nothing marked yet", self.get(self.alex, page).data.decode())
        # Search finds it; "every purchase" marks the other Staples visit too.
        html = self.get(self.alex, page + "&q=staples").data.decode()
        self.assertEqual(html.count('name="entry"'), 2)
        self.post(self.alex, "/taxes/mark", entry=ids["STAPLES 0042-4500"], kind="business", type="Supplies",
                  share="100", every="1", back=page)
        self.post(self.alex, "/taxes/mark", entry=ids["VERIZON WIRELESS-10000"], kind="business",
                  type="Phone & internet", share="50%", back=page)
        self.post(self.alex, "/taxes/mark", entry=ids["OLIVE GARDEN 12-6000"], kind="business", type="Meals", back=page)
        response = self.post(self.alex, "/taxes/mark", entry=ids["BRIGHT POWER CO-8000"], kind="business",
                             type="Other", share="150", back=page)
        self.assertIn("1 to 100", self.get(self.alex, response.headers["Location"].split("localhost")[-1]).data.decode())
        self.post(self.alex, f"/taxes/{year}/settings", office_sqft="150", home_sqft="1,500", office_months="12",
                  miles="100", mile_rate="70", notes="Back bedroom")
        self.post(self.alex, f"/taxes/{year}/extra", kind="mortgage_interest", name="Lender 1098", amount="6,000")
        self.post(self.alex, f"/taxes/{year}/extra", kind="charity", name="Cash at church", amount="200")
        self.post(self.alex, f"/taxes/{year}/extra", kind="charity", name="Nothing", amount="-5")
        self.assertEqual(len(self.app_rows("SELECT * FROM tax_extra")), 2)
        html = self.get(self.alex, page).data.decode()
        # 65 Staples + half of 100 Verizon + half of 60 meals = 145; office 150 sq ft x $5 = 750; 100 miles at 70c = 70.
        self.assertIn("965.00", html)
        self.assertIn("145.00", html)
        self.assertIn("750.00", html)
        self.assertIn("6,200.00", html)  # mortgage interest and charity
        csv_text = self.get(self.alex, f"/taxes/{year}/export").data.decode()
        self.assertIn("Supplies", csv_text)
        self.assertIn("Home office, simplified method", csv_text)
        self.assertIn("Home office, regular method", csv_text)
        self.assertIn("Business mileage", csv_text)
        # The transaction page shows the mark and can take it off.
        account = self.card.rsplit("/", 1)[1]
        verizon = ids["VERIZON WIRELESS-10000"]
        self.assertIn("For taxes · Business expense", self.get(self.alex, f"{self.card}/entry/{verizon}").data.decode())
        self.post(self.alex, "/taxes/mark", entry=verizon, kind="", back=f"/accounts/{account}/entry/{verizon}")
        self.assertEqual(self.app_rows("SELECT * FROM tax_mark WHERE entry=?", (verizon,)), [])
        self.assertIn("915.00", self.get(self.alex, page).data.decode())
        # A purchase can be left out of its merchant's rule.
        other = next(i for k, i in ids.items() if k == "STAPLES 0042-2000")
        self.post(self.alex, "/taxes/mark", entry=other, kind="none", back=page)
        self.assertIn("895.00", self.get(self.alex, page).data.decode())
        self.assertEqual(self.get(self.alex, "/taxes?year=1990").status_code, 200)
        self.assertEqual(self.get(self.alex, "/taxes/1990/export").status_code, 404)


class SoftPasskey:
    """A software passkey that answers the browser API the way a phone does (P-256, no attestation)."""
    def __init__(self, origin="https://localhost", rp_id="localhost"):
        from cryptography.hazmat.primitives.asymmetric import ec
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.id = os.urandom(16)
        self.origin, self.rp_id = origin, rp_id

    @staticmethod
    def b64(data):
        import base64
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode()

    @staticmethod
    def options(html):
        import html as markup
        return json.loads(markup.unescape(re.search(r'data-options="([^"]+)"', html).group(1)))

    def client_data(self, kind, options):
        return json.dumps({"type": kind, "challenge": options["challenge"], "origin": self.origin,
                           "crossOrigin": False}).encode()

    def create(self, options):
        import cbor2
        numbers = self.key.public_key().public_numbers()
        cose = cbor2.dumps({1: 2, 3: -7, -1: 1, -2: numbers.x.to_bytes(32, "big"), -3: numbers.y.to_bytes(32, "big")})
        auth = (hashlib.sha256(self.rp_id.encode()).digest() + bytes([0x45]) + (0).to_bytes(4, "big") + bytes(16)
                + len(self.id).to_bytes(2, "big") + self.id + cose)
        attestation = cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": auth})
        return json.dumps({"id": self.b64(self.id), "rawId": self.b64(self.id), "type": "public-key",
                           "clientExtensionResults": {},
                           "response": {"clientDataJSON": self.b64(self.client_data("webauthn.create", options)),
                                        "attestationObject": self.b64(attestation), "transports": ["internal"]}})

    def get(self, options):
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec
        client = self.client_data("webauthn.get", options)
        auth = hashlib.sha256(self.rp_id.encode()).digest() + bytes([0x05]) + (0).to_bytes(4, "big")
        signature = self.key.sign(auth + hashlib.sha256(client).digest(), ec.ECDSA(hashes.SHA256()))
        return json.dumps({"id": self.b64(self.id), "rawId": self.b64(self.id), "type": "public-key",
                           "clientExtensionResults": {},
                           "response": {"clientDataJSON": self.b64(client), "authenticatorData": self.b64(auth),
                                        "signature": self.b64(signature)}})


class PasskeyTest(AdminBase):
    def test_passkey_replaces_the_code(self):
        self.enroll(self.alex, "alex")
        phone = SoftPasskey()
        page = self.get(self.alex, "/account/settings").data.decode()
        self.assertIn("Add a passkey", page)
        answer = phone.create(phone.options(page))
        self.post(self.alex, "/account/settings", action="passkey-add", name="Test phone", credential=answer)
        self.assertEqual([r["name"] for r in self.app_rows("SELECT name FROM passkey")], ["Test phone"])
        # The same answer can't be used twice: its challenge is gone.
        self.post(self.alex, "/account/settings", action="passkey-add", name="Again", credential=answer)
        self.assertEqual(len(self.app_rows("SELECT * FROM passkey")), 1)

        # Signing in: password, then the passkey instead of a code.
        self.post(self.alex, "/logout")
        page = self.start(self.alex, "alex").data.decode()
        self.assertIn("Use passkey", page)
        self.assertIn("Use your authenticator code instead", page)
        signed = phone.get(phone.options(page))
        self.assertEqual(self.post(self.alex, "/mfa", credential=signed).location, "/")
        self.assertEqual(self.get(self.alex, "/").status_code, 200)
        self.assertIsNotNone(self.app_rows("SELECT last_used FROM passkey")[0]["last_used"])

        # A replayed answer, another site's answer, or another key all fail.
        self.post(self.alex, "/logout")
        page = self.start(self.alex, "alex").data.decode()
        self.assertEqual(self.post(self.alex, "/mfa", credential=signed).location, "/mfa")
        self.assertEqual(self.get(self.alex, "/").location, "/mfa")
        page = self.get(self.alex, "/mfa").data.decode()
        fake = SoftPasskey(origin="https://evil.example")
        fake.key, fake.id = phone.key, phone.id
        self.post(self.alex, "/mfa", credential=fake.get(fake.options(page)))
        self.assertEqual(self.get(self.alex, "/").location, "/mfa")
        page = self.get(self.alex, "/mfa").data.decode()
        stranger = SoftPasskey()
        stranger.id = phone.id
        self.post(self.alex, "/mfa", credential=stranger.get(stranger.options(page)))
        self.assertEqual(self.get(self.alex, "/").location, "/mfa")
        # The code still works as the backup.
        self.assertEqual(self.post(self.alex, "/mfa", code=self.next_code("alex")).location, "/")

        # The admin area unlocks with the passkey too.
        page = self.get(self.alex, "/admin/verify").data.decode()
        self.assertIn("Unlock with passkey", page)
        self.assertEqual(self.post(self.alex, "/admin/verify", credential=phone.get(phone.options(page))).location, "/admin")

        # Adding a passkey long after signing in needs a code; removing one is immediate.
        with self.alex.session_transaction(base_url="https://localhost") as state:
            state["verified_at"] -= 3600
        page = self.get(self.alex, "/account/settings").data.decode()
        self.assertIn("Needed because you signed in", page)
        laptop = SoftPasskey()
        self.post(self.alex, "/account/settings", action="passkey-add", name="Laptop", credential=laptop.create(laptop.options(page)))
        self.assertEqual(len(self.app_rows("SELECT * FROM passkey")), 1)
        key = self.app_rows("SELECT id FROM passkey")[0]["id"]
        self.post(self.alex, "/account/settings", action="passkey-remove", passkey=key)
        self.assertEqual(self.app_rows("SELECT * FROM passkey"), [])
        self.post(self.alex, "/logout")
        self.assertNotIn("Use passkey", self.start(self.alex, "alex").data.decode())

    def test_passkeys_only_at_their_address(self):
        self.app.config["PASSKEY_HOST"] = "finance.example.com"
        self.enroll(self.alex, "alex")
        page = self.get(self.alex, "/account/settings").data.decode()
        self.assertIn("Passkeys work only at", page)
        self.assertNotIn("data-passkey", page)


class PublicHostTest(unittest.TestCase):
    def test_public_name_is_trusted_only_when_configured(self):
        import tempfile
        from cryptography.fernet import Fernet
        from household import create_app

        with tempfile.TemporaryDirectory() as folder, mock.patch.dict(
                os.environ, {"APP_HOST": "finance.home.arpa", "BIND_IP": "10.0.0.5",
                             "PUBLIC_HOST": "finance.example.com"}):
            app = create_app(dict(TESTING=True, SECRET_KEY="x" * 40, MFA_KEY=Fernet.generate_key().decode(),
                                  SQLITE_PATH=os.path.join(folder, "t.sqlite3")))
            app.test_cli_runner().invoke(args=["init-db"])
            client = app.test_client()
            for host in ("finance.example.com", "finance.home.arpa", "10.0.0.5"):
                self.assertEqual(client.get("/login", base_url=f"https://{host}").status_code, 200, host)
            self.assertEqual(client.get("/login", base_url="https://evil.example").status_code, 400)



class BalanceForecastTest(AdminBase):
    def setUp(self):
        super().setUp()
        self.enroll(self.alex, "alex")
        self.post(self.alex, "/accounts", name="Checking", institution="Wells Fargo", kind="Checking", owner="0",
                  opening="300.00", opened=D(120))
        self.account = re.search(r'/accounts/([a-f0-9-]+)"', self.get(self.alex, "/accounts").data.decode()).group(1)
        # Paid every two weeks, most recently 6 days ago; rent of $1,400 comes out on the same day each month.
        lines = [(D(6 + 14 * i), "ACME PAYROLL", "1000.00") for i in range(6)]
        rent_day = TODAY + timedelta(days=3)
        lines += [(add_months(rent_day, -n).isoformat(), "PARKSIDE APTS RENT", "-1400.00") for n in (1, 2, 3)]
        payload = ("Date,Description,Amount,ID\n" + "".join(f"{d},{m},{a},{i}\n" for i, (d, m, a) in enumerate(lines))).encode()
        self.upload(self.alex, f"/accounts/{self.account}/import", payload, reference="ID")

    def cli_output(self, *args):
        result = self.runner.invoke(args=list(args))
        self.assertEqual(result.exit_code, 0, result.output)
        return result.output.strip()

    def test_forecast_page_and_warnings(self):
        page = self.get(self.alex, "/cashflow/ahead").data.decode()
        self.assertIn("Where your balances are heading", page)
        self.assertIn("Acme Payroll", page)
        self.assertIn("Usually every 2 weeks", page)
        self.assertIn("Parkside Apts", page)
        # $300 + 6×$1,000 − 3×$1,400 = $2,100 today; rent in 3 days leaves $700, then pay in 8 days.
        self.assertIn("$2,100.00", page)
        self.assertIn("Stays above $0.00", page)
        self.assertNotIn("Balances heading low", self.get(self.alex, "/inbox").data.decode())

        # Ask for a heads-up below $1,000: rent takes it to $700 in 3 days.
        self.post(self.alex, "/cashflow/ahead", account=self.account, floor="1000")
        page = self.get(self.alex, "/cashflow/ahead").data.decode()
        self.assertIn("Below $1,000.00 on", page)
        inbox = self.get(self.alex, "/inbox").data.decode()
        self.assertIn("Balances heading low", inbox)
        self.assertIn("Heading to $700.00", inbox)
        self.assertIn("below the $1,000.00 you set", inbox)

        # It goes out in the reminder email once.
        self.post(self.alex, "/account/settings", action="email", email="alex@example.com", reminders="1")
        self.unlock_admin(self.alex, "alex")
        self.post(self.alex, "/admin/email", host="smtp.example.com", port="587", security="starttls",
                  sender="finance@example.com", username="finance@example.com", password="app-pass-123456")
        with mock.patch.object(mailer, "send") as send:
            # The rent isn't a bill yet, so it comes as a regular charge expected in 3 days, with the heads-up.
            self.assertEqual(self.cli_output("notify", "--no-weekly"), "alex@example.com: 2 reminder(s)")
            self.assertIn("Balance heads-up", send.call_args.kwargs["html"])
            self.assertIn("Parkside Apts", send.call_args.kwargs["html"])
            self.assertIn("Checking: heading to $700.00", send.call_args[0][4])
            self.assertEqual(self.cli_output("notify", "--no-weekly"), "Nothing new to send.")

        # A bill set up by hand replaces the detected rent, and clearing the level goes back to $0.
        self.post(self.alex, "/bills", account=self.account, name="Rent", amount="1400",
                  due=(TODAY + timedelta(days=3)).isoformat(), cadence="Monthly")
        page = self.get(self.alex, "/cashflow/ahead").data.decode()
        self.assertNotIn("Parkside Apts", page)
        self.assertIn(">Bill<", page.replace("<small class=\"row-note\">", ">").replace("</small>", "<"))
        self.post(self.alex, "/cashflow/ahead", account=self.account, floor="")
        self.assertEqual(self.app_rows("SELECT * FROM balance_floor"), [])
        self.assertIn("Stays above $0.00", self.get(self.alex, "/cashflow/ahead?days=90").data.decode())
        self.post(self.alex, "/cashflow/ahead", account=self.account, floor="-5")
        self.assertEqual(self.app_rows("SELECT * FROM balance_floor"), [])


if __name__ == "__main__":
    unittest.main()


class PayoffMathTest(unittest.TestCase):
    START = date(2026, 12, 1)

    def test_overlapping_promos_count_once(self):
        from household import payoff
        whole = dict(id="w", balance=100000, ends="2028-08-15", deferred=False, whole=True)
        inside = dict(id="i", balance=40000, ends="2028-08-15", deferred=False, whole=False)
        self.assertEqual([p["id"] for p in payoff.distinct_promos([whole, inside], 100000)], ["w"])
        for apart in (dict(inside, deferred=True), dict(inside, ends="2029-01-01")):
            found = payoff.distinct_promos([whole, apart], 100000)
            self.assertEqual({p["id"]: p["balance"] for p in found}, dict(i=40000, w=60000))
        self.assertEqual(payoff.distinct_promos([inside], 100000), [inside])

    def test_when_plans_start_to_differ(self):
        from household import payoff
        debts = [dict(id="a", name="Small", kind="Credit card", balance=10000, apr_bp=1000, minimum=5000, promos=[]),
                 dict(id="b", name="Middle", kind="Credit card", balance=200000, apr_bp=1500, minimum=5000, promos=[]),
                 dict(id="c", name="Large", kind="Credit card", balance=400000, apr_bp=2500, minimum=12000, promos=[])]
        apart = payoff.first_difference(payoff.compare(debts, 0, self.START))
        self.assertEqual(apart, 2)  # minimums only, until the small one is gone
        self.assertEqual(payoff.first_difference(payoff.compare(debts, 10000, self.START)), 0)
        self.assertIsNone(payoff.first_difference(payoff.compare(debts[:1], 0, self.START)))

    def debts(self):
        from household import payoff  # noqa: F401
        return [dict(id="a", name="Store card", kind="Credit card", balance=300000, apr_bp=2999, minimum=9000,
                     promos=[dict(id="p1", balance=200000, ends="2027-06-15", deferred=True)]),
                dict(id="b", name="Visa", kind="Credit card", balance=80000, apr_bp=2199, minimum=3500, promos=[]),
                dict(id="c", name="Loan", kind="Other debt", balance=500000, apr_bp=899, minimum=15000, promos=[])]

    def test_plans_pay_every_cent_and_differ_as_expected(self):
        from household import payoff
        results = payoff.compare(self.debts(), 30000, self.START)
        for key, r in results.items():
            self.assertTrue(r["finished"], key)
            self.assertEqual(r["paid"], 880000 + r["interest"], key)  # every payment is balance or interest
        # Snowball clears the smallest debt first; avalanche pays the 29.99% part of the store card
        # before the 21.99% Visa, but never pays the 0% promo ahead of it.
        self.assertEqual(results["snowball"]["first"] if "first" in results["snowball"] else
                         results["snowball"]["order"][0]["name"], "Visa")
        first_month = results["avalanche"]["schedule"][0]
        self.assertEqual(first_month["b"], 3500)  # Visa gets only its minimum in month one
        self.assertGreater(first_month["a"], 9000)
        # Promo-first clears the deferred-interest promo in time; avalanche doesn't.
        self.assertEqual([p["left"] for p in results["promo"]["promos"]], [0])
        self.assertGreater(results["avalanche"]["promos"][0]["left"], 0)
        self.assertEqual(payoff.best_plan(results), "promo")
        self.assertGreater(results["minimum"]["months"], results["promo"]["months"])
        self.assertGreater(results["minimum"]["interest"], results["promo"]["interest"])

    def test_estimates_and_plans_that_never_finish(self):
        from household import payoff
        debt = dict(id="x", name="Card", kind="Credit card", balance=500000, apr_bp=2400, minimum=None, promos=[])
        result = payoff.simulate([debt], 0, "avalanche", self.START)
        self.assertEqual(result["estimated"], ["Card"])
        self.assertEqual(result["budget"], 500000 // 100 + 500000 * 2400 // 120000)  # 1% plus the month's interest
        stuck = dict(debt, minimum=5000, apr_bp=2400)  # $50 a month never covers $100 of interest
        never = payoff.simulate([stuck], 0, "avalanche", self.START)
        self.assertFalse(never["finished"])
        self.assertIsNone(payoff.best_plan({k: never for k in list(payoff.STRATEGIES) + ["minimum"]}))
        self.assertEqual(payoff.month_label(self.START, 13), "January 2028")

    def test_statement_terms_are_read_from_pdf_text(self):
        from household.statements import read_terms
        terms = read_terms(statement_pdf([
            "New Balance $3,000.00", "Minimum Payment Due $90.00", "Payment Due Date 12/01/2026",
            "Interest Charge Calculation", "Purchases 29.99% (v) $25.00",
            "Promotional Purchase 01/15/2026 No Interest if Paid in Full Expires 06/15/2027 $2,000.00"]))
        self.assertEqual(terms, dict(apr_bp=2999, minimum=9000, due="2026-12-01",
                                     promos=[dict(ends="2027-06-15", balance=200000)], deferred=True))
        # Citi abbreviates the purchase rate; Synchrony lists promos in a table with the expiration date last.
        terms = read_terms(statement_pdf([
            "Standard Purch 27.74% (V) $24.43 (D) $0.56", "Promotional Purchase Summary",
            "08/03/2025 $173.63/6 EQUAL MONTHLY PAYMENTS 0% APR $0.00 $0.00 Paid Off",
            "03/15/2026 $899.00/NO INTEREST IF PAID IN FULL 12 MONTHS $612.40 $97.12 03/15/2027",
            "02/01/2026 $600.00/24 EQUAL MONTHLY PAYMENTS 0% APR $450.00 $0.00 02/01/2028"]))
        self.assertEqual(terms["apr_bp"], 2774)
        self.assertEqual(terms["promos"], [dict(ends="2027-03-15", balance=61240, deferred=True),
                                           dict(ends="2028-02-01", balance=45000, deferred=False)])
        self.assertEqual(read_terms(statement_pdf(["New Balance $3,000.00"])),
                         dict(apr_bp=None, minimum=None, due=None, promos=[], deferred=False))


class DebtPageTest(AdminBase):
    cli_output = EmailTest.cli_output

    def setUp(self):
        super().setUp()
        self.enroll(self.alex, "alex")
        self.ids = {}
        for name, kind, opening in (("Store card", "Credit card", "-3000.00"), ("Visa", "Credit card", "-800.00"),
                                    ("House", "Mortgage", "-200000.00")):
            self.post(self.alex, "/accounts", name=name, owner="0", kind=kind, institution="Citi",
                      opened=D(30), opening=opening)
            self.ids[name] = self.app_rows("SELECT id FROM account WHERE name=?", (name,))[0]["id"]

    def test_promo_covering_the_whole_card_follows_its_balance(self):
        visa = self.ids["Visa"]  # $800 owed
        ends = (TODAY + timedelta(days=500)).isoformat()
        self.post(self.alex, f"/debt/{visa}/promo", whole="1", ends=ends, deferred="1", balance="")
        promo = self.app_rows("SELECT * FROM debt_promo")[0]
        self.assertEqual((promo["balance"], promo["deferred"]), (80000, 0))  # an intro APR is never deferred interest
        self.assertIn("Everything on the card ($800.00 now)", self.get(self.alex, "/debt").data.decode())
        self.post(self.alex, f"/accounts/{visa}/entry", posted=D(1), memo="HARDWARE STORE", amount="-200.00",
                  category="Home improvement")
        self.assertIn("Everything on the card ($1,000.00 now)", self.get(self.alex, "/debt").data.decode())
        self.post(self.alex, f"/debt/{visa}/promo", ends=ends, balance="")  # a plain promo still needs an amount
        self.assertIn("Enter the promo balance", self.get(self.alex, "/debt").data.decode())
        self.post(self.alex, f"/debt/promo/{promo['id']}/remove")
        self.assertEqual(self.app_rows("SELECT * FROM debt_promo_whole"), [])

    def test_transfers_to_accounts_not_in_the_app_count_as_spending(self):
        self.post(self.alex, "/accounts", name="Checking", owner="2", kind="Checking", institution="Wells Fargo",
                  opened=D(60), opening="5000.00")
        self.post(self.alex, "/accounts", name="Savings", owner="0", kind="Savings", institution="Wells Fargo",
                  opened=D(60), opening="0")
        ids = {r["name"]: r["id"] for r in self.app_rows("SELECT id, name FROM account")}
        add = lambda account, posted, memo, amount, category="Transfer": self.post(
            self.alex, f"/accounts/{ids[account]}/entry", posted=posted, memo=memo, amount=amount, category=category)
        add("Checking", D(10), "ONLINE TRANSFER TO SAVINGS", "-300.00")
        add("Savings", D(8), "ONLINE TRANSFER FROM CHECKING", "300.00")  # the other side, two days later
        add("Checking", D(9), "CAPITAL ONE MOBILE PMT 1234", "-150.00")  # a card that isn't in the app
        add("Checking", D(5), "ACORNS INVEST TRANSFER", "-50.00")
        add("Visa", D(4), "PAYMENT THANK YOU", "120.00")
        add("Checking", D(4), "CITI CARD PAYMENT", "-120.00")  # pays the Visa card, which is in the app
        report = self.get(self.alex, f"/reports?start={D(20)}&end={D(0)}").data.decode()
        self.assertIn("$200.00", report)  # spent: Capital One + Acorns, not the savings or Visa moves
        self.assertIn("Paid outside the app", report)
        page = self.get(self.alex, "/transfers").data.decode()
        self.assertIn("Capital One", page)
        self.assertIn("Acorns Invest", page)
        self.assertNotIn("Citi Card", page)
        self.assertNotIn("TRANSFER TO SAVINGS", page)
        self.assertIn("Transfers to check", self.get(self.alex, "/inbox").data.decode())
        # Acorns is investing, not spending; the choice covers every Acorns transfer.
        self.post(self.alex, "/transfers", merchant="Acorns Invest", spending="0")
        report = self.get(self.alex, f"/reports?start={D(20)}&end={D(0)}&category=Paid+outside+the+app").data.decode()
        self.assertIn("CAPITAL ONE", report)
        self.assertNotIn("ACORNS", report)
        self.assertIn("Not spending", self.get(self.alex, "/transfers").data.decode())
        self.post(self.alex, "/transfers", merchant="Capital One", spending="1")
        self.assertNotIn("Transfers to check", self.get(self.alex, "/inbox").data.decode())  # both reviewed
        self.assertEqual(self.app_rows("SELECT COUNT(*) AS n FROM transfer_rule")[0]["n"], 2)

    def test_transaction_search_by_description_and_amount(self):
        self.post(self.alex, "/accounts", name="Checking", owner="0", kind="Checking", institution="Wells Fargo",
                  opened=D(90), opening="5000.00")
        checking = self.app_rows("SELECT id FROM account WHERE name='Checking'")[0]["id"]
        for posted, memo, amount, category in ((D(50), "COSTCO WHSE #123", "-145.12", "Groceries"),
                                               (D(2), "SHELL OIL 5544", "-45.80", "Gas & fuel"),
                                               (D(1), "ACME PAYROLL", "2100.00", "Income")):
            self.post(self.alex, f"/accounts/{checking}/entry", posted=posted, memo=memo, amount=amount, category=category)
        page = self.get(self.alex, f"/accounts/{checking}?q=costco").data.decode()
        self.assertIn("COSTCO WHSE", page)
        self.assertNotIn("SHELL OIL", page)
        self.assertIn("1 match<", page)
        self.assertIn("SHELL OIL", self.get(self.alex, f"/accounts/{checking}?q=45.80").data.decode())
        page = self.get(self.alex, f"/accounts/{checking}?q=$145").data.decode()  # whole dollars match any cents
        self.assertIn("COSTCO WHSE", page)
        self.assertNotIn("SHELL OIL", page)
        self.assertIn("ACME PAYROLL", self.get(self.alex, f"/accounts/{checking}?q=2,100.00").data.decode())
        self.assertIn("No transactions in this account match", self.get(self.alex, f"/accounts/{checking}?q=zzz").data.decode())
        # Reports: the quick search covers all time; the filters keep their date range.
        self.assertIn("COSTCO WHSE", self.get(self.alex, "/reports?q=costco").data.decode())
        self.assertNotIn("COSTCO WHSE", self.get(self.alex, f"/reports?q=costco&start={D(10)}&end={D(0)}").data.decode())
        self.assertIn("COSTCO WHSE", self.get(self.alex, "/reports?q=145.12").data.decode())
        # With dates picked, the search box searches those dates (and keeps them), or all time on request.
        page = self.get(self.alex, f"/reports?start={D(10)}&end={D(0)}").data.decode()
        self.assertIn("Search these dates", page)
        self.assertIn('name="q" form="report-filters"', page)  # sent with the date fields
        self.assertIn('value="all">or all time', page)
        self.assertNotIn("COSTCO WHSE", self.get(self.alex, f"/reports?start={D(10)}&end={D(0)}&q=costco").data.decode())
        self.assertIn("COSTCO WHSE",
                      self.get(self.alex, f"/reports?start={D(10)}&end={D(0)}&q=costco&range=all").data.decode())
        self.assertIn("Search all time", self.get(self.alex, "/reports").data.decode())  # default view

    def test_apply_checking_payment_to_hand_tracked_loan(self):
        self.post(self.alex, "/accounts", name="Checking", owner="0", kind="Checking", institution="Wells Fargo",
                  opened=D(60), opening="5000.00")
        self.post(self.alex, "/accounts", name="Consolidation loan", owner="0", kind="Other debt",
                  institution="Other lender", opened=D(40), opening="-10000.00")
        checking = self.app_rows("SELECT id FROM account WHERE name='Checking'")[0]["id"]
        loan = self.app_rows("SELECT id FROM account WHERE name='Consolidation loan'")[0]["id"]
        self.post(self.alex, f"/accounts/{checking}/entry", posted=D(10), memo="LENDER ONLINE PMT", amount="-500.00",
                  category="Transfer")
        self.post(self.alex, f"/accounts/{checking}/entry", posted=D(9), memo="SAFEWAY", amount="-40.00",
                  category="Groceries")
        page = self.get(self.alex, f"/accounts/{checking}").data.decode()
        self.assertEqual(page.count("Apply to a loan…"), 1)  # only the transfer out, not the groceries
        source = self.app_rows("SELECT id FROM entry WHERE memo='LENDER ONLINE PMT'")[0]["id"]
        url = f"/accounts/{checking}/entry/{source}/apply"

        # Without a rate there's no estimate; with one it's simple daily interest since the opening date.
        self.assertIn("has no interest rate yet", self.get(self.alex, url).data.decode())
        self.post(self.alex, f"/debt/{loan}/terms", apr="12", minimum="500", due_day="")
        html = self.get(self.alex, url).data.decode()
        # The first payment recorded covers the month since the one before it, which the opening balance
        # (principal only) doesn't include: $10,000 × 12% × days/365.
        paid = TODAY - timedelta(days=10)
        prior = date(paid.year - (paid.month == 1), (paid.month - 2) % 12 + 1, 1)
        prior = prior.replace(day=min(paid.day, calendar.monthrange(prior.year, prior.month)[1]))
        days = (paid - prior).days
        self.assertIn(f'value="{round(1000000 * 1200 * days / 3650000) / 100:.2f}"', html)
        self.assertIn(f"for the {days} days since {prior.isoformat()}", html)
        self.post(self.alex, url, loan=loan, interest="98.63")
        loan_rows = self.app_rows("SELECT memo, amount, category FROM entry WHERE account=? ORDER BY amount", (loan,))
        self.assertEqual(loan_rows, [dict(memo="Interest charged", amount=-9863, category="Interest & fees"),
                                     dict(memo="Payment from Checking", amount=50000, category="Transfer")])
        self.assertIn("-$9,598.63", self.get(self.alex, f"/accounts/{loan}").data.decode())
        page = self.get(self.alex, f"/accounts/{checking}").data.decode()
        self.assertIn("Applied to", page)
        self.assertNotIn("Apply to a loan…", page)
        self.post(self.alex, url, loan=loan, interest="98.63")  # twice is refused
        self.assertEqual(len(self.app_rows("SELECT * FROM entry WHERE account=?", (loan,))), 2)

        # Undo removes what it added; a payment already typed in by hand is linked instead of duplicated.
        self.post(self.alex, f"/links/{source}/undo", next=checking)
        self.assertEqual(self.app_rows("SELECT * FROM entry WHERE account=?", (loan,)), [])
        self.post(self.alex, f"/accounts/{loan}/entry", posted=D(9), memo="Payment", amount="500.00", category="Transfer")
        self.assertIn("already entered", self.get(self.alex, url).data.decode())
        self.post(self.alex, url, loan=loan, interest="0", use_existing="1")
        self.assertEqual(len(self.app_rows("SELECT * FROM entry WHERE account=?", (loan,))), 1)
        self.post(self.alex, f"/links/{source}/undo")
        self.assertEqual(len(self.app_rows("SELECT * FROM entry WHERE account=?", (loan,))), 1)  # theirs is kept

        # A payment from before the loan's opening balance is already in that balance.
        self.post(self.alex, f"/accounts/{checking}/entry", posted=D(45), memo="OLD PMT", amount="-500.00",
                  category="Transfer")
        old = self.app_rows("SELECT id FROM entry WHERE memo='OLD PMT'")[0]["id"]
        self.assertIn("already includes it", self.get(self.alex, f"/accounts/{checking}/entry/{old}/apply").data.decode())

    def test_plan_terms_promos_and_progress(self):
        html = self.get(self.alex, "/debt").data.decode()
        self.assertIn("Pay off debt", html)
        self.assertIn("No interest rate yet", html)
        self.assertIn(f'name="include_{self.ids["House"]}" value="1" >', html)  # mortgages start outside the plan
        store, visa = self.ids["Store card"], self.ids["Visa"]
        self.post(self.alex, f"/debt/{store}/terms", apr="29.99", minimum="90", due_day="15")
        self.post(self.alex, f"/debt/{visa}/terms", apr="21.99%", minimum="35", due_day="")
        self.assertEqual(self.app_rows("SELECT apr_bp, minimum, due_day FROM debt_terms WHERE account=?", (store,))[0],
                         dict(apr_bp=2999, minimum=9000, due_day=15))
        self.post(self.alex, f"/debt/{visa}/terms", apr="abc")
        self.assertIn("as a percentage", self.get(self.alex, "/debt").data.decode())
        ends = (TODAY + timedelta(days=200)).isoformat()
        self.post(self.alex, f"/debt/{store}/promo", balance="2000", ends=ends, deferred="1", note="Sofa")
        self.post(self.alex, f"/debt/{store}/promo", balance="50", ends=D(5))
        self.assertIn("already ended", self.get(self.alex, "/debt").data.decode())
        self.post(self.alex, "/debt/plan", extra="300", strategy="promo",
                  **{f"include_{store}": "1", f"include_{visa}": "1"})
        plan = self.app_rows("SELECT * FROM debt_plan")[0]
        self.assertEqual((plan["extra"], plan["strategy"], plan["start_total"]), (30000, "promo", 380000))
        html = self.get(self.alex, "/debt").data.decode()
        self.assertIn("Your plan", html)
        self.assertIn("Sofa", html)
        self.assertIn("This month on your plan", html)
        self.assertNotIn("No interest rate yet", html)
        self.assertIn("Use Snowball", html)
        self.assertNotIn("Use Promo-first", html)
        self.post(self.alex, "/debt/choose", strategy="snowball")  # only the plan changes
        after = self.app_rows("SELECT * FROM debt_plan")[0]
        self.assertEqual({k: v for k, v in after.items() if k != "updated"},
                         dict({k: v for k, v in plan.items() if k != "updated"}, strategy="snowball"))
        html = self.get(self.alex, "/debt").data.decode()
        self.assertIn("Snowball is now your plan. Debt-free by", html)
        self.assertIn("Use Promo-first", html)
        self.post(self.alex, "/debt/choose", strategy="nonsense")
        self.assertEqual(self.app_rows("SELECT strategy FROM debt_plan"), [{"strategy": "snowball"}])
        promo_id = self.app_rows("SELECT id FROM debt_promo")[0]["id"]
        self.post(self.alex, f"/debt/promo/{promo_id}/remove")
        self.assertEqual(self.app_rows("SELECT * FROM debt_promo"), [])
        self.assertEqual(self.post(self.alex, f"/debt/{self.ids['House']}x/terms", apr="1").status_code, 404)

    def test_statement_terms_feed_the_plan(self):
        store = self.ids["Store card"]
        ends = (TODAY + timedelta(days=300)).strftime("%m/%d/%Y")
        pdf = statement_pdf([f"Statement Closing Date {TODAY.strftime('%m/%d/%Y')}", "New Balance $3,000.00",
                             "Minimum Payment Due $90.00", "Purchases 26.99% (v)",
                             f"No Interest if Paid in Full Expires {ends} $1,500.00"])
        self.post(self.alex, f"/accounts/{store}/statement/upload", file=(io.BytesIO(pdf), "dec.pdf"))
        html = self.get(self.alex, f"/accounts/{store}").data.decode()
        self.assertIn('name="apr" inputmode="decimal" value="26.99"', html)
        self.assertIn('value="1500.00"', html)
        file_id = re.search(r'/statements/([a-f0-9]+)/record', html).group(1)
        self.post(self.alex, f"/statements/{file_id}/record", ending=TODAY.isoformat(), closing="3000.00",
                  apr="26.99", minimum="90.00", due="", save_terms="1", promo_0="1", promo_balance_0="1500.00",
                  promo_ends_0=(TODAY + timedelta(days=300)).isoformat(), promo_deferred_0="1")
        self.assertEqual(self.app_rows("SELECT apr_bp, minimum, source FROM debt_terms")[0],
                         dict(apr_bp=2699, minimum=9000, source="statement"))
        self.assertEqual(self.app_rows("SELECT balance, deferred, source FROM debt_promo")[0],
                         dict(balance=150000, deferred=1, source="statement"))

    def test_ai_explanation_must_use_the_plans_numbers(self):
        self.post(self.alex, f"/debt/{self.ids['Visa']}/terms", apr="21.99", minimum="35")
        self.post(self.alex, "/debt/plan", extra="100", strategy="avalanche", **{f"include_{self.ids['Visa']}": "1"})
        with mock.patch.dict(os.environ, {"OLLAMA_URL": "http://ollama.lan:11434"}), \
                mock.patch.object(ai_helpers, "call_json", return_value={"summary": "It would cost $12,345.67."}):
            self.post(self.alex, "/debt/explain")
            html = self.get(self.alex, "/debt").data.decode()
        self.assertIn("numbers that aren", html)
        self.assertEqual(self.app_rows("SELECT * FROM debt_explanation"), [])
        with mock.patch.dict(os.environ, {"OLLAMA_URL": "http://ollama.lan:11434"}), \
                mock.patch.object(ai_helpers, "call_json", return_value={"summary": "Avalanche clears the Visa at 21.99%."}) as asked:
            self.post(self.alex, "/debt/explain")
            html = self.get(self.alex, "/debt").data.decode()
        self.assertIn("Avalanche clears the Visa at 21.99%.", html)
        self.assertIn("Visa (Credit card): $800.00 owed, 21.99% APR, minimum payment $35.00.", asked.call_args[0][1])
        # A change to the figures marks the explanation as out of date.
        self.post(self.alex, "/debt/plan", extra="200", strategy="avalanche", **{f"include_{self.ids['Visa']}": "1"})
        self.assertIn("have changed since the last explanation", self.get(self.alex, "/debt").data.decode())

    def test_ai_explanation_can_quote_differences_between_plans(self):
        visa, store = self.ids["Visa"], self.ids["Store card"]
        self.post(self.alex, f"/debt/{visa}/terms", apr="21.99", minimum="35")
        self.post(self.alex, f"/debt/{store}/terms", apr="29.99", minimum="40")
        self.post(self.alex, "/debt/plan", extra="50", strategy="avalanche",
                  **{f"include_{visa}": "1", f"include_{store}": "1"})
        with mock.patch.dict(os.environ, {"OLLAMA_URL": "http://ollama.lan:11434"}), \
                mock.patch.object(ai_helpers, "call_json", return_value={"summary": "Fine."}) as asked:
            self.post(self.alex, "/debt/explain")
        facts = asked.call_args[0][1]
        line = re.search(r"- (The Snowball plan costs (\$[\d,.]+) more in interest than the Avalanche plan and finishes 1 month later\.)", facts)
        self.assertTrue(line, facts)
        self.assertEqual(len(re.findall(r"^- (.*)$", facts, re.M)), len(set(re.findall(r"^- (.*)$", facts, re.M))))
        quoted = f"Avalanche saves {line.group(2)} in interest over Snowball."
        with mock.patch.dict(os.environ, {"OLLAMA_URL": "http://ollama.lan:11434"}), \
                mock.patch.object(ai_helpers, "call_json", return_value={"summary": quoted}):
            self.post(self.alex, "/debt/explain")
        self.assertIn(quoted, self.get(self.alex, "/debt").data.decode())

    def test_weekly_status_and_promo_reminder(self):
        store = self.ids["Store card"]
        self.post(self.alex, f"/debt/{store}/terms", apr="29.99", minimum="90")
        self.post(self.alex, f"/debt/{store}/promo", balance="500", ends=(TODAY + timedelta(days=20)).isoformat(), deferred="1")
        self.post(self.alex, "/debt/plan", extra="50", strategy="avalanche", **{f"include_{store}": "1"})
        self.post(self.alex, "/account/settings", action="email", email="alex@example.com", reminders="1", weekly="1")
        self.unlock_admin(self.alex, "alex")
        self.post(self.alex, "/admin/email", host="smtp.example.com", port="587", security="starttls",
                  sender="finance@example.com", username="finance@example.com", password="app-pass-123456")
        with mock.patch.object(mailer, "send") as send:
            self.cli_output("notify", "--no-weekly")
            self.assertIn("Store card: 0% promo of $500.00 ends", send.call_args[0][4])
            self.assertIn("Promo ending", send.call_args.kwargs["html"])
            self.cli_output("notify", "--weekly")
            body, html = send.call_args[0][4], send.call_args.kwargs["html"]
        self.assertIn("Debt plan (Avalanche): debt-free by", body)
        self.assertIn("; $3,000.00 to go", body)
        self.assertIn("A fresh month. Here's to a good one.", body)  # leads with encouragement, not net worth
        self.assertIn("This month: $140.00 to Store card", body)
        self.assertIn("Paying it down", html)

    def test_figures_from_statements_already_uploaded(self):
        store = self.ids["Store card"]
        pdf = statement_pdf([f"Statement Closing Date {TODAY.strftime('%m/%d/%Y')}", "New Balance $3,000.00",
                             "Minimum Payment Due $90.00", "Standard Purch 27.74% (V)"])
        self.post(self.alex, f"/accounts/{store}/statement/upload", file=(io.BytesIO(pdf), "dec.pdf"))
        file_id = self.app_rows("SELECT id FROM statement_file")[0]["id"]
        self.post(self.alex, f"/statements/{file_id}/record", ending=TODAY.isoformat(), closing="3000.00")
        self.assertEqual(self.app_rows("SELECT * FROM debt_terms"), [])  # recorded before the payoff plan existed
        self.assertIn("Read them from the statements you", self.get(self.alex, "/debt").data.decode())
        html = self.get(self.alex, "/debt?read=1").data.decode()
        self.assertIn(f'name="{store}_apr" inputmode="decimal" value="27.74"', html)
        self.assertIn(f'name="{store}_minimum" inputmode="decimal" value="90.00"', html)
        visa = self.ids["Visa"]
        self.post(self.alex, "/debt/statement-terms", account=[store], **{
            f"use_{store}": "1", f"file_{store}": file_id, f"{store}_apr": "27.74", f"{store}_minimum": "90.00"})
        self.assertEqual(self.app_rows("SELECT account, apr_bp, minimum, source FROM debt_terms"),
                         [dict(account=store, apr_bp=2774, minimum=9000, source="statement")])
        # A statement can only be used for its own account.
        response = self.post(self.alex, "/debt/statement-terms", account=[visa],
                             **{f"use_{visa}": "1", f"file_{visa}": file_id, f"{visa}_apr": "1"})
        self.assertEqual(response.status_code, 404)


class BackupFormatTest(unittest.TestCase):
    def test_round_trip_and_rejections(self):
        from household import backup
        key = backup.new_key("correct horse battery", n=1 << 12)
        self.assertTrue(backup.check_password(key, "correct horse battery"))
        self.assertFalse(backup.check_password(key, "wrong horse battery"))
        with self.assertRaises(backup.BackupError):
            backup.new_key("short", n=1 << 12)
        plain = io.BytesIO()
        blob = os.urandom(3 * backup.CHUNK // 2)  # spans two chunks, and bytes survive
        counts = backup.write_contents(plain, iter([("t", ["id", "data"], [(1, blob), (2, None)])]), {"kind": "manual"})
        self.assertEqual(counts, {"t": 2})
        sealed = io.BytesIO()
        backup.encrypt(io.BytesIO(plain.getvalue() + os.urandom(backup.CHUNK)), sealed, key)  # force several chunks
        data = sealed.getvalue()
        self.assertNotIn(plain.getvalue()[:64], data)  # the contents aren't readable in the file
        opened = io.BytesIO()
        backup.decrypt(io.BytesIO(data), "correct horse battery", opened)
        self.assertEqual(opened.getvalue()[:len(plain.getvalue())], plain.getvalue())
        items = list(backup.read_contents(io.BytesIO(plain.getvalue())))
        self.assertEqual(items[1], ("t", ["id", "data"], [[1, blob], [2, None]]))
        for bad, message in ((data, "doesn't open"), (data[:-10], "incomplete"), (data[:-1] + bytes([data[-1] ^ 1]), "damaged"),
                             (data + b"x", "extra data"), (b"hello\n", "isn't a Household Finance backup")):
            with self.assertRaises(backup.BackupError) as caught:
                backup.decrypt(io.BytesIO(bad), "wrong horse battery" if bad is data else "correct horse battery", io.BytesIO())
            self.assertIn(message, str(caught.exception))


class BackupAdminTest(AdminBase):
    def test_backup_and_restore(self):
        result = self.runner.invoke(args=["backup"])
        self.assertEqual(result.exit_code, 3)  # no password yet
        self.enroll(self.alex, "alex")
        self.unlock_admin(self.alex, "alex")
        self.assertIn(b"Set a backup password", self.get(self.alex, "/admin/backups").data)
        self.post(self.alex, "/admin/backups/password", password="correct horse battery", confirm="different")
        self.assertIn(b"don&#39;t match", self.get(self.alex, "/admin/backups").data)
        self.post(self.alex, "/admin/backups/password", password="correct horse battery", confirm="correct horse battery")
        self.assertEqual(len(self.app_rows("SELECT public FROM backup_key")), 1)
        self.post(self.alex, "/accounts", name="Keeper", owner="0", kind="Checking", institution="Citi",
                  opened="2025-01-01", opening="100.00")
        self.post(self.alex, "/admin/backups/create")
        folder = self.app.config["BACKUP_DIR"]
        made = [n for n in os.listdir(folder) if n.endswith(".hfbackup")]
        self.assertEqual(len(made), 1)
        page = self.get(self.alex, "/admin/backups").data.decode()
        self.assertIn("Made here", page)
        self.assertIn("Current", page)
        download = self.get(self.alex, f"/admin/backups/file/{made[0]}")
        self.assertEqual(download.status_code, 200)
        content = download.data
        download.close()
        self.assertEqual(self.get(self.alex, "/admin/backups/file/..%2F..%2Fetc%2Fpasswd").status_code, 404)

        # Later changes that the restore should undo.
        self.post(self.alex, "/accounts", name="Later", owner="0", kind="Checking", institution="Citi",
                  opened="2025-01-01", opening="5.00")
        self.post(self.alex, "/admin/backups/restore", password="wrong horse battery",
                  file=(io.BytesIO(content), "backup.hfbackup"))
        self.assertIn(b"doesn&#39;t open this backup", self.get(self.alex, "/admin/backups").data)
        with mock.patch.dict(os.environ, {"PUBLIC_HOST": "localhost"}):
            blocked = self.post(self.alex, "/admin/backups/restore", password="correct horse battery",
                                file=(io.BytesIO(content), "backup.hfbackup"))
            self.assertEqual(blocked.status_code, 403)
        opened = self.post(self.alex, "/admin/backups/restore", password="correct horse battery",
                           file=(io.BytesIO(content), "backup.hfbackup"))
        confirm = opened.location
        self.assertIn("/admin/backups/restore/", confirm)
        page = self.get(self.alex, confirm).data.decode()
        self.assertIn("Restore this backup?", page)
        self.assertIn("<dt>Accounts</dt><dd>1</dd>", page)
        self.post(self.alex, confirm, account_password="long-test-passphrase", code="000000")
        self.assertEqual({r["name"] for r in self.app_rows("SELECT name FROM account")}, {"Keeper", "Later"})
        later = time.time() + 60
        with mock.patch("time.time", return_value=later):
            done = self.post(self.alex, confirm, account_password="long-test-passphrase",
                             code=pyotp.TOTP(self.seeds["alex"]).at(int(later)))
        self.assertEqual(done.location, "/login")
        self.assertEqual({r["name"] for r in self.app_rows("SELECT name FROM account")}, {"Keeper"})
        names = os.listdir(folder)
        self.assertTrue(any("before-restore" in n for n in names))
        self.assertTrue(self.app_rows("SELECT action FROM audit WHERE action='Backup restored'"))
        self.assertEqual(self.get(self.alex, "/").location, "/login")  # signed out
        result = self.runner.invoke(args=["backup", "--kind", "nightly", "--keep-days", "30"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(len([n for n in os.listdir(folder) if n.endswith(".hfbackup")]), 3)


class AlertTest(AdminBase):
    def cli_output(self, *args):
        result = self.runner.invoke(args=list(args))
        self.assertEqual(result.exit_code, 0, result.output)
        return result.output.strip()

    def test_large_charges_deposits_and_fees(self):
        self.enroll(self.alex, "alex")
        self.post(self.alex, "/accounts", name="Checking", institution="Wells Fargo", kind="Checking", owner="0",
                  opening="5000.00", opened=D(60))
        account = re.search(r'/accounts/([a-f0-9-]+)"', self.get(self.alex, "/accounts").data.decode()).group(1)
        today = TODAY.isoformat()
        for posted, memo, amount, category in ((today, "BEST BUY 123", "-600.00", "Shopping"),
                                               (today, "ACME PAYROLL", "2500.00", "Income"),
                                               (today, "MONTHLY SERVICE FEE", "-12.00", "Interest & fees"),
                                               (today, "CITI CARD PAYMENT", "-900.00", "Transfer"),
                                               (today, "SAFEWAY 7", "-20.00", "Groceries"),
                                               (D(10), "APPLE STORE", "-1200.00", "Shopping")):
            self.post(self.alex, f"/accounts/{account}/entry", posted=posted, memo=memo, amount=amount, category=category)
        page = self.get(self.alex, "/account/settings").data.decode()
        self.assertIn("Alerts", page)
        self.assertNotIn("these would have alerted you", page)

        self.post(self.alex, "/account/settings", action="alerts", large_charge="0")
        self.assertEqual(self.app_rows("SELECT * FROM alert_setting"), [])
        self.post(self.alex, "/account/settings", action="alerts", large_charge="250", large_deposit="1,000", fees="1", whose="all")
        row = self.app_rows("SELECT large_charge, large_deposit, fees, whose FROM alert_setting")[0]
        self.assertEqual(tuple(row.values()), (25000, 100000, 1, "all"))
        page = self.get(self.alex, "/account/settings").data.decode()
        self.assertIn("these would have alerted you", page)
        for text in ("Best Buy", "Acme Payroll", "MONTHLY SERVICE FEE", "Apple Store"):
            self.assertIn(text, page)
        self.assertNotIn("Citi Card Payment", page)  # card payments never alert
        self.assertNotIn("Safeway", page)

        # The email sends the recent ones (not the one from 10 days ago), once.
        self.post(self.alex, "/account/settings", action="email", email="alex@example.com", reminders="1")
        self.unlock_admin(self.alex, "alex")
        self.post(self.alex, "/admin/email", host="smtp.example.com", port="587", security="starttls",
                  sender="finance@example.com", username="finance@example.com", password="app-pass-123456")
        with mock.patch.object(mailer, "send") as send:
            self.assertEqual(self.cli_output("notify", "--no-weekly"), "alex@example.com: 3 reminder(s)")
            body, html = send.call_args[0][4], send.call_args.kwargs["html"]
            self.assertIn("Large charge: $600.00 at Best Buy (Checking", body)
            self.assertIn("Money in: $2,500.00 from Acme Payroll", body)
            self.assertIn("Fee or interest: $12.00 · MONTHLY SERVICE FEE", body)
            self.assertNotIn("Apple Store", body)
            for text in ("Large charge", "Money in", "Fee or interest", "Best Buy", "$600.00", "Monthly Service Fee"):
                self.assertIn(text, html)
            self.assertNotIn("bills to pay", html)
            self.assertEqual(self.cli_output("notify", "--no-weekly"), "Nothing new to send.")

        # Turning everything off stops them.
        self.post(self.alex, "/account/settings", action="alerts", large_charge="", large_deposit="")
        self.assertIn("Alerts are off.", self.get(self.alex, "/account/settings").data.decode())


def money(cents):
    return f"-${-cents / 100:,.2f}" if cents < 0 else f"${cents / 100:,.2f}"


class MonthPlanTest(BalanceForecastTest):
    def test_forecast_page_and_warnings(self):
        pass  # covered by BalanceForecastTest

    def figure(self, page, label):
        return re.search(label + r"</h2>\s*<p class=\"figure[^\"]*\">([^<]+)<", page).group(1)

    def test_plan_from_income(self):
        self.post(self.alex, "/bills", account=self.account, name="Car insurance", amount="1200",
                  due=add_months(TODAY, 4).isoformat(), cadence="Yearly")
        self.post(self.alex, "/budgets", category="Groceries", amount="500")
        page = self.get(self.alex, "/budgets/plan?month=next").data.decode()
        first = add_months(TODAY.replace(day=1), 1)
        last = add_months(first, 1) - timedelta(days=1)
        pay_days = [TODAY - timedelta(days=6) + timedelta(days=14 * n) for n in range(1, 8)]
        income = 100000 * sum(1 for d in pay_days if first <= d <= last)
        self.assertIn(f"{first.strftime('%B')}: a job for every dollar", page)
        self.assertIn("Acme Payroll", page)
        self.assertEqual(self.figure(page, "Coming in"), money(income))
        self.assertIn("Parkside Apts", page)  # rent, found on its own
        self.assertIn("Set aside for bills that don't come every month", page)
        self.assertIn("$1,200.00 yearly", page)
        self.assertIn("$100.00", page)  # $1,200 a year is $100 a month
        self.assertIn("Groceries", page)
        planned = 140000 + 10000 + 50000
        self.assertEqual(self.figure(page, "Planned"), money(planned))
        self.assertEqual(self.figure(page, "Left to plan"), money(income - planned))

        # A goal with a date gets its monthly amount in the plan.
        self.post(self.alex, "/savings", name="Beach trip", target="1800", target_date=add_months(TODAY, 12).isoformat(),
                  account="", saved="0", priority="1")
        page = self.get(self.alex, "/budgets/plan?month=next").data.decode()
        self.assertIn("Beach trip", page)
        self.assertNotEqual(self.figure(page, "Planned"), money(planned))

        # Typing a different income for the month.
        self.post(self.alex, "/budgets/plan", month="next", income="10,000")
        page = self.get(self.alex, "/budgets/plan?month=next").data.decode()
        self.assertEqual(self.figure(page, "Coming in"), "$10,000.00")
        self.assertIn("What you entered", page)
        self.assertEqual(self.app_rows("SELECT month, income FROM month_plan")[0]["income"], 1000000)
        self.assertNotIn("What you entered", self.get(self.alex, "/budgets/plan").data.decode())  # only that month
        self.post(self.alex, "/budgets/plan", month="next", action="clear", income="")
        self.assertEqual(self.app_rows("SELECT * FROM month_plan"), [])
        self.assertIn(b"Monthly plan", self.get(self.alex, "/budgets").data)


class SetUserStdinTest(AdminBase):
    def test_password_from_stdin_and_prompt(self):
        result = self.runner.invoke(args=["set-user", "2", "sam", "Sam", "--password-stdin"], input="a-long-test-passphrase\n")
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertNotIn("a-long-test-passphrase", result.output)
        self.assertEqual(self.app_rows("SELECT username, name, slot FROM app_user WHERE slot=2")[0],
                         dict(username="sam", name="Sam", slot=2))
        short = self.runner.invoke(args=["set-user", "2", "sam", "Sam", "--password-stdin"], input="short\n")
        self.assertNotEqual(short.exit_code, 0)
        # Without either option it asks twice, hidden.
        asked = self.runner.invoke(args=["set-user", "2", "sam", "Sam"], input="another-long-passphrase\nanother-long-passphrase\n")
        self.assertEqual(asked.exit_code, 0, asked.output)
        self.assertIn("Repeat for confirmation", asked.output)
