import io
import os
import re
import tempfile
import unittest
from datetime import date
from pathlib import Path

import pyotp
from cryptography.fernet import Fernet

from unittest import mock

from household import create_app, logos
from household.finance import cents, next_due, plan_values, scenario


class FinanceTest(unittest.TestCase):
    def test_decimal_signs_and_exact_pennies(self):
        self.assertEqual(cents("($1,234.03)"), -123403)
        self.assertEqual(cents("+.05"), 5)
        for malformed in ("1,00", "1.001", "1e3", "NaN"):
            with self.assertRaises(ValueError):
                cents(malformed)

    def test_bill_rolls_back_to_original_day(self):
        self.assertEqual(next_due("2024-01-31", 31, "Monthly"), "2024-02-29")
        self.assertEqual(next_due("2024-02-29", 31, "Monthly"), "2024-03-31")

    def test_home_planner(self):
        values = plan_values(dict(name="Sample", price="300000", down="60000", rate="6",
                                  years="30", closing="9000", extras="600", income="9000",
                                  debts="350", savings="80000"))
        self.assertEqual(scenario(values)["housing"], 203892)
        self.assertEqual(scenario(values)["remaining"], 1100000)
        self.assertEqual(str(scenario(values)["dti"]), "26.5")
        values["rate"] = "0"
        self.assertEqual(scenario(values)["housing"], 126667)


