"""Company logos for the emails and the Bills page.

Each logo comes from the company's own website (its app icon or site icon), fetched once by the
server, shrunk to a small PNG and stored. Emails attach the stored picture, so opening an email
never loads anything from the internet, and no logo service learns which companies the household pays.

Only HTTPS pages on public internet hosts are fetched (never the home network), with short timeouts
and size caps, like the asset-value lookups in ``websearch``.
"""
import io
import re
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser

from PIL import Image, UnidentifiedImageError

from .websearch import _NoRedirectToPrivate, _public_host

TIMEOUT = 6
MAX_PAGE = 1_500_000
MAX_IMAGE = 400_000
SIZE = 96  # pixels; shown at 36 in the email, so it stays sharp on high-resolution screens
USER_AGENT = "Mozilla/5.0 (compatible; HouseholdFinance/1.0; fetching this site's icon)"
DOMAIN = re.compile(r"^(?=.{4,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}$")

# Well-known national companies, so most bills get a logo without any setup. Each entry is
# (words that identify the company in a bank's description, its website). Anything else can be
# given a website on Settings → Company logos.
KNOWN = (
    # Store cards first, so "DISCOUNT TIRE / SYNCHRONY" shows the store rather than the bank behind the card.
    (("carecredit",), "carecredit.com"), (("discount tire",), "discounttire.com"), (("cabela", "cabelas"), "cabelas.com"),
    (("bass pro",), "basspro.com"), (("lowe", "lowes"), "lowes.com"), (("home depot",), "homedepot.com"),
    (("kohl", "kohls"), "kohls.com"), (("macy", "macys"), "macys.com"), (("best buy",), "bestbuy.com"),
    (("old navy",), "oldnavy.com"), (("gap",), "gap.com"), (("tjx", "tj maxx"), "tjmaxx.com"), (("ikea",), "ikea.com"),
    (("rei",), "rei.com"), (("wayfair",), "wayfair.com"), (("nordstrom",), "nordstrom.com"),
    (("sam s club", "sams club"), "samsclub.com"), (("belk",), "belk.com"), (("jcpenney", "jcp"), "jcpenney.com"),
    (("care credit",), "carecredit.com"),
    (("xfinity", "comcast"), "xfinity.com"), (("spectrum", "charter"), "spectrum.com"), (("cox",), "cox.com"),
    (("verizon",), "verizon.com"), (("at&t", "att"), "att.com"), (("t-mobile", "tmobile"), "t-mobile.com"),
    (("netflix",), "netflix.com"), (("hulu",), "hulu.com"), (("disney",), "disneyplus.com"), (("spotify",), "spotify.com"),
    (("youtube",), "youtube.com"), (("hbo",), "max.com"), (("paramount",), "paramountplus.com"),
    (("peacock",), "peacocktv.com"), (("plex", "plexinc"), "plex.tv"), (("apple",), "apple.com"),
    (("amazon", "amzn"), "amazon.com"), (("audible",), "audible.com"), (("microsoft", "xbox"), "microsoft.com"),
    (("google",), "google.com"), (("adobe",), "adobe.com"), (("dropbox",), "dropbox.com"), (("openai", "chatgpt"), "openai.com"),
    (("intuit", "quickbooks", "turbotax"), "intuit.com"), (("irs", "usataxpymt"), "irs.gov"),
    (("state farm",), "statefarm.com"), (("geico",), "geico.com"), (("progressive",), "progressive.com"),
    (("allstate",), "allstate.com"), (("usaa",), "usaa.com"), (("lemonade",), "lemonade.com"),
    (("delta dental",), "deltadental.com"), (("kaiser",), "kp.org"), (("aetna",), "aetna.com"), (("cigna",), "cigna.com"),
    (("chase",), "chase.com"), (("citi", "citibank"), "citi.com"), (("capital one",), "capitalone.com"),
    (("discover",), "discover.com"), (("american express", "amex"), "americanexpress.com"),
    (("wells fargo",), "wellsfargo.com"), (("bank of america",), "bankofamerica.com"), (("synchrony",), "synchrony.com"),
    (("paypal",), "paypal.com"), (("venmo",), "venmo.com"), (("acorns",), "acorns.com"), (("brigit",), "hellobrigit.com"),
    (("bridgecrest",), "bridgecrest.com"), (("prosper",), "prosper.com"), (("sofi",), "sofi.com"),
    (("planet fitness",), "planetfitness.com"), (("crunch",), "crunch.com"), (("costco",), "costco.com"),
    (("walmart",), "walmart.com"), (("target",), "target.com"), (("doordash",), "doordash.com"), (("uber",), "uber.com"),
    (("lyft",), "lyft.com"), (("instacart",), "instacart.com"), (("chewy",), "chewy.com"), (("spot pet",), "spotpet.com"),
    (("ring",), "ring.com"), (("adt",), "adt.com"), (("simplisafe",), "simplisafe.com"), (("nordvpn",), "nordvpn.com"),
)


