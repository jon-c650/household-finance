"""Business documents: contracts, tax forms, insurance and other papers, for a client or the business itself.

Files are only kept and handed back. They are never read, and never sent to clients or any other service.
Invoices made here are listed too, straight from the invoice, so the list is never out of step with it.
"""
import io
from uuid import uuid4

from flask import abort, flash, g, redirect, request, send_file, url_for

from . import papers
from .finance import label

KINDS = {"invoice": "Invoices", "contract": "Contracts & agreements", "quote": "Proposals & quotes", "tax": "Tax forms (W-9, 1099)", "insurance": "Insurance",
         "license": "Licenses & registration", "project": "Project & technical", "vendor": "Vendors & purchases", "other": "Other"}
# Office files are kept as they are and only ever downloaded, never opened in the browser.
OFFICE = (".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".odt", ".ods", ".csv", ".txt")
DOWNLOAD = "application/octet-stream"


def register(app, ctx, core):
    sql, mutation, audit, get_row = ctx.sql, ctx.mutation, ctx.audit, core.get_row

    def pick(b, form):
        """(kind, client) chosen on a form. An archived client's papers can still be filed."""
        kind, client = form.get("kind"), form.get("client") or None
        if kind not in KINDS:
            raise ValueError("Choose what kind of document this is.")
        if client and not sql("SELECT 1 FROM business_client WHERE id=? AND business=?", (client, b["id"])).fetchone():
            raise ValueError("Choose a client.")
        return kind, client

    note = lambda form: " ".join((form.get("note") or "").split())[:300]

    @app.get("/business/documents")
    def business_documents():
        b = core.current()
        if not b:
            return redirect(url_for("business_home"))
        rows = [dict(r, kind_name=KINDS.get(r["kind"], "Other")) for r in sql(
            """SELECT business_document.*, business_client.name AS client_name FROM business_document
               LEFT JOIN business_client ON business_client.id=business_document.client
               WHERE business_document.business=? ORDER BY uploaded DESC, title""", (b["id"],))]
        rows += [dict(invoice=i, client=i["client"], client_name=i["client_name"], kind="invoice", kind_name="Invoices", title=f"Invoice {i['number']}",
                      note=i["note"], filename="", uploaded=i["created"]) for i in core.invoice_rows("invoice.business=?", (b["id"],))]
        rows.sort(key=lambda r: r["uploaded"], reverse=True)
        total, people = len(rows), core.clients(b)
        client, kind, q = request.args.get("client", ""), request.args.get("kind", ""), request.args.get("q", "").strip()[:60]
        if client:
            rows = [r for r in rows if (r["client"] or "own") == client]
        if kind:
            rows = [r for r in rows if r["kind"] == kind]
        if q:
            rows = [r for r in rows if q.casefold() in f"{r['title']} {r['note']} {r['filename']} {r['client_name'] or ''}".casefold()]
        return core.page("business_documents.html", b, documents=rows, total=total, kinds=KINDS, clients=people, client=client, kind=kind, q=q,
                         office=OFFICE, max_files=papers.MAX_FILES, max_mb=papers.MAX_UPLOAD // 1_000_000)

    @app.post("/business/documents")
    def business_documents_upload():
        b = get_row("business", request.form.get("business", ""))

        def save():
            kind, client = pick(b, request.form)
            files = papers.chosen_files(request.files.getlist("files"))
            for upload in files:
                name, payload, mime = papers.accept(upload)
                if not payload:
                    raise ValueError(f"{name} is empty. Nothing was saved.")
                if not mime and not name.lower().endswith(OFFICE):
                    raise ValueError(f"{name} can't be saved here. Use a PDF, photo, or Word, Excel, PowerPoint or text file. Nothing was saved.")
                document_id = uuid4().hex
                sql("INSERT INTO business_document VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (document_id, b["id"], client, kind, name.rsplit(".", 1)[0][:120] or name[:120], note(request.form), name,
                     mime or DOWNLOAD, len(payload), core.stamp(), g.user["username"]))
                sql("INSERT INTO business_document_file VALUES (?, ?)", (document_id, payload))
                audit("Business document saved", f"{b['name']} · {name}")
            flash(f"Saved {len(files)} document{'s' if len(files) != 1 else ''}.", "success")

        return mutation(save, "business_documents", b=b["id"], client=request.form.get("view") or None)

    @app.get("/business/documents/<document_id>/file")
    def business_document_file(document_id):
        row = get_row("business_document", document_id)
        content = sql("SELECT content FROM business_document_file WHERE document=?", (document_id,)).fetchone() or abort(404)
        name = row["filename"].rsplit(".", 1)[0] + ".jpg" if row["mime"] == "image/jpeg" else row["filename"]
        return send_file(io.BytesIO(bytes(content["content"])), mimetype=row["mime"], download_name=name,
                         as_attachment=row["mime"] == DOWNLOAD or bool(request.args.get("download")))

    @app.post("/business/documents/<document_id>")
    def update_business_document(document_id):
        row = get_row("business_document", document_id)
        b = get_row("business", row["business"])

        def save():
            if request.form.get("action") == "delete":
                sql("DELETE FROM business_document_file WHERE document=?", (document_id,))
                sql("DELETE FROM business_document WHERE id=?", (document_id,))
                audit("Business document deleted", f"{b['name']} · {row['filename']}")
                flash(f"Deleted {row['title']}.", "success")
                return
            kind, client = pick(b, request.form)
            sql("UPDATE business_document SET title=?, kind=?, client=?, note=? WHERE id=?",
                (label(request.form.get("title", "")), kind, client, note(request.form), document_id))
            audit("Business document updated", f"{b['name']} · {row['filename']}")
            flash("Document updated.", "success")

        return mutation(save, "business_documents", b=b["id"], client=request.form.get("view") or None)
