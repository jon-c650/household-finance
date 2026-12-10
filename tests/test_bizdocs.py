import io

import test_business
from test_papers import pdf, photo


class BusinessDocumentsTest(test_business.BusinessTest):
    def save(self, *files, **fields):
        return self.post(self.alex, "/business/documents", **{**dict(business=self.biz, kind="contract", client=self.client_id, note="Signed"),
                                                             **fields}, files=[(io.BytesIO(body), name) for name, body in files])

    def docs(self):
        return {r["filename"]: r for r in self.app_rows("SELECT * FROM business_document")}

    def page(self, query=""):
        return self.get(self.alex, f"/business/documents?b={self.biz}{query}").data.decode()

    def test_documents_are_kept_found_and_removed(self):
        self.assertIn("Nothing saved yet", self.page())
        self.save(("Support agreement.pdf", pdf("Agreement")), ("Rack.png", photo("Rack")))
        self.save(("Prices.xlsx", b"PK\x03\x04 sheet"), client="", kind="other", note="")
        docs = self.docs()
        self.assertEqual({n: (d["client"], d["kind"], d["mime"]) for n, d in docs.items()}, {
            "Support agreement.pdf": (self.client_id, "contract", "application/pdf"), "Rack.png": (self.client_id, "contract", "image/jpeg"),
            "Prices.xlsx": (None, "other", "application/octet-stream")})
        mine, theirs = self.page("&client=own"), self.page(f"&client={self.client_id}")
        self.assertIn(">Prices<", mine)
        self.assertNotIn(">Support agreement<", mine)
        self.assertIn(">Support agreement<", theirs)
        self.assertNotIn(">Prices<", theirs)
        self.assertNotIn(">Prices<", self.page("&q=signed"))
        self.assertIn("No documents match", self.page("&kind=tax"))

        sent = self.get(self.alex, f"/business/documents/{docs['Prices.xlsx']['id']}/file")  # Office files only download
        self.assertEqual((sent.data, sent.headers["Content-Disposition"].split(";")[0]), (b"PK\x03\x04 sheet", "attachment"))
        link = f"/business/documents/{docs['Support agreement.pdf']['id']}"
        self.assertTrue(self.get(self.alex, link + "/file").headers["Content-Disposition"].startswith("inline"))
        self.assertEqual(self.app.test_client().get(link + "/file", base_url="https://localhost").location, "/login")
        self.post(self.alex, link, title="Agreement 2026", kind="tax", client="", note="Two years")
        row = self.docs()["Support agreement.pdf"]
        self.assertEqual((row["title"], row["kind"], row["client"], row["note"]), ("Agreement 2026", "tax", None, "Two years"))
        self.post(self.alex, link, action="delete")
        self.assertEqual(len(self.docs()), 2)
        self.assertEqual(len(self.app_rows("SELECT document FROM business_document_file")), 2)

    def test_invoices_are_in_the_clients_documents(self):
        page = self.draft("300")
        theirs = self.page(f"&client={self.client_id}")
        for expected in (">Invoice G-2001<", "Draft", "$300.00", f'href="{page}/pdf"'):
            self.assertIn(expected, theirs)
        self.assertNotIn(">Invoice G-2001<", self.page("&client=own"))
        self.assertIn(">Invoice G-2001<", self.page("&kind=invoice&q=g-2001"))
        self.assertNotIn(">Invoice G-2001<", self.page("&kind=tax"))
        for query, how in (("", "inline"), ("?download=1", "attachment")):
            self.assertTrue(self.get(self.alex, page + "/pdf" + query).headers["Content-Disposition"].startswith(how))
        self.save(("Old invoice.pdf", pdf("QB")), kind="invoice")  # ones made elsewhere can be filed with them
        self.assertIn(">Old invoice<", self.page("&kind=invoice"))
        self.post(self.alex, page + "/delete")
        self.assertNotIn(">Invoice G-2001<", self.page())

    def test_wrong_files_and_other_businesses_are_refused(self):
        self.save(("good.pdf", pdf("ok")), ("page.html", b"<script>alert(1)</script>"))  # all or nothing
        self.save(("empty.txt", b""))
        self.save(("ok.pdf", pdf("ok")), kind="nonsense")
        self.post(self.alex, "/business", name="Gig Two", owner="1", email="two@example.com", next_number="1", prefix="", terms_days="15")
        other = next(r["id"] for r in self.app_rows("SELECT id, name FROM business") if r["name"] == "Gig Two")
        self.save(("ok.pdf", pdf("ok")), business=other)  # the client belongs to the first business
        self.assertEqual(self.docs(), {})
        self.save(("w9.pdf", pdf("ok")), business=other, client="")
        self.assertNotIn(">w9<", self.page())

    def test_large_files(self):
        self.save(("big.pdf", pdf("ok") + b"\n%" + b"x" * 16_000_000))
        self.assertEqual(len(self.docs()), 1)
