"""Page fetching + local text extraction.

Chain: curl_cffi (Chrome TLS fingerprint) -> Camoufox headless (stealth Firefox, solves
JS/Cloudflare challenges) -> your own Chrome over the DevTools protocol (only if CHROME_CDP_URL
is set; logged-in sites) -> Camoufox in a visible window (passes DataDome) -> Jina reader
(only if JINA_API_KEY is set). A site your ISP blocks (the connection itself fails) is retried
through Tor with the same chain, and remembered as Tor-only. HTML -> markdown via trafilatura,
PDF -> text via pymupdf (scanned pages, and PNG/JPEG images, -> text via OCR; see ocr.py). Extracted
text is cached on disk for an hour.
"""
import asyncio
import hashlib
import html as htmllib
import ipaddress
import os
import re
import shutil
import socket
import sys
import time
from pathlib import Path
from typing import NamedTuple
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

import httpx
from curl_cffi import AsyncSession

import index
import ocr
import product_facts
import solver
import egress
import store
from store import STATE

CACHE = STATE / "cache"
# Cookies earned in the visible window (a check you clicked through, a login) are reused by
# every later browser fetch, so you only solve a site's check once.
COOKIES = STATE / "browser-cookies.json"
HUMAN_WAIT = 120  # seconds the visible window waits for you to finish a manual check
CACHE_TTL = 3600
CACHE_MAX_BYTES = int(os.environ.get("CACHE_MAX_MB", "500")) * 1_000_000  # oldest entries go first beyond this
NEGATIVE_TTL = 600  # a 404 or block page is not retried for this long (max_age=0 still tries)
_TRACKING = re.compile(r"^(utm_\w+|fbclid|gclid|dclid|msclkid|mc_[ce]id|igshid|spm)$")

# Markers that only appear on bot-challenge interstitials, never on real content pages.
CHALLENGE_MARKERS = (
    "<title>just a moment",                     # Cloudflare JS challenge
    "<title>attention required! | cloudflare",  # Cloudflare block page
    "_cf_chl_opt",                               # Cloudflare challenge script
    "captcha-delivery.com",                      # DataDome
    "px-captcha",                                # PerimeterX
    "please enable js and disable any ad blocker",
    "<title>prove your humanity",                # Reddit bot wall
    "<title>ddos-guard",                         # DDoS-Guard JS check + manual captcha (Anna's Archive)
    "<title>error 1015",                          # Cloudflare rate limit
    "<title>sci-hub: are you are robot",         # Sci-Hub captcha
    "<title>making sure you",                    # Anubis proof-of-work (HAL, many open-source sites)
    "<title>verifying your browser",             # Turnstile gate served with HTTP 200 (OpenReview)
    "<title>verifying you are human",            # Cloudflare Turnstile interstitial
)
RETRYABLE = (401, 403, 429, 503)  # statuses a stealthier fetcher may get past
BROWSER_SLOTS = asyncio.Semaphore(2)  # each Camoufox instance is a full browser
TOR = egress.TOR
ROUTES = STATE / "fetch-routes.json"  # host -> the stage that last got its pages, so a known-hard host skips the slow stages
ROUTE_TTL = 7 * 86400
_routes_memo: dict = {}


def _routes() -> dict:
    global _routes_memo
    if not _routes_memo:
        _routes_memo = store.load_json(ROUTES) or {"_": 0}
    return _routes_memo


def route_for(host: str) -> str:
    """The stage learned for this host ("camoufox", "chrome_cdp"...), or "" (curl_cffi is never remembered: it is the start)."""
    hit = _routes().get(host.removeprefix("www."))
    return hit["stage"] if isinstance(hit, dict) and time.time() - hit["at"] < ROUTE_TTL else ""


def remember_route(host: str, stage: str) -> None:
    """Record which stage worked for host, after earlier stages failed. A host whose first stage works again is forgotten."""
    host, routes = host.removeprefix("www."), _routes()
    if stage == "curl_cffi":
        if routes.pop(host, None) is not None:
            store.save_json(ROUTES, routes)
        return
    if not isinstance(routes.get(host), dict) or routes[host]["stage"] != stage:
        routes[host] = {"stage": stage, "at": time.time()}
        store.trim(routes, 500)
        store.save_json(ROUTES, routes)


# curl errors that mean the connection was cut before any HTTP happened: an ISP block, not the site.
# 6 DNS, 7 refused, 35 TLS handshake cut, 56 reset. 28 counts only while connecting: an ISP block
# drops the connection attempt, while a slow site times out mid-response ("Operation timed out").
UNREACHABLE_CODES = (6, 7, 35, 56, 60)  # 60: a certificate this network substitutes (a filtering proxy): an exit sees the real one
FETCH_DEADLINE = 45  # seconds for one page in a batch (depth=advanced, fetch_pages)
FETCH_TOTAL_DEADLINE = 90  # overall wall-clock budget for one fetch() call: every stage, direct + Tor retry
MAX_REDIRECTS = 5  # hops followed by hand so each one can be SSRF-checked
REDIRECT_STATUSES = (301, 302, 303, 307, 308)
BROWSER_SLOT_WAIT = 30  # seconds to wait for a free browser slot when no overall deadline applies


def is_unreachable(e: Exception) -> bool:
    code = getattr(e, "code", None)
    # 28 with nothing received at all is a blackholed connection (an ISP drops the packets), the same as a refusal
    return code in UNREACHABLE_CODES or (code == 28 and ("Connection timed out" in str(e) or "with 0 bytes received" in str(e)))


class FetchError(Exception):
    pass


class LoginWall(FetchError):
    """The site needs a login; a tab is open at its login page in the agent Chrome. Ends the stage
    chain at once so no later stage's error buries the instruction for the user."""


class Page(NamedTuple):
    via: str
    content_type: str
    body: bytes
    text: str


