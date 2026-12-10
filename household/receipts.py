"""Receipt image handling and OCR.

Two OCR engines are supported:

* **Claude** (``ANTHROPIC_API_KEY`` set): the image is sent to the Claude API, which
  returns structured fields (merchant, date, total, tax, category, line items).
  This is far more accurate on crumpled thermal paper and gas-pump receipts, but
  it is an external service call. It is off unless the key is configured.
* **Tesseract** (local, installed in the Docker image): text is extracted on the
  VM and parsed with heuristics. Nothing leaves the network.

If neither is available the receipt is stored and the fields are entered by hand.
"""
import base64
import io
import json
import re
import logging
import os
from datetime import date

from .finance import CATEGORIES, guess_category, parse_receipt_text

log = logging.getLogger(__name__)

MAX_RECEIPT = 15_000_000
IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp", "image/heic", "image/heif", "image/gif"}
MAX_EDGE = 2200


def sniff(payload):
    """Identify the uploaded file from its bytes rather than trusting the browser."""
    if payload.startswith(b"%PDF-"):
        return "application/pdf"
    if payload.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if payload.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if payload[:4] == b"RIFF" and payload[8:12] == b"WEBP":
        return "image/webp"
    if payload[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if payload[4:12] in (b"ftypheic", b"ftypheix", b"ftypmif1", b"ftypmsf1", b"ftyphevc"):
        return "image/heic"
    return None


MAX_CARD_IMAGE = 8_000_000


def card_image(payload):
    """A picture of a card, for display: (bytes, mime). Rotated upright, at most 900 px wide,
    metadata stripped. PNGs stay PNG so transparent rounded corners survive."""
    if len(payload) > MAX_CARD_IMAGE:
        raise ValueError("Card pictures can be at most 8 MB.")
    mime = sniff(payload)
    if mime not in IMAGE_TYPES:
        raise ValueError("Upload the card picture as a JPEG, PNG, HEIC or WebP image.")
    try:
        from PIL import Image, ImageOps
        if mime in ("image/heic", "image/heif"):
            from pillow_heif import register_heif_opener
            register_heif_opener()
        image = ImageOps.exif_transpose(Image.open(io.BytesIO(payload)))
        image.thumbnail((900, 900))
        out = io.BytesIO()
        if mime == "image/png" or (image.mode in ("RGBA", "LA", "P") and "transparency" in image.info):
            image.convert("RGBA").save(out, "PNG", optimize=True)
            return out.getvalue(), "image/png"
        image.convert("RGB").save(out, "JPEG", quality=88, optimize=True)
        return out.getvalue(), "image/jpeg"
    except ValueError:
        raise
    except Exception as exc:  # corrupt or unsupported image data
        raise ValueError("That image couldn't be read. Try a JPEG or PNG.") from exc


def normalize(payload):
    """Return (bytes, mime). Images are auto-rotated, downscaled, re-encoded as JPEG and
    stripped of metadata such as GPS location. PDFs are stored unchanged."""
    if len(payload) > MAX_RECEIPT:
        raise ValueError("Receipt files can be at most 15 MB.")
    mime = sniff(payload)
    if mime == "application/pdf":
        return payload, mime
    if mime not in IMAGE_TYPES:
        raise ValueError("Upload a photo (JPEG, PNG, HEIC, WebP) or a PDF receipt.")
    try:
        from PIL import Image, ImageOps
        if mime in ("image/heic", "image/heif"):
            try:
                from pillow_heif import register_heif_opener
                register_heif_opener()
            except ImportError as exc:
                raise ValueError("HEIC photos need pillow-heif. Set your camera to JPEG "
                                 "(Settings → Camera → Formats → Most Compatible).") from exc
        image = Image.open(io.BytesIO(payload))
        image = ImageOps.exif_transpose(image)
        image.thumbnail((MAX_EDGE, MAX_EDGE))
        if image.mode not in ("RGB", "L"):
            image = image.convert("RGB")
        out = io.BytesIO()
        image.save(out, "JPEG", quality=85, optimize=True)
        return out.getvalue(), "image/jpeg"
    except ValueError:
        raise
    except Exception as exc:  # Pillow raises many types for corrupt files
        raise ValueError("That image could not be read. Try taking the photo again.") from exc


def tidy(payload):
    """Crop a receipt photo to the paper, straighten it and even out the lighting, like a scanner app.

    Returns new JPEG bytes, or None when the paper can't be found confidently (the photo is then kept as
    it is). Works on the normalized JPEG from normalize()."""
    try:
        import cv2
        import numpy as np

        image = cv2.imdecode(np.frombuffer(payload, np.uint8), cv2.IMREAD_COLOR)
        if image is None:
            return None
        height, width = image.shape[:2]
        scale = min(1.0, 900 / max(height, width))
        small = cv2.resize(image, (round(width * scale), round(height * scale)), interpolation=cv2.INTER_AREA)
        gray = cv2.GaussianBlur(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY), (5, 5), 0)
        frame = gray.shape[0] * gray.shape[1]
        quad = paper_corners(gray, frame, cv2, np)
        if quad is None:
            return None
        corners = order_corners(quad.reshape(4, 2).astype("float32") / scale, np)
        top_left, top_right, bottom_right, bottom_left = corners
        out_w = int(max(np.linalg.norm(top_right - top_left), np.linalg.norm(bottom_right - bottom_left)))
        out_h = int(max(np.linalg.norm(bottom_left - top_left), np.linalg.norm(bottom_right - top_right)))
        if out_w < 200 or out_h < 200:
            return None
        target = np.array([[0, 0], [out_w - 1, 0], [out_w - 1, out_h - 1], [0, out_h - 1]], dtype="float32")
        flat = cv2.warpPerspective(image, cv2.getPerspectiveTransform(corners, target), (out_w, out_h))
        trim_x, trim_y = max(2, out_w // 100), max(2, out_h // 100)  # drop the sliver of table at the edges
        return clean_up(flat[trim_y:out_h - trim_y, trim_x:out_w - trim_x], cv2, np)
    except Exception:  # never lose an upload over the tidy-up
        return None


def paper_corners(gray, frame, cv2, np):
    """Four corners of the receipt in the small image, or None if it fills the frame or can't be found."""
    edges = cv2.dilate(cv2.Canny(gray, 40, 140), np.ones((5, 5), np.uint8), iterations=2)
    contours, _ = cv2.findContours(edges, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    for contour in sorted(contours, key=cv2.contourArea, reverse=True)[:5]:
        approx = cv2.approxPolyDP(contour, 0.02 * cv2.arcLength(contour, True), True)
        area = cv2.contourArea(approx)
        if len(approx) == 4 and cv2.isContourConvex(approx) and 0.12 * frame < area < 0.92 * frame:
            return approx
    # No clean outline (a crumpled or curled receipt): take the largest patch of bright paper instead.
    _, mask = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    # Opening first drops thin bright streaks (wood grain, glare) that would otherwise join the paper.
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((25, 25), np.uint8))
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((15, 15), np.uint8))
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    # Every sizeable piece counts: a full-width barcode or fold can split one receipt into several.
    pieces = [c for c in contours if cv2.contourArea(c) > 0.02 * frame]
    if not pieces:
        return None
    box = cv2.boxPoints(cv2.minAreaRect(np.vstack(pieces)))
    paper_area = sum(cv2.contourArea(c) for c in pieces)
    if not 0.12 * frame < cv2.contourArea(box) < 0.92 * frame:
        return None
    # The box must be mostly paper, or the "paper" is really a bright background.
    if paper_area < 0.7 * cv2.contourArea(box):
        return None
    # And the paper must stand out from what's around it, not just be the sunnier half of one sheet.
    inside = np.zeros(gray.shape, np.uint8)
    cv2.drawContours(inside, [box.astype("int32")], -1, 255, -1)
    if cv2.mean(gray, mask=inside)[0] - cv2.mean(gray, mask=255 - inside)[0] < 60:
        return None
    return box.astype("int32")


