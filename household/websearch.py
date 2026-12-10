"""Public web lookups for asset values: search through the household's own SearXNG server,
then read the top result pages as plain text.

Pages are fetched only over HTTPS from public internet hosts (never the home network), with
short timeouts and size caps. The text is handed to the AI as data to quote from, and every
number the AI reports is checked against it (see ``ai.estimate_asset``).
"""
import base64
import html
import ipaddress
import json
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser

TIMEOUT = 12
MAX_PAGE = 2_000_000
PAGE_CHARS = 2500
TOTAL_CHARS = 9000  # about 2,500 tokens: fits a local model's default 4,096-token context with the prompt
USER_AGENT = "Mozilla/5.0 (compatible; HouseholdFinance/1.0; personal asset value lookup)"
_MONEY = re.compile(r"\$\s?((?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]{1,2})?)\s*([KkMm](?![a-z]))?")


class SearchError(Exception):
    pass


def _request(request, base_url):
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            return json.loads(response.read(MAX_PAGE))
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            raise SearchError("The search server asked for a login. Check the username and password.") from exc
        if exc.code == 403:
            raise SearchError("SearXNG refused the request. Enable the JSON format "
                              "(search: formats: [html, json]) in its settings.yml.") from exc
        if exc.code == 404:
            raise
        raise SearchError(f"The search server answered with an error ({exc.code}).") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise SearchError(f"Couldn't reach the search server at {base_url}.") from exc
    except json.JSONDecodeError as exc:
        raise SearchError("The search server didn't return JSON. For SearXNG, enable the JSON format in its settings.yml.") from exc


def search(base_url, query, limit=8, auth=None):
    """Return [{title, url, snippet}]. Works with SearXNG's JSON API, and with a "Private Search"
    front end that offers POST /api/search (web mode: search only, no AI). ``auth`` is an optional
    (username, password) for a server behind a login (HTTP Basic)."""
    base = base_url.rstrip("/")
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if auth:
        headers["Authorization"] = "Basic " + base64.b64encode(f"{auth[0]}:{auth[1]}".encode()).decode()
    try:
        payload = _request(urllib.request.Request(
            base + "/search?" + urllib.parse.urlencode({"q": query, "format": "json"}), headers=headers), base_url)
    except urllib.error.HTTPError:  # 404: not plain SearXNG, try the front end's API
        body = json.dumps({"query": query, "mode": "web", "messages": []}).encode()
        try:
            payload = _request(urllib.request.Request(base + "/api/search", data=body, method="POST",
                                                      headers=dict(headers, **{"Content-Type": "application/json"})), base_url)
        except urllib.error.HTTPError as exc:
            raise SearchError("The search server has no search address the app knows (tried SearXNG's /search "
                              "and /api/search).") from exc
    results = []
    for item in payload.get("results", []):
        link = str(item.get("url") or "")
        if link.startswith("https://") and link not in {r["url"] for r in results}:
            results.append(dict(title=str(item.get("title") or "")[:200], url=link[:500],
                                snippet=_squash(str(item.get("content") or ""))[:600]))
        if len(results) >= limit:
            break
    return results


def _public_host(hostname):
    """True only when every address the name resolves to is on the public internet."""
    try:
        infos = socket.getaddrinfo(hostname, 443, proto=socket.IPPROTO_TCP)
    except OSError:
        return False
    for info in infos:
        address = ipaddress.ip_address(info[4][0])
        if not address.is_global:
            return False
    return bool(infos)