# Phrases of a bot-check or holding page that came back with HTTP 200 (eBay, Newegg, Akamai, PerimeterX, DataDome).
_WALL_TEXT = re.compile(r"checking your browser|verify(?:ing)? (?:that )?you are (?:a )?human|are you a (?:robot|human)|"
                        r"\bhuman\?|robot or human|unusual traffic|access denied|pardon our interruption|"
                        r"enable javascript and cookies|please enable (?:javascript|js)|press (?:&|and) hold|"
                        r"request unsuccessful|^\W*loading\W*$|"
                        r"powered and protected by|click the button below to continue shopping|you'?re not a robot|javascript is disabled|"
                        r"لمتابعة التسوق", re.IGNORECASE | re.MULTILINE)  # Noon's gate; Amazon's "Continue shopping" screen (EN/AR)
_RETAIL_PATH = re.compile(r"/(?:dp|gp/product|product|products|p|item|itm|seller|sp|ip)/|[?&](?:sku|asin|pid)=", re.IGNORECASE)
_THIN_CHARS = 350  # of body text, after the page's own header lines
_PRICE = re.compile(r"(?:₹|rs\.?|inr|\$|usd|€|£)\s?\d", re.IGNORECASE)
_SHOP_SEARCH = re.compile(r"[?&](?:q|k|text|keyword|searchterm|search|query|st)=|/search\b|/s\?", re.IGNORECASE)


def is_wall_text(text: str) -> bool:
    """A short page whose text is a bot check or a holding screen, not content."""
    return len(text) < 1200 and bool(_WALL_TEXT.search(text))


def body_chars(text: str) -> int:
    """Characters of a page's text after the front-matter block (title/url/hostname lines) to_text puts first."""
    return len(re.sub(r"\A---\n.*?\n---\n", "", text, count=1, flags=re.DOTALL).strip())


_CONSENT = re.compile(r"cookies?|consent|we and our (?:vendors|partners)|your privacy choices|accept all", re.IGNORECASE)


def is_thin_render(text: str, body: bytes) -> bool:
    """A rendered page that is still empty of content: a script-heavy app whose text is a title (TikTok), or a cookie-consent
    banner and nothing else (Medium). A browser signed in to the site, or one that scrolls, often gets further."""
    chars = body_chars(text)
    if chars < 60 and len(body) > 15_000:
        return True
    head = re.sub(r"\A---\n.*?\n---\n", "", text, count=1, flags=re.DOTALL).strip()[:350]
    return chars < 1200 and len(body) > 30_000 and bool(_CONSENT.search(head))


def is_thin_retail(url: str, text: str) -> bool:
    """A product or seller page with almost no text: a store's gate or a page its scripts fill in, not the listing."""
    return bool(_RETAIL_PATH.search(urlparse(url).path + "?" + urlparse(url).query)) and body_chars(text) < _THIN_CHARS


def is_shell(url: str, text: str, body: bytes) -> bool:
    """HTML that only becomes content after JavaScript runs: a script-heavy page with little text, or a
    store search page whose scripts carry ten times the prices its visible text shows (rendered client-side)."""
    scripts = body.count(b"<script")
    if scripts >= 5 and ((len(text) < 1500 and len(body) > 10_000) or (len(text) < 2000 and len(body) > 300_000)):
        return True
    if not _SHOP_SEARCH.search(url):
        return False
    in_html = len(_PRICE.findall(body[:2_000_000].decode("utf-8", "ignore")))
    return in_html >= 50 and in_html >= 10 * len(_PRICE.findall(text))


def is_challenge(body: bytes) -> bool:
    head = body[:60000].decode("utf-8", errors="ignore").lower()
    return any(m in head for m in CHALLENGE_MARKERS)


def is_pdf(content_type: str, body: bytes) -> bool:
    return "pdf" in content_type or body[:5] == b"%PDF-"


def is_binary(content_type: str, body: bytes) -> bool:
    """Video, audio, archives: nothing an agent can read as text. PDFs are binary too, but readable
    (pymupdf), and so are PNG/JPEG images (OCR)."""
    if is_pdf(content_type, body) or ocr.is_image(content_type, body):
        return False
    return content_type.startswith(("image/", "audio/", "video/")) or b"\0" in body[:2000]