def order_corners(points, np):
    """Top-left, top-right, bottom-right, bottom-left."""
    total, diff = points.sum(axis=1), np.diff(points, axis=1).ravel()
    return np.array([points[np.argmin(total)], points[np.argmin(diff)],
                     points[np.argmax(total)], points[np.argmax(diff)]], dtype="float32")


def clean_up(image, cv2, np):
    """Grayscale with shadows flattened and the paper pushed to white; the text stays smooth for OCR."""
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    # The paper's lighting without the text: close over the dark strokes, then blur. Dividing by it
    # flattens shadows and gradients.
    stroke = max(15, (min(gray.shape) // 40) | 1)
    background = cv2.morphologyEx(gray, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, (stroke, stroke)))
    background = cv2.GaussianBlur(background, (0, 0), stroke)
    flat = cv2.divide(gray, np.maximum(background, 1), scale=255)
    low = np.percentile(flat, 0.5)
    if low < 200:  # stretch so the darkest ink is near black and the paper is white
        flat = np.clip((flat.astype("float32") - low) * 255 / (250 - low), 0, 255).astype("uint8")
    ok, encoded = cv2.imencode(".jpg", flat, [cv2.IMWRITE_JPEG_QUALITY, 85])
    return encoded.tobytes() if ok else None


# --- Claude ----------------------------------------------------------------------
RECEIPT_SCHEMA = {
    "type": "object",
    "properties": {
        "is_receipt": {"type": "boolean"},
        "merchant": {"type": ["string", "null"]},
        "purchased": {"type": ["string", "null"], "description": "Purchase date as YYYY-MM-DD"},
        "total": {"type": ["number", "null"], "description": "Final amount paid in USD"},
        "tax": {"type": ["number", "null"]},
        "category": {"type": "string", "enum": [c for c in CATEGORIES if c not in ("Transfer",)]},
        "payment": {"type": ["string", "null"], "description": "Card brand and last four digits if shown"},
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"description": {"type": "string"}, "amount": {"type": ["number", "null"]}},
                "required": ["description", "amount"],
                "additionalProperties": False,
            },
        },
        "text": {"type": "string", "description": "A plain transcription of the receipt"},
    },
    "required": ["is_receipt", "merchant", "purchased", "total", "tax", "category", "payment", "items", "text"],
    "additionalProperties": False,
}