class _NoRedirectToPrivate(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urllib.parse.urlparse(newurl)
        if parsed.scheme != "https" or not parsed.hostname or not _public_host(parsed.hostname):
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _Text(HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "head", "template"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self.skipping = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skipping += 1

    def handle_endtag(self, tag):
        if tag in self.SKIP and self.skipping:
            self.skipping -= 1

    def handle_data(self, data):
        if not self.skipping and data.strip():
            self.parts.append(data.strip())


def _squash(text):
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def fetch_text(url):
    """Visible text of a public HTTPS page, or '' when it can't be read (blocked, not HTML, too big)."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname or not _public_host(parsed.hostname):
        return ""
    opener = urllib.request.build_opener(_NoRedirectToPrivate())
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "text/html"})
    try:
        with opener.open(request, timeout=TIMEOUT) as response:
            if "html" not in response.headers.get("Content-Type", ""):
                return ""
            raw = response.read(MAX_PAGE)
            charset = response.headers.get_content_charset() or "utf-8"
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return ""
    parser = _Text()
    try:
        parser.feed(raw.decode(charset, "replace"))
    except Exception:  # malformed markup: use what was parsed
        pass
    return _squash(" ".join(parser.parts))


def money_mentions(text):
    """Every dollar amount written in ``text``, in cents ("$412,300", "$412K", "$1.2M")."""
    found = []
    for number, suffix in _MONEY.findall(text):
        value = float(number.replace(",", ""))
        value *= {"k": 1_000, "m": 1_000_000}.get(suffix.lower(), 1) if suffix else 1
        found.append(int(round(value * 100)))
    return found


_PERCENT = re.compile(r"([0-9]{1,3}(?:\.[0-9])?)\s?(?:%|percent)", re.I)


def percent_mentions(text):
    """Every percentage written in ``text``, as numbers ("71.5%", "60 percent")."""
    return [float(n) for n in _PERCENT.findall(text)]


def _excerpt(text, limit=PAGE_CHARS):
    """Keep the parts of a long page around dollar amounts, where values are stated."""
    if len(text) <= limit:
        return text
    pieces, used = [], 0
    for match in sorted([*_MONEY.finditer(text), *_PERCENT.finditer(text)], key=lambda m: m.start()):
        start, end = max(0, match.start() - 250), min(len(text), match.end() + 150)
        piece = text[start:end]
        if used + len(piece) > limit:
            break
        pieces.append(piece)
        used += len(piece)
    return " … ".join(pieces) if pieces else text[:limit]


def address_words(address):
    """The house number and street name that a page about this address must mention ("12 N Oak St" -> 12, oak)."""
    words = re.findall(r"[a-z0-9]+", address.lower())
    if not words or not words[0][0].isdigit():
        return ()
    skip = {"n", "s", "e", "w", "ne", "nw", "se", "sw", "north", "south", "east", "west"}
    street = next((w for w in words[1:] if w not in skip), None)
    return (words[0], street) if street else ()


def zillow_link(address):
    """Zillow's search page for an address, for a person to open. The app never reads Zillow itself."""
    if not address_words(address):
        return None
    slug = "-".join(re.sub(r"[^\w\s,-]", " ", address).split())
    return f"https://www.zillow.com/homes/{urllib.parse.quote(slug, safe=',')}_rb/"


def _mentions(item, words):
    found = set(re.findall(r"[a-z0-9]+", urllib.parse.unquote(f"{item['title']} {item['url']} {item['snippet']}").lower()))
    return all(word in found for word in words)


def gather(base_url, queries, pages=3, auth=None, must_mention=()):
    """Search, then read the top pages. Returns numbered sources [{n, title, url, text}]; a page
    that can't be fetched still contributes its search snippet. The total is capped at TOTAL_CHARS
    so nothing gets silently cut off by the AI's context limit. Results that don't mention every word
    in ``must_mention`` are ignored: a limited engine may answer with pages about something else."""
    results, unrelated = [], 0
    for query in queries:
        if len(results) >= pages * 2:  # enough already: extra searches get the server limited by its engines
            break
        for item in search(base_url, query, auth=auth):
            if not _mentions(item, must_mention):
                unrelated += 1
            elif item["url"] not in {r["url"] for r in results}:
                results.append(item)
    if not results and unrelated:
        raise SearchError("Your search server only found pages about other things, none about this address. "
                          "Check the address, try again later, or enter the value by hand.")
    if not results:
        raise SearchError("Your search server answered, but with no results. The search engines it uses may be "
                          "limiting it for now. Try again later, or enter the figure by hand.")
    sources = []
    for index, item in enumerate(results[:pages * 2]):
        text = fetch_text(item["url"]) if index < pages else ""
        # Many value sites block automated reading; their search result title and summary often state the figure.
        body = _excerpt(text) if text else f"{item['title']}. {item['snippet']}".strip(". ")
        used = sum(len(src["text"]) for src in sources)
        if body and used + len(body) <= TOTAL_CHARS:
            sources.append(dict(n=len(sources) + 1, title=item["title"], url=item["url"], text=body))
    return sources