def _is_unsafe_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Anything that isn't a globally-routable address: RFC1918, loopback, link-local,
    reserved, and CGNAT (100.64.0.0/10, e.g. Tailscale) all have is_global=False."""
    return not ip.is_global


def _check_ip(ip_str: str, hostname: str) -> None:
    """Checks the address a request actually connected to (curl_cffi's Response.primary_ip),
    not just the one check_url resolved beforehand. Catches DNS rebinding: a hostname that
    resolves to a public IP when checked and a private one moments later when connected to."""
    if not ip_str or os.environ.get("FETCH_ALLOW_PRIVATE") == "1":
        return
    if _is_unsafe_ip(ipaddress.ip_address(ip_str)):
        raise FetchError(f"{hostname} resolved to a local/private address ({ip_str})")


async def check_url(url: str) -> None:
    """Only public http(s) pages. Stops a prompt-injected page from steering the agent to local
    files (file://) or to services on this machine or network (SearXNG, the Chrome debug port)."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise FetchError(f"only http(s) URLs can be fetched, not {url[:80]!r}")
    if os.environ.get("FETCH_ALLOW_PRIVATE") == "1":
        return
    try:
        infos = await asyncio.to_thread(socket.getaddrinfo, parsed.hostname, None)
    except OSError:
        return  # not resolvable here (an ISP DNS block); Tor resolves it remotely
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if _is_unsafe_ip(ip):
            raise FetchError(f"{parsed.hostname} is a local/private address; set FETCH_ALLOW_PRIVATE=1 to allow")


def strip_html(html: str) -> str:
    """Last-resort extraction when trafilatura finds no main content (index pages, apps)."""
    html = re.sub(r"(?s)<(script|style|noscript|svg)\b.*?</\1>", " ", html)
    html = re.sub(r"<[^>]+>", " ", html)
    return re.sub(r"\s+", " ", htmllib.unescape(html)).strip()


_BLOCK = re.compile(r"(?i)<(?:/?(?:div|li|p|tr|h[1-6]|section|article|ul|ol|table|header|footer|nav)\b[^>]*|br\s*/?)>")


def _listing_text(html: str) -> str:
    """A listing page's visible text, one block per line, repeated lines (menus, badges) kept once."""
    html = re.sub(r"(?s)<(script|style|noscript|svg|template)\b.*?</\1>", " ", html)
    lines, seen = [], set()
    for line in _BLOCK.sub("\n", html).split("\n"):
        line = re.sub(r"\s+", " ", htmllib.unescape(re.sub(r"<[^>]+>", " ", line))).strip()
        if line and (len(line) > 40 or line not in seen):
            seen.add(line)
            lines.append(line)
    return "\n".join(lines)


def _key(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", text.lower())[:40]


def _drops_cards(html: str, markdown: str) -> bool:
    """True when the page is a run of repeated cards (5+ elements with the same tag and class, each with real text:
    quotes, search results, job or product rows) and the article view left out 30% or more of them. trafilatura keeps
    the 'main content' and drops repeated blocks as boilerplate: quotes.toscrape.com/tag/love/ came back with 5 of 10."""
    from collections import defaultdict

    from lxml import etree, html as lhtml
    try:
        doc = lhtml.fromstring(html)
    except (etree.ParserError, ValueError):
        return False
    groups: dict = defaultdict(list)
    for el in doc.iter():
        cls = el.get("class") if isinstance(el.tag, str) else None
        if cls and el.tag not in ("script", "style", "a", "span") and "comment" not in cls.lower():
            text = re.sub(r"\s+", " ", el.text_content()).strip()
            if len(text) >= 30:
                groups[(el.tag, cls.strip())].append(_key(text))
    cards = max((g for g in groups.values() if len(g) >= 5), key=lambda g: sum(map(len, g)), default=[])
    if not cards:
        return False
    shown = re.sub(r"[^a-z0-9]+", "", markdown.lower())
    missing = sum(k not in shown for k in cards)
    return missing >= 0.3 * len(cards)


def to_text(url: str, content_type: str, body: bytes) -> str:
    if is_pdf(content_type, body):
        return ocr.pdf_text(body)  # text layer per page; scanned pages OCRed, labelled
    if ocr.is_image(content_type, body):
        return ocr.image_text(body)
    if "html" in content_type or body.lstrip()[:1] == b"<":
        import trafilatura  # imported on first use: it costs 18 MB of memory the idle server doesn't need

        with product_facts.LXML:
            markdown = trafilatura.extract(body, url=url, output_format="markdown",
                                           with_metadata=True, include_comments=False)
        html = body.decode("utf-8", errors="replace")
        listing = _listing_text(html)
        shown = len(_PRICE.findall(listing))
        with product_facts.LXML:
            cards_missing = _drops_cards(html, markdown or "")
        if (shown >= 10 and shown >= 10 * len(_PRICE.findall(markdown or ""))) or cards_missing:
            # a listing (shop, quotes, results): the article extractor drops repeated cards as boilerplate
            front = (markdown or "").split("\n---", 1)[0] + "\n---\n" if (markdown or "").startswith("---") else ""
            return front + listing
        return markdown or strip_html(html)
    return body.decode("utf-8", errors="replace")


def _cap(timeout: int, deadline: float | None) -> int:
    """A stage's own per-request timeout should never outlast what's left of the overall
    fetch() budget."""
    if deadline is None:
        return timeout
    return max(1, min(timeout, int(deadline - time.monotonic())))


# without a browser fingerprint curl_cffi sends no User-Agent at all, which archive.org answers with 400
PLAIN_UA = "web-search-mcp/1.0 (+https://github.com/govinda610/web-search-mcp)"
# Wikimedia's User-Agent policy: scripts say who they are. From cloud addresses it answers a browser
# impersonation with 429, and an honest client name with the page.
_POLITE_HOSTS = re.compile(r"(^|\.)(wikipedia|wikimedia|wiktionary|wikidata|wikivoyage|wikiquote|wikisource|"
                           r"wikibooks|wikinews|wikiversity|mediawiki)\.org$")


def wants_plain_ua(url: str) -> bool:
    return bool(_POLITE_HOSTS.search(urlparse(url).hostname or ""))
MAX_BODY_BYTES = 8_000_000  # same cap as get_checked


async def _curl_cffi(url: str, timeout: int, proxy: str | None = None, deadline: float | None = None,
                     impersonate: str | None = "chrome", solved: bool = False):
    """Follows redirects by hand (allow_redirects=False) so every hop is SSRF-checked before
    it's requested, not just the URL the caller passed in. solved: the Chrome challenge solver already ran for this
    request, so a second 403 is the answer, not a reason to run it again (a site that rejects the replayed cookie
    otherwise loops solve -> 403 -> solve for minutes)."""
    for _ in range(MAX_REDIRECTS + 1):
        await check_url(url)
        kwargs = ({"impersonate": impersonate} if impersonate and not wants_plain_ua(url)
                  else {"headers": {"User-Agent": PLAIN_UA}})
        jar = solver.entry(url) if not proxy else None  # a replayed challenge cookie must match the browser's UA
        if jar:
            cookies, ua = jar
            kwargs["cookies"] = cookies
            if ua:
                kwargs["headers"] = {**(kwargs.get("headers") or {}), "User-Agent": ua}
        async with AsyncSession() as s, s.stream("GET", url, timeout=_cap(timeout, deadline),
                                                 allow_redirects=False, proxy=proxy, **kwargs) as r:
            if not proxy:  # via a proxy primary_ip is the proxy itself (Tor: 127.0.0.1); the exit resolves the host
                _check_ip(r.primary_ip, urlparse(url).hostname or "")
            location = r.headers.get("location")
            if r.status_code in REDIRECT_STATUSES and location:
                url = urljoin(url, location)
                continue
            body = bytearray()
            async for chunk in r.aiter_content():
                body += chunk
                if len(body) > MAX_BODY_BYTES:  # a video or ISO must not be read into memory
                    if r.quit_now:
                        r.quit_now.set()
                    break
            status, ctype, out = r.status_code, r.headers.get("content-type", ""), bytes(body[:MAX_BODY_BYTES])
            if not solved and not proxy and impersonate and solver.enabled() and (
                    status in RETRYABLE or is_challenge(out)):
                # blocked like a bot: pass the challenge once in the agent Chrome, then replay plain
                solved = True
                if await solver.solve(url, timeout=min(45, _cap(timeout, deadline) + 10)):
                    return await _curl_cffi(url, timeout, proxy, deadline, impersonate, solved=True)
            return status, ctype, out
    raise FetchError(f"too many redirects (>{MAX_REDIRECTS})")


async def get_checked(url: str, timeout: int = 15, max_bytes: int = 8_000_000,
                      impersonate: str | None = "chrome") -> tuple[str, str, bytes]:
    """Plain GET with the same SSRF protections as fetch() -- redirects followed by hand, every
    hop and the actually-connected IP checked -- plus a body-size cap. For callers (crawl.py)
    that fetch arbitrary URLs directly without running the full stage chain.
    impersonate=None sends a plain curl request with no browser fingerprint; some hosts (e.g.
    archive.org) hang for the length of the timeout under curl_cffi's chrome/firefox/safari
    TLS fingerprints, so wayback.py passes None.
    Returns (final_url, content_type, body)."""
    for _ in range(MAX_REDIRECTS + 1):
        await check_url(url)
        kwargs = ({"impersonate": impersonate} if impersonate and not wants_plain_ua(url)
                  else {"headers": {"User-Agent": PLAIN_UA}})
        async with AsyncSession() as s, s.stream("GET", url, timeout=timeout,
                                                 allow_redirects=False, **kwargs) as r:
            _check_ip(r.primary_ip, urlparse(url).hostname or "")
            location = r.headers.get("location")
            if r.status_code in REDIRECT_STATUSES and location:
                url = urljoin(url, location)
                continue
            content_type = r.headers.get("content-type", "")
            body = bytearray()
            async for chunk in r.aiter_content():
                body += chunk
                if len(body) > max_bytes:
                    if r.quit_now:  # tells curl to abort the transfer instead of finishing
                        r.quit_now.set()  # the download into memory before we discard it
                    break
            return url, content_type, bytes(body)
    raise FetchError(f"too many redirects (>{MAX_REDIRECTS})")


def camoufox_problem() -> str:
    """Why the stealth browser can't be opened, or "". Importing camoufox costs ~100 MB of RSS even when the browser
    is missing, so look at its files without importing it. Builds from 159.0-beta.45 on carry a new name (Camoucat),
    which this camoufox package can't open."""
    from platformdirs import user_cache_dir

    root = Path(user_cache_dir("camoufox"))
    active = store.load_json(root / "config.json").get("active_version")
    builds = [root / active] if active and (root / active / "version.json").exists() else [v.parent for v in root.rglob("version.json")]
    fix = "run `uv run setup_cli.py stealth-browser` in the server's folder"
    if not builds:
        return f"the stealth browser (Camoufox) is not installed: {fix}"
    program = {"darwin": "Camoufox.app/Contents/MacOS/camoufox", "win32": "camoufox.exe"}.get(sys.platform, "camoufox-bin")
    for build in builds:
        if not (build / program).exists():
            return f"the installed stealth browser ({build.name}) is one this server can't open: {fix}"
    return ""


async def _camoufox(url: str, timeout: int, proxy: str | None = None, headless: bool | str = True,
                    deadline: float | None = None):
    if problem := camoufox_problem():
        raise FetchError(problem)
    from camoufox.async_api import AsyncCamoufox

    # The visible window uses the settings verified against DataDome (G2): real-location
    # fingerprint + human-like cursor movement. os is pinned so saved cookies match the fingerprint.
    options = {"os": "macos"} if headless is True else {"os": "macos", "humanize": True, "geoip": True}
    if proxy:  # Firefox takes socks5:// and resolves hostnames through the proxy itself
        options["proxy"] = {"server": proxy.replace("socks5h://", "socks5://")}
    slot_wait = max(1.0, deadline - time.monotonic()) if deadline is not None else BROWSER_SLOT_WAIT
    try:
        await asyncio.wait_for(BROWSER_SLOTS.acquire(), slot_wait)
    except TimeoutError as e:
        raise FetchError("no free browser slot (2 already busy)") from e
    try:
        async with AsyncCamoufox(headless=headless, **options) as browser:
            page = await browser.new_page(storage_state=COOKIES if COOKIES.exists() else None)
            response = await page.goto(url, wait_until="domcontentloaded", timeout=_cap(timeout, deadline) * 2000)
            await check_url(page.url)  # a redirect the browser followed could land on a private address
            # Automatic challenges clear within ~5s. A visible window also waits for you to click
            # through a manual check (DDoS-Guard captcha, "I'm not a robot" box), bounded by
            # whatever's left of the overall fetch budget so it can't hold the browser slot forever.
            loops = 15
            if headless is not True:
                loops = HUMAN_WAIT if deadline is None else max(1, min(HUMAN_WAIT, int(deadline - time.monotonic())))
            for _ in range(loops):
                if not is_challenge((await page.content()).encode()):
                    break
                await page.wait_for_timeout(1000)
            try:
                await page.wait_for_load_state("networkidle", timeout=5000)
            except Exception:  # noqa: BLE001 - pages with long-polling never go idle; content is fine
                pass
            if _SHOP_SEARCH.search(url):  # store listings arrive after load and as you scroll
                for _ in range(6):
                    if len(_PRICE.findall(await page.evaluate("document.body ? document.body.innerText : ''"))) >= 3:
                        break
                    await page.mouse.wheel(0, 1500)
                    await page.wait_for_timeout(1000)
            body = (await page.content()).encode()
            if headless is not True and not is_challenge(body):
                store.save_json(COOKIES, await page.context.storage_state(), private=True)  # atomic, 0600 from the start
    finally:
        BROWSER_SLOTS.release()
    # A solved challenge still reports its 403/503, so only a hard status (404, 410, ...) is kept;
    # otherwise report success and let fetch() judge the final content with is_challenge().
    status = response.status if response else 200
    return (status if status >= 400 and status not in RETRYABLE else 200), "text/html", body


async def camoufox_download(page_url: str, file_url: str, save_to: Path, timeout: int = 300) -> str:
    """Save a file a site only hands to a real browser: open `page_url` in the stealth browser (so its cookies and checks
    apply), start the download from there, and write what the browser receives to `save_to`. Returns the file's own name."""
    if problem := camoufox_problem():
        raise FetchError(problem)
    from camoufox.async_api import AsyncCamoufox

    await check_url(page_url)
    await check_url(file_url)
    await asyncio.wait_for(BROWSER_SLOTS.acquire(), BROWSER_SLOT_WAIT)
    try:
        async with AsyncCamoufox(headless=True, os="macos") as browser:
            page = await browser.new_page(storage_state=COOKIES if COOKIES.exists() else None)
            await page.goto(page_url, wait_until="domcontentloaded", timeout=45_000)
            async with page.expect_download(timeout=timeout * 1000) as info:
                await page.evaluate("u => { location.href = u; }", file_url)
            dl = await info.value
            save_to.unlink(missing_ok=True)
            await dl.save_as(str(save_to))
            return dl.suggested_filename
    finally:
        BROWSER_SLOTS.release()


_JINA_FAILURE = re.compile(
    r"Warning: Target URL returned error [45]\d\d|^Title: Just a moment\.\.\.", re.MULTILINE)


async def _jina(url: str, timeout: int, proxy: str | None = None,
                deadline: float | None = None):  # Jina fetches from its own servers
    key = os.environ.get("JINA_API_KEY")
    if not key:
        raise FetchError("JINA_API_KEY not set")
    t = max(timeout, 30) if deadline is None else _cap(timeout, deadline)
    async with httpx.AsyncClient(timeout=t) as c:
        r = await c.get(f"https://r.jina.ai/{url}", headers={"Authorization": f"Bearer {key}"})
    text = r.content.decode("utf-8", errors="replace")
    match = _JINA_FAILURE.search(text)
    if match:
        raise FetchError(f"jina: {match.group(0)}")
    return r.status_code, "text/markdown", r.content


async def _firecrawl(url: str, timeout: int, proxy: str | None = None, deadline: float | None = None):
    """Firecrawl scrape (paid, 1 credit per page): last resort before Jina, only reached when every
    free stage failed. Opt-in: FIRECRAWL_API_KEY."""
    key = os.environ.get("FIRECRAWL_API_KEY")
    if not key:
        raise FetchError("FIRECRAWL_API_KEY not set")
    if proxy:
        raise FetchError("skipped: Firecrawl can't be routed through Tor")
    await check_url(url)
    async with httpx.AsyncClient(timeout=max(_cap(timeout, deadline), 30)) as c:
        r = await c.post("https://api.firecrawl.dev/v2/scrape", headers={"Authorization": f"Bearer {key}"},
                         json={"url": url, "formats": ["html"]})
    r.raise_for_status()
    data = r.json()["data"]
    if not data.get("html"):
        raise FetchError("firecrawl: empty page")
    return data.get("metadata", {}).get("statusCode") or 200, "text/html", data["html"].encode()


async def _camoufox_visible(url: str, timeout: int, proxy: str | None = None, deadline: float | None = None):
    """DataDome catches headless browsers but not a real window, so a Firefox window opens
    briefly. Only reached when the headless browser was blocked. FETCH_VISIBLE_BROWSER=0 disables."""
    if os.environ.get("FETCH_VISIBLE_BROWSER", "1") == "0":
        raise FetchError("disabled (FETCH_VISIBLE_BROWSER=0)")
    if sys.platform.startswith("linux") and not os.environ.get("DISPLAY"):
        if not shutil.which("Xvfb"):  # a server with no screen: a window needs a virtual one
            raise FetchError("skipped: no display (install xvfb for this stage on a server)")
        return await _camoufox(url, timeout, proxy, headless="virtual", deadline=deadline)  # Camoufox runs Xvfb
    return await _camoufox(url, timeout, proxy, headless=False, deadline=deadline)


async def _chrome_cdp(url: str, timeout: int, proxy: str | None = None, deadline: float | None = None):
    """Open the page in a background tab of the logged-in agent Chrome (started if it is down and
    CHROME_PROFILE_DIR is set), with its logins and cookies, over the DevTools protocol. For sites
    that need an account (Instagram, LinkedIn, GitHub) or reject Firefox. Opt-in: CHROME_CDP_URL.
    A login wall raises LoginWall and leaves the tab open for the user to log in."""
    if not os.environ.get("CHROME_CDP_URL"):
        raise FetchError("CHROME_CDP_URL not set")
    if proxy:
        raise FetchError("skipped: your Chrome can't be routed through Tor per tab")
    import chrome

    try:
        final_url, html, _ = await chrome.render(url, _cap(timeout, deadline) * 2, 'call again with method="chrome"')
        await check_url(final_url)  # a redirect the tab followed could land on a private address
        await solver.harvest(final_url)  # the browser just proved itself here: plain requests can reuse that
    except chrome.LoginRequired as e:
        raise LoginWall(str(e)) from e
    except Exception as e:  # Chrome down, no profile to start it: let the next stage try
        raise FetchError(str(e)) from e
    return 200, "text/html", html.encode()


STAGES = [("curl_cffi", _curl_cffi), ("camoufox", _camoufox), ("chrome_cdp", _chrome_cdp),
          ("camoufox_visible", _camoufox_visible),
          ("firecrawl", _firecrawl), ("jina", _jina)]
# method= forces a single stage (or pair) instead of the full escalation chain.
METHOD_STAGES = {
    "plain": [("curl_cffi", _curl_cffi)],
    "tor": [("curl_cffi", _curl_cffi)],
    "browser": [("camoufox", _camoufox), ("camoufox_visible", _camoufox_visible)],
    "chrome": [("chrome_cdp", _chrome_cdp)],
}
METHODS = ("auto", "plain", "browser", "chrome", "tor", "archive")


async def fetch(url: str, timeout: int = 15, interactive: bool = True, on_stage=None,
                deadline: float = FETCH_TOTAL_DEADLINE, method: str = "auto") -> Page:
    """Run the stage chain; if the site is unreachable directly, run it again through Tor. If every
    live stage fails, or succeeds but the page is an obvious paywall stub, fall back to an archived
    copy (archive.today, then the closest Wayback Machine snapshot).
    method picks a single stage instead of the chain, and skips the archive fallback on failure:
    plain (curl_cffi only), browser (camoufox, visible window if it's still blocked), chrome (your
    own Chrome over CDP; needs CHROME_CDP_URL), tor (curl_cffi via Tor), archive (skip live
    fetching, read only the archived copy). auto (default) is the chain described above.
    interactive=False never opens a visible window (for batch reads nobody is watching).
    on_stage(name) is awaited before each stage, for progress reporting.
    deadline is the wall-clock budget in seconds for the whole chain (direct + Tor retry); the
    interactive visible-window stage only runs if enough of it remains."""
    await check_url(url)
    if method not in METHODS:
        raise FetchError(f"unknown method {method!r}; use one of {', '.join(METHODS)}")
    if method == "archive":
        page = await _paywall_fallback(url, timeout, on_stage)
        if page:
            return page
        raise FetchError("no archived copy found (archive.today and Wayback both failed)")
    if method != "auto":
        proxy = TOR if method == "tor" else None
        return await _escalate(url, timeout, proxy, interactive, on_stage, time.monotonic() + deadline,
                               stages=METHOD_STAGES[method])
    host = urlparse(url).hostname or ""
    end = time.monotonic() + deadline
    try:
        page = await _live_fetch(url, timeout, interactive, on_stage, end, host)
    except LoginWall:
        # A paywalled article often redirects to a login page; its archived copy is the better answer.
        # Only when there is none does the agent need to ask the user to log in.
        page = await _paywall_fallback(url, timeout, on_stage)
        if page:
            return page
        raise
    except FetchError:
        page = await _paywall_fallback(url, timeout, on_stage)
        if page:
            return page
        raise
    if is_paywalled(page.text):
        better = await _paywall_fallback(url, timeout, on_stage)
        if better:
            return better
    return page


async def _live_fetch(url: str, timeout: int, interactive: bool, on_stage, end: float, host: str) -> Page:
    if known := egress.learned(host):
        try:
            page = await _escalate(url, timeout, known, interactive, on_stage, end)
            return page._replace(via=f"{page.via}+{egress.label(known)}")
        except FetchError:
            egress.forget(host)  # that exit no longer gets this host: start over from direct
    try:
        return await _escalate(url, timeout, None, interactive, on_stage, end)
    except FetchError as direct:
        if not str(direct).startswith("unreachable"):
            raise
        reasons = []
        for proxy in egress.exits():  # the connection is cut here: leave from somewhere else
            try:
                page = await _escalate(url, timeout, proxy, interactive, on_stage, end)
            except FetchError as e:
                reasons.append(f"{egress.label(proxy)}: {e}"[:200])
                continue
            egress.learn(host, proxy)
            return page._replace(via=f"{page.via}+{egress.label(proxy)}")
        raise FetchError(f"{direct}; via {'; '.join(reasons)}") from direct


# Phrases that only show up on a paywall's teaser stub, never on the article itself. Paired with
# a short-text check so a normal page that happens to mention "subscribe" isn't misdetected.
_PAYWALL_MARKERS = (
    "subscribe to continue reading", "subscribe now to continue reading", "to continue reading this",
    "to keep reading, subscribe", "you have reached your article limit", "you've reached your article limit",
    "this article is for subscribers only", "already a subscriber? sign in",
    "create a free account to continue reading", "sign in or subscribe to continue",
)
_PAYWALL_STUB_CHARS = 1200  # a real article runs longer than this; a paywall stub is one teaser paragraph


def is_paywalled(text: str) -> bool:
    if len(text) > _PAYWALL_STUB_CHARS:
        return False
    low = text.lower()
    return any(m in low for m in _PAYWALL_MARKERS)


# archive.today's own captcha wall (a reCAPTCHA widget), distinct from CHALLENGE_MARKERS: those
# are matched against every site fetch() reads, and "g-recaptcha" is too common on ordinary pages
# (contact forms, comment sections) to be a safe marker there. Confirmed by hand: /newest/<url>
# answers curl_cffi's Chrome fingerprint directly, for both hits and a clean 404 on a miss -- but
# a URL archive.today gets hit with often enough (a widely-shared paywalled story) can still tip
# into this captcha instead, even for a plain GET.
_ARCHIVE_CAPTCHA = b'id="g-recaptcha"'


async def _archive_today(url: str, timeout: int) -> Page | None:
    """archive.today's newest snapshot of url, via the plain redirect endpoint."""
    try:
        status, content_type, body = await _curl_cffi(f"https://archive.ph/newest/{url}", timeout)
    except Exception:  # noqa: BLE001 - archive.today being unreachable isn't fetch()'s error to raise
        return None
    if status >= 400 or is_binary(content_type, body) or is_challenge(body) or _ARCHIVE_CAPTCHA in body:
        return None
    text = await asyncio.to_thread(to_text, url, content_type, body)
    if not text.strip():
        return None
    return Page("archive.today", content_type, body, text)


async def _paywall_fallback(url: str, timeout: int, on_stage=None) -> Page | None:
    """archive.today, then the closest Wayback snapshot: whichever has a readable copy of a
    paywalled or otherwise dead page."""
    if on_stage:
        await on_stage("archive.today")
    page = await _archive_today(url, timeout)
    if page:
        return page
    if on_stage:
        await on_stage("wayback")
    return await archived_page(url, timeout)


async def archived_page(url: str, timeout: int, timestamp: str = "") -> Page | None:
    """The archived copy closest to timestamp (YYYY[MM[DD]], default now), fetched via the raw
    `id_` replay form so the bytes are the original page, not archive.org's replay UI around it.
    fetch() uses it as the last resort when every live stage failed."""
    import wayback  # local import: wayback.py imports fetch, so this stays out of the module cycle

    try:
        replay = await wayback.closest(url, timestamp)
    except Exception:  # noqa: BLE001 - archive.org being unreachable isn't fetch()'s error to raise
        return None
    match = replay and re.search(r"/web/(\d{4,14})", replay)
    if not match:
        return None
    ts = match.group(1)
    raw_url = f"https://web.archive.org/web/{ts}id_/{url}"
    try:
        status, content_type, body = await _curl_cffi(raw_url, timeout, impersonate=None)  # chrome fp hangs here
    except Exception:  # noqa: BLE001 - a broken snapshot isn't better than no answer
        return None
    if status >= 400 or is_binary(content_type, body):
        return None
    text = await asyncio.to_thread(to_text, url, content_type, body)
    if not text.strip():
        return None
    date = f"{ts[:4]}-{ts[4:6]}-{ts[6:8]}" if len(ts) >= 8 else ts
    return Page(f"wayback (snapshot {date})", content_type, body, text)


async def _escalate(url: str, timeout: int, proxy: str | None, interactive: bool = True, on_stage=None,
                    deadline: float | None = None, stages=STAGES) -> Page:
    """Escalate through stages (default STAGES; method= passes a shorter list) until one returns
    real content. Raises FetchError with every attempt."""
    attempts, thin = [], None
    host = urlparse(url).hostname or ""
    default_chain = stages is STAGES and not proxy  # a method= pick or a Tor retry isn't evidence about the host
    known = route_for(host) if default_chain else ""
    if known:  # this host was only ever read by a later stage: start there, and fall back to the earlier ones if it fails
        order = [x for x in stages if x[0] == known] + [x for x in stages if x[0] != known]
        stages = order
    for name, stage in stages:
        if name == "camoufox_visible" and not interactive:
            continue
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                attempts.append(f"{name}: skipped (fetch budget ran out)")
                break
            if name == "camoufox_visible" and remaining < 10:
                attempts.append(f"{name}: skipped (only {remaining:.0f}s left in fetch budget)")
                continue
        if on_stage:
            await on_stage(name + (f" via {egress.label(proxy)}" if proxy else ""))
        try:
            status, content_type, body = await stage(url, timeout, proxy, deadline=deadline)
        except LoginWall:
            raise
        except Exception as e:  # noqa: BLE001 - any stage failure escalates to the next
            if name == "curl_cffi" and is_unreachable(e):
                # a browser can't get past a cut connection either; skip straight to the Tor retry
                raise FetchError(f"unreachable ({str(e)[:120]})") from e
            attempts.append(f"{name}: {type(e).__name__}: {e}"[:200])
            continue
        if status >= 400 and status not in RETRYABLE:
            raise FetchError(f"{name}: HTTP {status}")  # a real 404 won't improve with stealth
        if status in RETRYABLE or is_challenge(body):
            attempts.append(f"{name}: blocked (HTTP {status})")
            continue
        if is_binary(content_type, body):
            raise FetchError(f"{name}: not a readable page ({content_type or 'binary data'}, {len(body):,} bytes)")
        text = await asyncio.to_thread(to_text, url, content_type, body)  # pymupdf/trafilatura/OCR are CPU-bound
        if "html" in content_type.lower() and (shop := product_facts.block(url, body)):
            text = shop + text  # first, so the smallest max_chars window and a query= still show them
        if ocr.is_image(content_type, body) and not text.strip():  # a photo: no browser stage will find text either
            raise FetchError(f"{name}: an image with no readable text ({content_type}, {len(body):,} bytes)")
        if is_wall_text(text):  # a bot check served with HTTP 200: a stealthier stage may pass it
            attempts.append(f"{name}: blocked (bot check page)")
            continue
        # A JS app shell: lots of HTML, little or no content text. The browser stage renders it.
        if name == "curl_cffi" and (is_shell(url, text, body) or is_thin_retail(url, text)):
            attempts.append(f"{name}: JS shell ({len(body):,}B html -> {len(text):,} chars text)")
            continue
        if name in ("camoufox", "chrome_cdp") and thin is None and is_thin_render(text, body) and name != stages[-1][0]:
            thin = Page(name, content_type, body, text)  # keep it: if no later stage does better, this is the answer
            attempts.append(f"{name}: page rendered but holds almost no content")
            continue
        if not text.strip() or (body.strip() in (b"{}", b"[]", b"null") and "json" in content_type.lower() and name == "curl_cffi"):
            attempts.append(f"{name}: empty")  # includes the "{}" some stores send a script instead of the page
            continue
        if default_chain and (attempts or known):  # the first stage working at once is the normal case: nothing to learn
            remember_route(host, name)
        return Page(name, content_type, body, text)
    if thin is not None:
        return thin
    raise FetchError("; ".join(attempts))


def canonical_url(url: str) -> str:
    """The URL without #fragment and tracking parameters, so spellings of one page share a cache entry."""
    p = urlparse(url)
    query = urlencode([(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if not _TRACKING.match(k.lower())])
    return urlunparse(p._replace(query=query, fragment=""))


def _cache_dir() -> Path:
    """The owner's CACHE; anyone else's own folder (a page their signed-in Chrome read is theirs alone)."""
    import profiles

    return CACHE if profiles.is_owner() else profiles.state_dir() / "cache"


def _cache_file(url: str) -> Path:
    return _cache_dir() / (hashlib.md5(canonical_url(url).encode()).hexdigest() + ".txt")


def cache_get(url: str, max_age: int | None = None) -> str | None:
    """The cached text if it's younger than max_age seconds (default: CACHE_TTL). The file's own
    mtime is the fetch time, so no separate timestamp needs storing. max_age=0 never returns a hit.
    A cache entry never lives past CACHE_TTL regardless of max_age (cache_put prunes on that
    schedule), so max_age only usefully narrows the window, not widens it."""
    age = CACHE_TTL if max_age is None else max_age
    if age <= 0:
        return None
    f = _cache_file(url)
    try:
        if time.time() - f.stat().st_mtime < age:
            text = f.read_text()
            junk = is_wall_text(text) or re.sub(r"\A---\n.*?\n---\n", "", text, count=1, flags=re.DOTALL).strip() in ("{}", "[]", "null")
            return None if junk else text  # a gate page or an empty answer cached by an older version is not an answer
    except FileNotFoundError:
        pass  # another call's cache_put pruned it, or it never existed
    return None


CACHE_PRUNE_INTERVAL = 600  # seconds between sweeps for expired entries; not on every write
_last_prune: dict[Path, float] = {}  # cache folder -> last sweep


def _prune_cache(now: float, folder: Path) -> None:
    """Drop expired entries so the cache doesn't grow forever, then the oldest until it fits CACHE_MAX_BYTES."""
    kept = []
    for f in folder.glob("*.txt"):
        try:
            st = f.stat()
        except FileNotFoundError:
            continue  # another sweep removed it
        if now - st.st_mtime > CACHE_TTL:
            f.unlink(missing_ok=True)
        else:
            kept.append((st.st_mtime, st.st_size, f))
    total = sum(size for _, size, _ in kept)
    for _, size, f in sorted(kept):
        if total <= CACHE_MAX_BYTES:
            break
        f.unlink(missing_ok=True)
        total -= size


def cache_put(url: str, text: str, indexed: bool = True) -> None:
    import profiles

    folder = _cache_dir()
    folder.mkdir(parents=True, exist_ok=True)
    now = time.time()
    if now - _last_prune.get(folder, 0) > CACHE_PRUNE_INTERVAL:
        _prune_cache(now, folder)
        _last_prune[folder] = now
    store.write_text_atomic(_cache_file(url), text)
    if indexed and profiles.is_owner(profiles.current()):  # the local index is searched by everyone: only the owner's pages go in
        index.add_page(url, text)


async def fetch_text(url: str, timeout: int = 15, max_age: int | None = None, interactive: bool = True,
                     on_stage=None, deadline: float = FETCH_TOTAL_DEADLINE, method: str = "auto") -> tuple[str, str]:
    """(via, text). max_age: None uses the default 1h cache, 0 always fetches live, N accepts a
    cached copy up to N seconds old. method picks which stage(s) fetch() uses; see fetch()."""
    cached = await asyncio.to_thread(cache_get, url, max_age)  # a page file read off the event loop
    if cached is not None:
        return "cache", cached
    key = (canonical_url(url), method)
    failed = _failed.get(key)
    if failed and max_age != 0 and time.time() - failed[0] < NEGATIVE_TTL:
        raise FetchError(f"{failed[1]} (same failure seen {int(time.time() - failed[0])}s ago; max_age=0 retries)")
    task = _inflight.get(key)  # the same page asked for several times at once is fetched once
    if task is None:
        task = _inflight[key] = asyncio.create_task(_fetch_and_cache(url, key, timeout, interactive, on_stage, deadline, method))
        task.add_done_callback(lambda _: _inflight.pop(key, None))
    return await asyncio.shield(task)


_inflight: dict[tuple, asyncio.Task] = {}
_failed: dict[tuple, tuple[float, str]] = {}


async def _fetch_and_cache(url: str, key: tuple, timeout: int, interactive: bool, on_stage, deadline: float,
                           method: str) -> tuple[str, str]:
    try:
        page = await fetch(url, timeout, interactive, on_stage, deadline, method)
    except FetchError as e:
        if re.search(r"HTTP 4\d\d", str(e)):  # a 404 or a block page, not a timeout or a busy browser
            _failed[key] = (time.time(), str(e))
            store.trim(_failed)
        raise
    _failed.pop(key, None)
    # API responses (JSON) are cached for repeat calls but kept out of the history index
    await asyncio.to_thread(cache_put, url, page.text, "json" not in page.content_type)  # the FTS insert and prune stall the event loop
    return page.via, page.text


def window(text: str, start: int, max_chars: int) -> str:
    """Slice long documents so agents can page through them instead of losing the tail."""
    chunk = text[start:start + max_chars]
    end = start + len(chunk)
    if end < len(text):
        chunk += f"\n\n[showing {start}-{end} of {len(text)}; call again with start={end}]"
    return chunk