PROMPT = (
    "This is a photo or scan of a purchase receipt from a US household. Extract the fields "
    "in the schema. `total` is the final amount actually charged, including tax and tip "
    "(for fuel receipts, the fuel sale amount). Use the receipt's own date; if the year is "
    "abbreviated assume the most recent past year that fits. Choose the single best spending "
    "category: fuel stations are 'Gas & fuel', supermarkets 'Groceries', restaurants and "
    "coffee 'Dining', hardware stores 'Home improvement'. Keep at most 40 line items. If the "
    "image is not a receipt, set is_receipt to false and leave the other fields null or empty."
)


def claude_enabled():
    return bool(os.environ.get("ANTHROPIC_API_KEY"))


DEFAULT_CLAUDE_MODEL = "claude-opus-5-5"
DEFAULT_OLLAMA_MODEL = "qwen2.5vl:7b"


def _to_cents(value):
    try:
        return None if value in (None, "") else int(round(float(value) * 100))
    except (TypeError, ValueError):
        return None


def _clean(fields):
    """Normalize what any AI engine returned into the receipt fields the app stores."""
    total = _to_cents(fields.get("total"))
    tax = _to_cents(fields.get("tax"))
    return {
        "is_receipt": bool(fields.get("is_receipt", True)),
        "merchant": str(fields.get("merchant") or "")[:120] or None,
        "purchased": _valid_date(fields.get("purchased")),
        "total": total if total and total > 0 else None,
        "tax": tax if tax and tax > 0 else None,
        "category": fields.get("category") if fields.get("category") in CATEGORIES else None,
        "payment": str(fields.get("payment") or "")[:60] or None,
        "items": [{"description": str(item.get("description", ""))[:200], "amount": _to_cents(item.get("amount"))}
                  for item in (fields.get("items") or [])[:40] if isinstance(item, dict) and item.get("description")],
        "text": str(fields.get("text") or "")[:20000],
    }


def _claude_client(api_key=None, timeout=60.0):
    import anthropic

    return anthropic.Anthropic(api_key=api_key, timeout=timeout, max_retries=1) if api_key else \
        anthropic.Anthropic(timeout=timeout, max_retries=1)


def ocr_claude(payload, mime, api_key=None, model=None):
    client = _claude_client(api_key)
    data = base64.standard_b64encode(payload).decode()
    if mime == "application/pdf":
        source = {"type": "document", "source": {"type": "base64", "media_type": mime, "data": data}}
    else:
        source = {"type": "image", "source": {"type": "base64", "media_type": mime, "data": data}}
    response = client.beta.messages.create(
        model=model or os.environ.get("RECEIPT_MODEL", DEFAULT_CLAUDE_MODEL),
        max_tokens=8000,
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        output_config={"effort": "low", "format": {"type": "json_schema", "schema": RECEIPT_SCHEMA}},
        messages=[{"role": "user", "content": [source, {"type": "text", "text": PROMPT}]}],
    )
    if response.stop_reason in ("refusal", "max_tokens"):
        raise RuntimeError(f"Claude stopped early ({response.stop_reason}).")
    text = next(block.text for block in response.content if block.type == "text")
    return _clean(json.loads(text))


