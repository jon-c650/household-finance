"""Invoice arithmetic, dates and the PDF. No database or network."""
import io
import re
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from fpdf import FPDF
from fpdf.fonts import FontFace
from PIL import Image, ImageOps

from .finance import next_due

CADENCES = ("Monthly", "Quarterly", "Yearly")
KINDS = {"service": "Services", "product": "Products"}
STYLES = {"classic": "Classic", "panel": "Shaded panel, logo on the right", "band": "Color band", "simple": "Simple, no color"}
DESIGN = dict(style="classic", accent="#1c5cab", title="Invoice", message="", footer="", show_name=1, show_quantity=1, logo=None)
MAX_LOGO = 5_000_000


def quantity(raw):
    """A quantity such as 1 or 2.5, in hundredths."""
    try:
        value = Decimal((raw or "1").strip() or "1")
    except InvalidOperation:
        raise ValueError("Enter the quantity as a number, like 1 or 2.5.") from None
    if not value.is_finite() or not 0 < value <= 100000 or value != value.quantize(Decimal("0.01")):
        raise ValueError("Enter the quantity as a number, like 1 or 2.5.")
    return int(value * 100)


def quantity_text(hundredths):
    return str(hundredths // 100) if hundredths % 100 == 0 else f"{hundredths / 100:.2f}".rstrip("0")


def line_amount(hundredths, rate):
    return int((Decimal(hundredths) * rate / 100).quantize(Decimal(1), ROUND_HALF_UP))


def period_label(day_value, cadence):
    """What a repeating invoice covers: 'December 2026', 'Oct to Dec 2026' or '2026'."""
    if cadence == "Monthly":
        return day_value.strftime("%B %Y")
    if cadence == "Yearly":
        last = date.fromisoformat(next_due(day_value.replace(day=1).isoformat(), 1, "Yearly"))
        return f"{day_value.strftime('%b %Y')} to {date(last.year - (last.month == 1), (last.month - 2) % 12 + 1, 1).strftime('%b %Y')}"
    last = day_value.month + 2
    end = date(day_value.year + (last > 12), (last - 1) % 12 + 1, 1)
    return f"{day_value.strftime('%b %Y')} to {end.strftime('%b %Y')}"


def upcoming(start, anchor, cadence, today):
    """``start`` moved forward by whole periods until it is ``today`` or later."""
    while start < today.isoformat():
        start = next_due(start, anchor, cadence)
    return start


def deposit_method(memo):
    """How a client's money arrived, going by the bank's wording: 'Zelle', 'Venmo', 'Check' or None. Banks don't say who
    wrote a check, so any deposit made by phone, at a branch or at a machine may be one."""
    text = memo.casefold()
    for name in ("Zelle", "Venmo"):
        if name.casefold() in text:
            return name
    if re.search(r"direct dep|payroll|intuit|stripe|paypal|square|interest|transfer|cash dep|returned|reversal", text):
        return None
    return "Check" if re.search(r"\b(mobile|remote|online|atm|branch|counter|teller|check|e)[ -]*(check[ -]*)?deposit|"
                                r"\bdeposit (made )?(in|at) (a )?(branch|atm)|^deposit\b", text) else None


def status(invoice, today):
    """(key, label) for an invoice with total, paid and pay_state."""
    if invoice["status"] == "void":
        return "void", "Void"
    if invoice["status"] == "draft":
        return "draft", "Draft"
    if invoice["total"] and invoice["paid"] >= invoice["total"]:
        return "paid", "Paid"
    if invoice["status"] == "sending":
        return "sending", "Sending"
    if invoice["pay_state"] == "processing":
        return "processing", "Payment on its way"
    if invoice["due"] < today.isoformat():
        return "overdue", "Past due"
    return ("partial", "Partly paid") if invoice["paid"] else ("sent", "Sent")


def usd(amount):
    return f"{'-' if amount < 0 else ''}${abs(amount) / 100:,.2f}"


def nice(iso):
    return date.fromisoformat(iso).strftime("%B %-d, %Y")


def _plain(text):
    """The PDF's built-in fonts cover Western European letters; swap typographic marks, '?' for the rest."""
    for mark, plain in (("—", "-"), ("–", "-"), ("’", "'"), ("‘", "'"), ("“", '"'), ("”", '"'), ("…", "..."), ("•", "-")):
        text = text.replace(mark, plain)
    return text.encode("latin-1", "replace").decode("latin-1")


def logo_png(payload):
    """An uploaded logo as a PNG no larger than it needs to be, or ValueError."""
    if len(payload) > MAX_LOGO:
        raise ValueError("Use a logo under 5 MB.")
    try:
        image = Image.open(io.BytesIO(payload), formats=("PNG", "JPEG", "WEBP", "GIF"))
        if image.width * image.height > 40_000_000:
            raise ValueError("too large")
        image = ImageOps.exif_transpose(image).convert("RGBA")
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        raise ValueError("Use a PNG or JPEG picture for the logo.") from None
    edges = image.getchannel("A").getbbox()  # trim empty transparent space around the artwork
    if not edges:
        raise ValueError("That logo is completely transparent.")
    image = image.crop(edges)
    image.thumbnail((900, 450))
    out = io.BytesIO()
    image.save(out, "PNG", optimize=True)
    return out.getvalue()


def rgb(color):
    return tuple(int(color[i:i + 2], 16) for i in (1, 3, 5)) if re.fullmatch(r"#[0-9a-fA-F]{6}", color or "") else (28, 92, 171)


def _light(color):
    """How light a color looks, from 0 to 1 (WCAG relative luminance)."""
    r, g, b = ((c / 255 / 12.92) if c <= 10 else ((c / 255 + .055) / 1.055) ** 2.4 for c in rgb(color))
    return .2126 * r + .7152 * g + .0722 * b


def on_color(color):
    """Black or white text, whichever is easier to read on ``color``."""
    return "#1c2430" if _light(color) > .3 else "#ffffff"


def text_color(design):
    """The accent for text on white paper; dark ink when the accent is too pale to read or the style has none."""
    return "#1c2430" if design["style"] == "simple" or _light(design["accent"]) > .3 else design["accent"]


def tint(design):
    """A pale wash of the accent, for shading behind dark text."""
    return "#{:02x}{:02x}{:02x}".format(*(round(255 - (255 - c) * .1) for c in rgb(design["accent"])))


def groups(lines):
    """Lines under Services and Products, as (heading, lines, subtotal). One untitled group when they're all one kind."""
    kinds = [k for k in KINDS if any(l["kind"] == k for l in lines)]
    if len(kinds) < 2:
        return [(None, lines, None)]
    return [(KINDS[k], [l for l in lines if l["kind"] == k], sum(l["amount"] for l in lines if l["kind"] == k)) for k in kinds]


def pdf(business, invoice, lines, pay_url=None, design=None, ways=()):
    """``ways`` are other ways to pay: dicts with a label, color, link (or None) and hint."""
    design = design or DESIGN
    doc = FPDF(format="Letter", unit="pt")
    doc.set_margins(54, 54, 54)
    doc.set_auto_page_break(True, 54)
    doc.set_title(_plain(f"{design['title']} {invoice['number']}"))
    doc.set_author(_plain(business["name"]))
    doc.add_page()
    ink, soft, accent = (28, 36, 48), (95, 107, 124), rgb(text_color(design))
    width, band = doc.epw, design["style"] == "band"
    title = ("TEST " if invoice["test"] else "") + design["title"].upper()

    def text(value, size=10, style="", color=ink, align="L", w=0, x=None):
        doc.set_font("Helvetica", style, size)
        doc.set_text_color(*color)
        doc.set_x(doc.l_margin if x is None else x)
        doc.multi_cell(w or width, size * 1.4, _plain(value), align=align, new_x="LMARGIN", new_y="NEXT")

    half, right = width * .55, doc.l_margin + width * .58
    named = design["show_name"] or not design["logo"]
    terms = "Due on receipt" if invoice["due"] <= invoice["issued"] else \
        f"Net {(date.fromisoformat(invoice['due']) - date.fromisoformat(invoice['issued'])).days} days"

    def logo(top, most, tall, on_right=False):
        """Draw the logo and return where it ends."""
        picture = Image.open(io.BytesIO(design["logo"]))
        scale = min(most / picture.width, tall / picture.height)
        w, h = picture.width * scale, picture.height * scale
        doc.image(picture, doc.l_margin + width - w if on_right else doc.l_margin, top, w, h)
        return top + h

    if design["style"] == "panel":
        top = doc.get_y()
        end = logo(top, 190, 100, True) if design["logo"] else top
        text(title, 17, "B", accent, w=half)
        if named:
            text(business["name"], 10.5, "B", w=half)
        text("\n".join(p for p in (business["address"], business["phone"], business["email"]) if p), 9.5, w=half)
        top = max(end, doc.get_y()) + 18

        def inside():
            doc.set_y(top + 16)
            text("Bill to", 9, "B", w=half)
            first, _, rest = invoice["bill_to"].partition("\n")
            text(first, 13, color=accent, w=half)
            if rest:
                text(rest, 10.5, w=half)
            left = doc.get_y()
            doc.set_y(top + 16)
            text("Invoice details", 9, "B", w=width * .42, x=right)
            text(f"Invoice no.: {invoice['number']}\nTerms: {terms}\nInvoice date: {nice(invoice['issued'])}\nDue date: {nice(invoice['due'])}",
                 10.5, w=width * .42, x=right)
            return max(left, doc.get_y()) + 16
        with doc.offset_rendering():  # measure first, because the shading has to go underneath
            end = inside()
        doc.set_fill_color(*rgb(tint(design)))
        doc.rect(0, top, doc.w, end - top, style="F")
        doc.set_fill_color(255, 255, 255)
        inside()
        doc.set_y(end + 22)
    else:
        if band:
            doc.set_fill_color(*rgb(design["accent"]))
            doc.rect(0, 0, doc.w, 84, style="F")
            doc.set_fill_color(255, 255, 255)  # or the table's cells are filled with the band's color too
            over = rgb(on_color(design["accent"]))
            doc.set_y(28)
            text(title, 22, "B", over, "R", width * .42, right)
            title_end = doc.get_y()
            if named:
                doc.set_y(30)
                text(business["name"], 17, "B", over, w=half)
            doc.set_y(max(104, title_end + 10, doc.get_y() + 10))
        top = doc.get_y()
        if design["logo"]:
            doc.set_y(logo(top, 190, 72) + 10)
        if not band and named:
            text(business["name"], 17, "B", w=half)
        text("\n".join(p for p in (business["address"], business["phone"], business["email"]) if p), 9.5, color=soft, w=half)
        left_end = doc.get_y()
        doc.set_y(top)
        if not band:
            text(title, 17, "B", accent, "R", width * .42, right)
        text(f"No. {invoice['number']}", 10, color=soft, align="R", w=width * .42, x=right)
        doc.set_y(max(left_end, doc.get_y()) + 26)

        top = doc.get_y()
        text("BILL TO", 8, "B", soft)
        text(invoice["bill_to"], 10.5, w=half)
        left_end = doc.get_y()
        doc.set_y(top)
        text(f"Date: {nice(invoice['issued'])}", 10, align="R", w=width * .42, x=right)
        text("Due on receipt" if terms == "Due on receipt" else f"Due: {nice(invoice['due'])}", 10, "B", align="R", w=width * .42, x=right)
        doc.set_y(max(left_end, doc.get_y()) + 24)

    detailed = design["show_quantity"]
    doc.set_font("Helvetica", "", 10)
    doc.set_text_color(*ink)
    doc.set_draw_color(215, 221, 230)
    heading = FontFace(emphasis="BOLD", color=accent)
    described = any(l["detail"] for l in lines)
    columns = [("Service or product" if described else "Description", 50 if detailed else 80, "LEFT")]
    if described:
        columns = [(columns[0][0], columns[0][1] / 2, "LEFT"), ("Details", columns[0][1] / 2, "LEFT")]
    columns += ([("Qty", 16, "RIGHT"), ("Rate", 17, "RIGHT"), ("Amount", 17, "RIGHT")] if detailed else [("Amount", 20, "RIGHT")])
    bold = FontFace(emphasis="BOLD")
    with doc.table(width=width, col_widths=tuple(c[1] for c in columns), text_align=tuple(c[2] for c in columns),
                   borders_layout="HORIZONTAL_LINES", line_height=15, padding=5, headings_style=heading) as table:
        table.row([c[0] for c in columns])
        for name, members, subtotal in groups(lines):
            if name:
                row = table.row()
                row.cell(name, colspan=len(columns) - 1, style=bold)
                row.cell(usd(subtotal), style=bold)
            for l in members:
                row = table.row()
                row.cell(_plain(l["description"]), style=bold if described else None)
                if described:
                    row.cell(_plain(l["detail"]))
                if detailed:
                    row.cell(_plain(f"{quantity_text(l['quantity'])} {l['unit']}".strip()))
                    row.cell(usd(l["rate"]))
                row.cell(usd(l["amount"]))
    doc.ln(14)
    if invoice["paid"]:
        text(f"Total  {usd(invoice['total'])}", 10, align="R")
        text(f"Paid  -{usd(invoice['paid'])}", 10, align="R")
    text(f"Amount due  {usd(max(0, invoice['total'] - invoice['paid']))}", 14, "B", accent, align="R")
    if invoice["total"] and invoice["paid"] >= invoice["total"]:
        text("Paid in full", 13, "B", (30, 120, 50), align="R")
    doc.ln(14)
    buttons = [dict(label="Pay online", color=text_color(design), link=pay_url)] if pay_url else []
    buttons += ways
    if buttons and doc.will_page_break(40 + 15 * len(ways)):
        doc.add_page()
    x = doc.l_margin
    for button in buttons:
        size, label = 11, _plain(button["label"])
        doc.set_font("Helvetica", "B", size)
        while doc.get_string_width(label) + 36 > width and size > 5:  # a very long Zelle address
            size -= .5
            doc.set_font("Helvetica", "B", size)
        wide = min(width, doc.get_string_width(label) + 36)
        if x > doc.l_margin and x + wide > doc.l_margin + width:
            x = doc.l_margin
            doc.set_y(doc.get_y() + 36)
        doc.set_fill_color(*rgb(button["color"]))
        doc.rect(x, doc.get_y(), wide, 28, style="F", round_corners=True, corner_radius=13.9)  # fpdf squares off half the height or more
        doc.set_text_color(*rgb(on_color(button["color"])))
        top = doc.get_y()
        doc.set_x(x)
        doc.cell(wide, 28, label, align="C", link=button["link"] or "")
        doc.set_y(top)
        x += wide + 10
    if buttons:
        doc.set_fill_color(255, 255, 255)
        doc.set_y(doc.get_y() + 38)
    for way in ways:
        text(way["hint"], 10, color=soft)
    if ways:
        doc.ln(6)
    for note in (invoice["note"], business["pay_note"]):
        if note:
            text(note, 10, color=soft)
            doc.ln(6)
    if design["footer"]:
        doc.ln(8)
        doc.line(doc.l_margin, doc.get_y(), doc.l_margin + width, doc.get_y())
        doc.ln(8)
        text(design["footer"], 9, color=soft)
    return bytes(doc.output())