def clean_domain(text):
    """A bare host name from what someone typed ("https://www.Example.com/pay" -> "example.com"), or None."""
    text = (text or "").strip().lower()
    if "://" not in text:
        text = "https://" + text
    host = (urllib.parse.urlparse(text).hostname or "").strip(".")
    host = host[4:] if host.startswith("www.") else host
    return host if DOMAIN.match(host) else None


def known_domains(name):
    """Websites of the well-known companies named in ``name`` (a bill or merchant name), best match first."""
    words = " " + re.sub(r"[^a-z0-9&]+", " ", (name or "").casefold()) + " "
    return [domain for keys, domain in KNOWN if any(f" {key} " in words for key in keys)]


def known_domain(name):
    """The website of the well-known company named in ``name``, or None."""
    found = known_domains(name)
    return found[0] if found else None


class _Icons(HTMLParser):
    """The icon links a page declares, best first: app icons, then sized icons, then any icon."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.found = []

    def handle_starttag(self, tag, attrs):
        if tag != "link":
            return
        attrs = dict(attrs)
        rel, href = (attrs.get("rel") or "").lower(), attrs.get("href")
        if not href or "icon" not in rel or "mask-icon" in rel:
            return
        sizes = [int(n) for n in re.findall(r"(\d+)x\d+", attrs.get("sizes") or "")]
        score = (2 if "apple-touch-icon" in rel else 1) * 1000 + (max(sizes) if sizes else 16)
        self.found.append((score, href))


def _get(opener, url, accept):
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname or not _public_host(parsed.hostname):
        return None, None
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": accept})
    try:
        with opener.open(request, timeout=TIMEOUT) as response:
            limit = MAX_PAGE if accept.startswith("text") else MAX_IMAGE
            body = response.read(limit + 1)
            if len(body) > limit:
                return None, None
            return body, response.geturl()
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return None, None


def to_png(raw):
    """A square SIZE×SIZE PNG of an icon, or None when it isn't a usable picture (SVG, tiny, blank)."""
    try:
        with Image.open(io.BytesIO(raw)) as picture:
            if getattr(picture, "format", "") == "ICO":
                picture.size = max(picture.info.get("sizes") or [picture.size])
            picture.load()
            image = picture.convert("RGBA")
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
        return None
    if min(image.size) < 32:
        return None
    extrema = image.convert("L").getextrema()
    if extrema[1] - extrema[0] < 12 and image.getextrema()[3][0] > 200:
        return None  # one flat color: not a logo
    side = max(image.size)
    square = Image.new("RGBA", (side, side), (255, 255, 255, 0))
    square.paste(image, ((side - image.width) // 2, (side - image.height) // 2))
    square = square.resize((SIZE, SIZE), Image.LANCZOS)
    background = Image.new("RGBA", (SIZE, SIZE), (255, 255, 255, 255))
    background.alpha_composite(square)  # mail apps in dark mode show transparent edges badly
    out = io.BytesIO()
    background.convert("RGB").save(out, "PNG", optimize=True)
    return out.getvalue()


def fetch(domain):
    """The logo of the company at ``domain`` as PNG bytes, or None when the site offers nothing usable."""
    domain = clean_domain(domain)
    if not domain:
        return None
    opener = urllib.request.build_opener(_NoRedirectToPrivate())
    candidates = []
    page, where = _get(opener, f"https://{domain}/", "text/html")
    if not page:  # some sites only answer on www
        page, where = _get(opener, f"https://www.{domain}/", "text/html")
    if page:
        parser = _Icons()
        try:
            parser.feed(page.decode("utf-8", "replace"))
        except Exception:  # malformed markup: use what was parsed
            pass
        candidates += [urllib.parse.urljoin(where, href) for _, href in sorted(parser.found, reverse=True)]
    candidates += [f"https://{host}/{path}" for host in (domain, "www." + domain)
                   for path in ("apple-touch-icon.png", "favicon.ico")]
    seen = set()
    for url in candidates:
        if url in seen or url.lower().split("?")[0].endswith(".svg"):
            continue
        seen.add(url)
        raw, _ = _get(opener, url, "image/*")
        png = to_png(raw) if raw else None
        if png:
            return png
        if len(seen) >= 7:
            break
    return None