def test_claude(api_key=None, model=None):
    """Check the key works and the model exists. Returns a short description."""
    import anthropic

    try:
        info = _claude_client(api_key, timeout=15.0).models.retrieve(model or DEFAULT_CLAUDE_MODEL)
    except anthropic.AuthenticationError as exc:
        raise RuntimeError("The API key was rejected.") from exc
    except anthropic.NotFoundError as exc:
        raise RuntimeError(f"Model {model} was not found.") from exc
    except anthropic.APIConnectionError as exc:
        raise RuntimeError("Could not reach the Anthropic API. Check the server's internet access.") from exc
    except anthropic.APIStatusError as exc:
        raise RuntimeError(f"Anthropic API error {exc.status_code}.") from exc
    return f"Connected · {info.display_name}"


# --- Ollama (your own AI server) --------------------------------------------------
# Small local vision models do better with a flat schema: no nulls, empty values instead.
OLLAMA_SCHEMA = {
    "type": "object",
    "properties": {
        "is_receipt": {"type": "boolean"},
        "merchant": {"type": "string"},
        "purchased": {"type": "string", "description": "YYYY-MM-DD, or empty"},
        "total": {"type": "number", "description": "Final amount paid in USD, 0 if unreadable"},
        "tax": {"type": "number"},
        "category": {"type": "string", "enum": [c for c in CATEGORIES if c != "Transfer"]},
        "payment": {"type": "string"},
        "items": {"type": "array", "items": {"type": "object", "properties": {
            "description": {"type": "string"}, "amount": {"type": "number"}}, "required": ["description", "amount"]}},
        "text": {"type": "string"},
    },
    "required": ["is_receipt", "merchant", "purchased", "total", "tax", "category", "payment", "items", "text"],
}