class HouseholdCase(unittest.TestCase):
    """Shared fixture: a fresh database with two spouses."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        # Tests never reach out to company websites for logos.
        fetch = mock.patch.object(logos, "fetch", return_value=None)
        self.logo_fetch = fetch.start()
        self.addCleanup(fetch.stop)
        settings = dict(TESTING=True, SECRET_KEY="test-only-" * 8, MFA_KEY=Fernet.generate_key().decode())
        pg = os.environ.get("HOUSEHOLD_TEST_POSTGRES")
        if pg:
            # Create an isolated, disposable schema even if the test server already has other databases.
            import psycopg

            schema = "test_" + os.urandom(8).hex()
            admin = psycopg.connect(pg, autocommit=True)
            self.addCleanup(admin.close)
            admin.execute(f"CREATE SCHEMA {schema}")
            self.addCleanup(admin.execute, f"DROP SCHEMA {schema} CASCADE")
            settings["DATABASE_URL"] = psycopg.conninfo.make_conninfo(pg, options=f"-c search_path={schema}")
        else:
            settings["SQLITE_PATH"] = str(Path(self.temp.name) / "test.sqlite3")
        settings.update(BACKUP_DIR=str(Path(self.temp.name) / "backups"), BACKUP_SCRYPT_N=1 << 12)
        self.app = create_app(settings)
        self.runner = self.app.test_cli_runner()
        self.cli("init-db")
        self.cli("init-db")
        for slot, name in (("1", "Alex"), ("2", "Sam")):
            self.cli("set-user", slot, name.lower(), name, "--password", "long-test-passphrase")
        self.alex = self.app.test_client()
        self.sam = self.app.test_client()

    def app_rows(self, query, params=()):
        """Read the test database directly, as a list of dicts."""
        if self.app.config.get("DATABASE_URL"):
            import psycopg
            from psycopg.rows import dict_row

            with psycopg.connect(self.app.config["DATABASE_URL"], row_factory=dict_row) as conn:
                return list(conn.execute(query.replace("?", "%s"), params))
        import sqlite3

        conn = sqlite3.connect(self.app.config["SQLITE_PATH"])
        conn.row_factory = sqlite3.Row
        try:
            return [dict(row) for row in conn.execute(query, params)]
        finally:
            conn.close()

    def cli(self, *args):
        result = self.runner.invoke(args=list(args))
        self.assertEqual(result.exit_code, 0, repr(result.exception) + result.output)

    def get(self, client, path):
        return client.get(path, base_url="https://localhost")

    def post(self, client, path, /, **fields):
        with client.session_transaction(base_url="https://localhost") as state:
            fields["csrf"] = state["csrf"]
        return client.post(path, base_url="https://localhost", data=fields)

    def start(self, client, username):
        self.get(client, "/login")
        response = self.post(client, "/login", username=username, password="long-test-passphrase")
        self.assertEqual(response.location, "/mfa")
        return self.get(client, "/mfa")

    def enroll(self, client, username):
        response = self.start(client, username)
        seed = re.search(rb"<code>([A-Z2-7]+)</code>", response.data).group(1).decode()
        self.seeds = getattr(self, "seeds", {})
        self.seeds[username] = seed
        qr = self.get(client, "/mfa/qr")
        self.assertEqual(qr.mimetype, "image/svg+xml")
        self.assertEqual(self.get(client, "/").location, "/mfa")
        otp = pyotp.TOTP(seed).now()
        self.assertEqual(self.post(client, "/mfa", code=otp).location, "/")
        return otp

    def add_account(self, client, name, owner, kind, opening):
        response = self.post(client, "/accounts", name=name, owner=owner, kind=kind,
                             institution="Wells Fargo", opened="2025-01-01", opening=opening)
        self.assertEqual(response.status_code, 302)
        page = self.get(client, "/").data
        self.assertIn(name.encode(), page)
        return re.search(rb'href="(/accounts/[a-f0-9]+)">' + name.encode(), page).group(1).decode()

    def upload(self, client, path, payload, **fields):
        self.post(client, path, file=(io.BytesIO(payload), "export.csv"),
                  date=fields.pop("date", "Date"), memo="Description",
                  amount=fields.pop("amount", "Amount"), **fields)


class HouseholdTest(HouseholdCase):
    def test_access_scope_and_revocation(self):
        self.assertEqual(self.get(self.alex, "/").location, "/login")
        self.assertEqual(self.alex.post("/logout", base_url="https://localhost").location, "/login")
        self.assertEqual(self.alex.get("/", base_url="https://invalid.example").status_code, 400)
        self.assertEqual(self.get(self.alex, "/health").status_code, 200)
        otp = self.enroll(self.alex, "alex")
        self.enroll(self.sam, "sam")
        self.add_account(self.alex, "AlexChecking", "1", "Checking", "250.00")
        sam_account = self.add_account(self.sam, "SamMortgage", "2", "Mortgage", "-100.00")
        self.add_account(self.sam, "JointAccount", "0", "Savings", "50.00")
        self.assertIn(b"$200.00", self.get(self.alex, "/accounts").data)  # net worth lives on Accounts
        self.post(self.sam, sam_account + "/entry", posted="2025-01-02", amount="20.00",
                  memo="Mortgage principal", category="Transfer")
        self.assertIn(b"Mortgage principal", self.get(self.alex, "/").data)
        my_view = self.get(self.alex, "/?view=mine").data
        self.assertIn(b"AlexChecking", my_view)
        self.assertNotIn(b"SamMortgage", my_view)
        self.assertNotIn(b"JointAccount", my_view)
        self.assertNotIn(b"Mortgage principal", my_view)
        self.assertIn(b"SamMortgage", self.get(self.alex, "/?view=spouse").data)
        self.assertEqual(self.get(self.alex, sam_account).status_code, 200)
        self.post(self.alex, sam_account + "/edit", name="MortgageRenamed", owner="2")
        self.assertIn(b"MortgageRenamed", self.get(self.sam, "/").data)
        second_browser = self.app.test_client()
        self.start(second_browser, "alex")
        self.assertEqual(self.post(second_browser, "/mfa", code=otp).status_code, 200)
        self.assertEqual(self.get(second_browser, "/").location, "/mfa")
        self.cli("reset-mfa", "1", "--yes")
        self.assertEqual(self.get(self.alex, "/").location, "/login")
        self.assertEqual(self.get(self.sam, "/").status_code, 200)

    def test_import_reconcile_and_exclude(self):
        self.enroll(self.alex, "alex")
        account = self.add_account(self.alex, "Checking", "0", "Checking", "100.00")
        payload = b"Date,Description,Amount,ID\n2025-01-02,Grocery,-20.00,unique-1\n"
        self.upload(self.alex, account + "/import", payload, reference="ID")
        self.assertIn(b"1 added", self.get(self.alex, account).data)
        self.upload(self.alex, account + "/import", payload, reference="ID")
        self.assertIn(b"1 already present", self.get(self.alex, account).data)
        broken = (b"Date,Description,Amount,ID\n2025-01-02,MustRollback,-9,unique-2\n"
                  b"2025-01-02,Grocery,-25.00,unique-1\n")
        self.upload(self.alex, account + "/import", broken, reference="ID")
        self.post(self.alex, account + "/statement", ending="2025-01-31", observed="80")
        page = self.get(self.alex, account).data
        self.assertNotIn(b"MustRollback", page)
        self.assertIn(b"CSV rejected", page)
        self.assertIn(b"Matched", page)
        entry = re.search(rb'action="([^"]+/entry/[a-f0-9]+)/status', page).group(1).decode()
        self.post(self.alex, entry + "/category", category="Groceries")
        self.assertRegex(self.get(self.alex, account).data.decode(), r'<option[^>]*\bselected\b[^>]*>Groceries')
        self.post(self.alex, entry + "/status", status="exclude")
        self.assertNotIn(b"Matched", self.get(self.alex, account).data)
        self.assertNotIn(b"Grocery", self.get(self.alex, "/").data)
        self.post(self.alex, entry + "/status", status="include")
        self.assertIn(b"Matched", self.get(self.alex, account).data)
        self.assertIn(b"Grocery", self.get(self.alex, "/").data)

    def test_bills_shopping_and_planner(self):
        self.enroll(self.alex, "alex")
        account = self.add_account(self.alex, "Checking", "0", "Checking", "100.00")
        self.post(self.alex, "/bills", account=account.split("/")[-1], name="Utility",
                  due="2025-01-31", cadence="Monthly", amount="35")
        bills = self.get(self.alex, "/bills").data
        advance = re.search(rb'action="(/bills/[a-f0-9]+/advance)"', bills).group(1).decode()
        self.post(self.alex, advance, due="2025-01-31")
        self.post(self.alex, advance, due="2025-01-31")
        self.assertIn(b"2025-02-28", self.get(self.alex, "/bills").data)
        payload = b"Order Date,Description,Total,ID\n2025-01-09,Desk lamp,41.50,ORDER-1\n"
        for _ in range(2):
            self.upload(self.alex, "/shopping", payload, date="Order Date", amount="Total",
                        reference="ID", owner="0")
        shopping = self.get(self.alex, "/shopping").data
        self.assertEqual(shopping.count(b"Desk lamp"), 1)
        self.assertIn(b"$100.00", self.get(self.alex, "/").data)
        # The home purchase planner became Projects after the house was bought.
        self.assertEqual(self.get(self.alex, "/planner").location, "/projects")


if __name__ == "__main__":
    unittest.main()