def _ollama_request(url, path, body=None, token=None, timeout=150):
    import urllib.error
    import urllib.request

    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url.rstrip("/") + path, headers=headers,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     method="POST" if body is not None else "GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read(5_000_000))
    except urllib.error.HTTPError as exc:
        detail = exc.read(300).decode(errors="replace")
        raise RuntimeError(f"Ollama returned HTTP {exc.code}: {detail}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        if isinstance(reason, TimeoutError) or "timed out" in str(reason):
            raise RuntimeError("Ollama took too long to answer. It may still be loading the model; try again in a moment.") from exc
        raise RuntimeError(f"Could not reach {url}. Is Ollama running and listening on the network?") from exc


def ollama_chat(url, body, token=None, timeout=150):
    """POST /api/chat without the model's reasoning pass, which only slows down short structured
    answers. Older Ollama versions or models that reject the setting are retried without it."""
    try:
        return _ollama_request(url, "/api/chat", dict(body, think=False), token=token, timeout=timeout)
    except RuntimeError as exc:
        if "think" not in str(exc).lower():
            raise
        return _ollama_request(url, "/api/chat", body, token=token, timeout=timeout)


def ollama_options(context=None, **options):
    """Request options; ``context`` sets num_ctx so every request asks for the same window and the
    server keeps the model loaded instead of reloading it at a new size."""
    if context:
        options["num_ctx"] = int(context)
    return options


def env_context():
    raw = os.environ.get("OLLAMA_NUM_CTX", "").strip()
    return int(raw) if raw.isdigit() and int(raw) > 0 else None


def ocr_ollama(payload, mime, url, model=None, token=None, context=None):
    if mime == "application/pdf":
        raise RuntimeError("Ollama reads photos only.")
    result = ollama_chat(url, {
        "model": model or DEFAULT_OLLAMA_MODEL,
        "stream": False,
        "format": OLLAMA_SCHEMA,
        # Room for 40 line items and a transcription; stops a looping model within seconds.
        "options": ollama_options(context, temperature=0, num_predict=3000),
        "messages": [{"role": "user", "content": PROMPT + " Use an empty string or 0 for anything you can't read.",
                      "images": [base64.standard_b64encode(payload).decode()]}],
    }, token=token)
    content = (result.get("message") or {}).get("content", "")
    try:
        return _clean(json.loads(content))
    except json.JSONDecodeError as exc:
        raise RuntimeError("Ollama returned something other than receipt data.") from exc


def ollama_models(url, token=None):
    """The models installed on an Ollama server: [{name, size}] sorted by name (size like "35B")."""
    tags = _ollama_request(url, "/api/tags", token=token, timeout=10)
    found = []
    for m in tags.get("models", []):
        name = str(m.get("name") or "")
        if name and re.fullmatch(r"[A-Za-z0-9._:/@-]{1,100}", name):
            found.append(dict(name=name, size=str((m.get("details") or {}).get("parameter_size") or "")[:12]))
    return sorted(found, key=lambda m: m["name"])


def ollama_context_limit(url, model, token=None):
    """The largest context window a model supports, in tokens, or None if the server doesn't say."""
    info = _ollama_request(url, "/api/show", {"model": model}, token=token, timeout=10).get("model_info") or {}
    sizes = [v for k, v in info.items() if k.endswith(".context_length") and isinstance(v, int) and v > 0]
    return max(sizes) if sizes else None


def test_ollama(url, model=None, token=None):
    model = model or DEFAULT_OLLAMA_MODEL
    tags = _ollama_request(url, "/api/tags", token=token, timeout=10)
    names = {m.get("name", "") for m in tags.get("models", [])}
    if model not in names and f"{model}:latest" not in names:
        available = ", ".join(sorted(names)[:8]) or "none"
        raise RuntimeError(f"Ollama is reachable but doesn't have {model}. Run `ollama pull {model}` on that "
                           f"machine. Installed: {available}.")
    return f"Connected · {model} is installed"


def env_engines():
    """Engines configured through environment variables (used when none are set up in the admin area)."""
    engines = []
    if claude_enabled():
        engines.append(("Claude", lambda payload, mime: ocr_claude(payload, mime)))
    if os.environ.get("OLLAMA_URL"):
        engines.append(("Ollama", lambda payload, mime: ocr_ollama(
            payload, mime, os.environ["OLLAMA_URL"], os.environ.get("OLLAMA_MODEL"), context=env_context())))
    return engines


# --- Tesseract -------------------------------------------------------------------
def tesseract_enabled():
    try:
        import pytesseract
        pytesseract.get_tesseract_version()
        return True
    except Exception:
        return False


def ocr_tesseract(payload, mime):
    import pytesseract
    from PIL import Image, ImageOps

    if mime == "application/pdf":
        raise RuntimeError("Local OCR reads photos only. Enter PDF receipt details by hand.")
    image = ImageOps.grayscale(Image.open(io.BytesIO(payload)))
    image = ImageOps.autocontrast(image)
    text = pytesseract.image_to_string(image, config="--psm 4")
    fields = parse_receipt_text(text)
    fields.update(is_receipt=True, category=None, payment=None, items=[], text=text[:20000])
    return fields


def _valid_date(raw):
    try:
        parsed = date.fromisoformat(raw or "")
    except ValueError:
        return None
    return parsed.isoformat() if parsed <= date.today() else None


def read_receipt(payload, mime, rules=(), engines=None):
    """Try each engine in order, falling back to local Tesseract. Returns (fields, engine, error).

    ``engines`` is a list of (name, callable(payload, mime)); by default the ones set
    through environment variables."""
    engines = list(env_engines() if engines is None else engines)
    if tesseract_enabled():
        engines.append(("Tesseract", ocr_tesseract))
    error = None
    for name, engine in engines:
        try:
            fields = engine(payload, mime)
        except Exception as exc:  # fall back to the next engine
            log.warning("Receipt OCR with %s failed: %s", name, exc)
            error = f"{name} could not read this receipt."
            continue
        merchant = fields.get("merchant") or ""
        # The household's own rules beat the engine's guess; built-in keywords fill gaps.
        fields["category"] = (guess_category(merchant, rules, builtin=False) or fields.get("category")
                              or guess_category(merchant) or "Uncategorized")
        return fields, name, None
    blank = dict(is_receipt=True, merchant=None, purchased=None, total=None, tax=None,
                 category="Uncategorized", payment=None, items=[], text="")
    return blank, "Manual", error or ("No OCR engine is configured. Enter the details below."
                                      if not engines else None)
