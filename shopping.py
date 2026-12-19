"""Shopping: price history and cross-store price comparison, India-first.

price_history reads pricehistory.app product pages (keyless), picks the listing that matches the
asked model, and refreshes the current price from the live store when it can. compare gathers
cross-store prices: India uses Smartprix plus live Amazon.in/Flipkart/Croma/Reliance Digital/Tata
CLiQ/Vijay Sales search; other countries use that country's Amazon domain in its own currency and,
for the US, Walmart. Listings are matched against the query's significant tokens (model numbers must
match exactly), non-matching rows are dropped, and prices are sorted cheapest first. Cached 6 h.
"""
import asyncio
import html as htmllib
import json
import os
import re
import time
from urllib.parse import parse_qs, quote, urlparse

import chrome
import providers
from net import http

_UA = "web-search-mcp/1.0 (+https://github.com/govinda610/web-search-mcp)"
_CACHE_TTL = 6 * 3600
_cache: dict[tuple, tuple[float, str]] = {}
_chrome_lock = asyncio.Lock()  # simultaneous CDP targets abort one another's navigation

_SYM = {"INR": "₹", "USD": "$", "GBP": "£", "EUR": "€", "AED": "AED ", "SGD": "S$", "JPY": "¥",
        "CAD": "C$", "AUD": "A$", "BRL": "R$", "MXN": "MX$", "SAR": "SAR ", "EGP": "E£",
        "TRY": "₺", "SEK": "kr", "PLN": "zł"}
_PER_STORE = 3
_STOP = {"the", "a", "an", "with", "for", "and", "of", "in", "on", "new", "latest", "genuine"}


# ---------------------------------------------------------------- matching

def _clean(text: str, limit: int = 300) -> str:
    return re.sub(r"\s+", " ", htmllib.unescape(re.sub(r"<[^>]+>", " ", text or ""))).strip()[:limit]


def _sig(query: str) -> list:
    out = []
    for t in re.findall(r"[a-z0-9]+", query.lower()):
        if t not in _STOP and (any(c.isdigit() for c in t) or len(t) >= 2):
            out.append(t)
    return out


_TIER = {"pro", "max", "plus", "mini", "ultra", "fe", "lite", "se", "air"}


def _model_rx(tok: str) -> re.Pattern:
    """A model token ('141', 's24', '128gb') as a regex: exact and digit-bounded, tolerating a space
    between number and unit ('128 GB') and ordinals ('4th'), but not a glued suffix ('16e')."""
    body = r"\s*".join(re.escape(p) for p in re.findall(r"[a-z]+|[0-9]+", tok))
    if tok.isdigit():
        body += r"(?:st|nd|rd|th)?"
        post = r"(?![a-z0-9])"
    elif tok[-1].isdigit():
        post = r"(?!\d)"
    else:
        post = r"(?![a-z0-9])"
    return re.compile(r"(?<![a-z0-9])" + body + post)


def _matches(query: str, title: str) -> bool:
    """True when every significant query token is in the title and the model matches exactly: a
    cheaper wrong model ('Airdopes Supreme' for '141', 'iPhone 16e/16 Plus' for '16') is rejected."""
    sig = _sig(query)
    if not sig:
        return True
    tl = (title or "").lower()
    tw = set(re.findall(r"[a-z0-9]+", tl))
    qset = set(sig)
    for t in sig:
        if any(c.isdigit() for c in t):
            m = _model_rx(t).search(tl)
            if not m:
                return False
            nxt = re.match(r"\s*(\+|[a-z]+)", tl[m.end():])
            if nxt and (nxt.group(1) == "+" or nxt.group(1) in _TIER) and nxt.group(1) not in qset:
                return False  # a different model tier: 16 Plus, S24 FE, S24+
        elif t not in tw:
            return False
    return True


_ACC_NOUN = re.compile(r"\b(case|cases|cover|covers|skin|skins|sleeve|strap|straps|remote|protector|glass|film|mount|holder|stand|clicker)\b", re.IGNORECASE)
_ACC_FOR = re.compile(r"\b(for|compatible|fits|replacement|and|wallet|shield|silicone|transparent|rugged|display)\b", re.IGNORECASE)


def _is_accessory(title: str) -> bool:
    """'Case for Kindle Paperwhite' / 'Remote for ...' is an accessory, not the product itself."""
    return bool(_ACC_NOUN.search(title or "") and _ACC_FOR.search(title or ""))


# ---------------------------------------------------------------- helpers

def _parse_price(s: str) -> tuple[float, str]:
    """'₹24,899' / '$348.00' / 'INR 20,171.18' / '211,84 €' -> (amount, currency). Handles US/IN
    comma-thousands and European comma-decimal formats."""
    s = (s or "").strip()
    if "₹" in s or re.search(r"\bINR\b|\bRs\.?\b", s):
        cur = "INR"
    elif "S$" in s or re.search(r"\bSGD\b", s):
        cur = "SGD"
    elif "$" in s or re.search(r"\bUSD\b", s):
        cur = "USD"
    elif "£" in s or re.search(r"\bGBP\b", s):
        cur = "GBP"
    elif "€" in s or re.search(r"\bEUR\b", s):
        cur = "EUR"
    elif re.search(r"\bAED\b", s):
        cur = "AED"
    elif "¥" in s or re.search(r"\bJPY\b", s):
        cur = "JPY"
    else:
        cur = ""
    m = re.search(r"[\d.,]+", s)
    if not m:
        return 0.0, cur
    num = m.group(0)
    if "," in num and "." in num:
        num = num.replace(".", "").replace(",", ".") if num.rfind(",") > num.rfind(".") else num.replace(",", "")
    elif "," in num:
        num = num.replace(",", ".") if re.search(r",\d{2}$", num) else num.replace(",", "")
    try:
        return float(num), cur
    except ValueError:
        return 0.0, cur


def _money(amount: float, cur: str) -> str:
    sym = _SYM.get(cur, "")
    return f"{sym}{amount:,.0f}" if amount == int(amount) else f"{sym}{amount:,.2f}"


async def _web_search(query: str, n: int = 6) -> list:
    """SearXNG first, DuckDuckGo when it is down (both keyless)."""
    for fn in (providers.search_searxng, providers.search_duckduckgo):
        try:
            hits = await fn(query, n, os.environ, 20)
            if hits:
                return hits
        except Exception:  # noqa: BLE001, S112 - try the next provider
            continue
    return []


async def _fetch_html(url: str, cookies: dict | None = None) -> str:
    """Raw HTML via net.http, falling back to the agent Chrome on a bot check / block."""
    try:
        html = (await http(url, timeout=25, headers={"User-Agent": _UA}, cookies=cookies)).text
        if len(html) > 2000 and not any(x in html for x in (
                "Robot Check", "Enter the characters you see below", "challenge-container",
                "Access Denied", "awsWafCookieDomainList", "captcha")):
            return html
    except Exception:  # noqa: BLE001, S110 - anonymous HTTP blocked: Chrome is the fallback
        pass
    return await _chrome_html(url, settle=4)


async def _chrome_html(url: str, settle: float = 3.0) -> str:
    """A JS-rendered page from the agent Chrome; the lock serialises CDP navigations. One retry on a
    transient timeout (a login wall is raised, not retried)."""
    async with _chrome_lock:
        try:
            _, html, _ = await chrome.render(url, timeout=40, retry_hint="call prices again", settle=settle)
            return html
        except chrome.LoginRequired:
            raise
        except Exception:  # noqa: BLE001 - transient CDP timeout: try once more
            _, html, _ = await chrome.render(url, timeout=45, retry_hint="call prices again", settle=settle + 2)
            return html


def _row(title, amount, cur, seller, url) -> dict:
    return {"title": _clean(title, 160), "amount": amount, "currency": cur,
            "seller": seller, "url": url}


def _line(r: dict) -> str:
    return " · ".join(x for x in (_money(r["amount"], r["currency"]), r["title"], r["seller"], r["url"]) if x)

# ---------------------------------------------------------------- price history

def _parse_pricehistory(html: str) -> dict:
    meta = re.search(r'<meta[^>]+name="description"[^>]+content="([^"]+)"', html)
    meta = htmllib.unescape(meta.group(1)) if meta else ""

    def grab(label):
        m = re.search(rf"{label}:\s*₹\s?([\d,]+)", meta)
        return int(m.group(1).replace(",", "")) if m else None

    amounts = re.findall(r"₹\s?([\d,]+)", meta)
    text = _clean(html, 200000)
    low_date = re.search(r"Lowest Ever Price\s*₹[\d,]+\s*(\d{1,2}(?:st|nd|rd|th)?\s+\w+\s+\d{4})", text)
    high_date = re.search(r"Highest Price\s*₹[\d,]+\s*(\d{1,2}(?:st|nd|rd|th)?\s+\w+\s+\d{4})", text)
    store = re.search(r"Store Name\s*([\w.]+)", text)
    code = re.search(r"Store Product Code\s*([A-Z0-9]+)", text)
    title = re.search(r'<meta[^>]+property="og:title"[^>]+content="([^"]+)"', html)
    drops = re.findall(
        r"(?:Price Drop|Offer Price Drop|Coupon Price Drop)\s+(\d{1,2}\w+\s+\w+\s+\d{4})\s+"
        r"₹([\d,]+)\s*(?:→|&#8594;|->)\s*₹([\d,]+)\s+([\d.]+)%", text)
    return {"title": _clean(title.group(1)) if title else "",
            "store": store.group(1) if store else "", "code": code.group(1) if code else "",
            "current": int(amounts[-1].replace(",", "")) if amounts else None,
            "lowest": grab("Lowest Price"), "average": grab("Average Price"),
            "highest": grab("Highest Price"), "mrp": grab("MRP"),
            "lowest_date": low_date.group(1) if low_date else "",
            "highest_date": high_date.group(1) if high_date else "",
            "drops": drops[:3]}


def _verdict(current, lowest, average) -> str:
    if current is None:
        return "price unknown"
    if lowest and current <= lowest * 1.05:
        return "good price — at/near the lowest ever"
    if average and current <= average:
        return "good price — below the average"
    if average and current <= average * 1.15:
        return "average price"
    if average:
        return f"high — {round((current / average - 1) * 100)}% above the average"
    return "average price"


async def _amazon_live_price(asin: str) -> float | None:
    """The live Amazon.in buy-box price for an ASIN, to keep price_history's 'current' honest."""
    try:
        html = (await http(f"https://www.amazon.in/dp/{asin}", timeout=25, headers={"User-Agent": _UA})).text
    except Exception:  # noqa: BLE001 - live check is best-effort
        return None
    m = re.search(r'"priceAmount":\s*([\d.]+)', html)
    if m:
        return float(m.group(1))
    m = re.search(r'a-offscreen">₹\s?([\d,]+)', html)
    return float(m.group(1).replace(",", "")) if m else None

async def _resolve_pricehistory(term: str) -> str | None:
    """A product link / ASIN / name -> the pricehistory.app /p/ page whose title matches the asked
    model. The site's search via the agent Chrome passes Cloudflare; web search is the fallback."""
    specific = term.startswith("http") or re.fullmatch(r"[A-Z0-9]{10}", term)
    try:
        async with _chrome_lock, chrome.session("https://pricehistory.app/", "call prices(history=True) again",
                                                settle=4, timeout=40) as page:
            inp = page.locator("input#search")
            await inp.fill(term)
            await inp.press("Enter")
            await asyncio.sleep(5)
            if "/p/" in page.url:
                return page.url
            cands = await page.evaluate(
                "() => [...document.querySelectorAll('a[href*=\"/p/\"]')].map(a=>({href:a.href,text:(a.textContent||'').trim()}))")
            seen, first = set(), None
            for c in cands:
                if not c["text"] or c["href"] in seen:
                    continue
                seen.add(c["href"])
                first = first or c["href"]
                if not specific and _matches(term, c["text"]):
                    return c["href"]
            if first:
                return first
    except Exception:  # noqa: BLE001, S110 - Chrome unavailable: fall back to web search
        pass
    for h in await _web_search(f"site:pricehistory.app {term}"):
        if "pricehistory.app/p/" in h["url"]:
            return h["url"]
    return None


async def _amazon_live_listing(query: str) -> tuple[float | None, str | None]:
    """The cheapest live Amazon.in listing that matches the query: (price, ASIN). Anchors price_history
    to the listing actually sold now, not an older one with the same model name."""
    try:
        rows = await _amazon_search(query, "in", "Amazon.in")
    except Exception:  # noqa: BLE001 - live anchor is best-effort
        return None, None
    matched = [r for r in rows if r["amount"] > 0 and _matches(query, r["title"])
               and not _is_accessory(r["title"])]
    if not matched:
        return None, None
    matched.sort(key=lambda r: r["amount"])
    r = matched[0]
    return r["amount"], r["url"].rsplit("/", 1)[-1]


async def price_history(url_or_query: str) -> str:
    """pricehistory.app summary for a product URL, ASIN, or name: store, current (refreshed from the
    live store when possible), lowest (+date), average, highest (+date), MRP, recent drops, verdict."""
    key = ("ph", url_or_query.strip().lower())
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < _CACHE_TTL:
        return hit[1]
    target = url_or_query.strip()
    live_price = None
    if "pricehistory.app/p/" in target:
        page_url = target
    else:
        if re.fullmatch(r"[A-Z0-9]{10}", target):
            term = f"https://www.amazon.in/dp/{target}"
        else:
            live_price, live_asin = await _amazon_live_listing(target)
            term = f"https://www.amazon.in/dp/{live_asin}" if live_asin else target
        page_url = await _resolve_pricehistory(term)
        if not page_url and live_price:  # a brand-new listing may have no history yet: try the name
            page_url = await _resolve_pricehistory(target)
        if not page_url:
            raise ValueError(f"no pricehistory.app page found for {url_or_query!r}")
    html = await _fetch_html(page_url)
    rec = _parse_pricehistory(html)
    if rec["current"] is None and rec["lowest"] is None:
        raise ValueError(f"could not parse price history from {page_url}")
    cur, live_note = rec["current"], ""
    if live_price:
        if cur is not None and abs(live_price - cur) > 1:
            live_note = f" (live Amazon.in; pricehistory tracked {_money(cur, 'INR')})"
        cur = live_price
    elif rec["code"] and re.fullmatch(r"[A-Z0-9]{10}", rec["code"]):
        live = await _amazon_live_price(rec["code"])
        if live:
            if cur is not None and abs(live - cur) > 1:
                live_note = f" (live Amazon.in; pricehistory had {_money(cur, 'INR')})"
            cur = live
    lines = [rec["title"] or target,
             f"store: {rec['store']}" + (f" · code: {rec['code']}" if rec["code"] else ""),
             f"current: {_money(cur, 'INR')}{live_note}"
             + (f" · MRP: {_money(rec['mrp'], 'INR')}" if rec["mrp"] else ""),
             f"lowest: {_money(rec['lowest'], 'INR')}" + (f" ({rec['lowest_date']})" if rec["lowest_date"] else "")
             + f" · average: {_money(rec['average'], 'INR')}"
             + f" · highest: {_money(rec['highest'], 'INR')}" + (f" ({rec['highest_date']})" if rec["highest_date"] else "")]
    if rec["drops"]:
        lines.append("recent drops: " + "; ".join(
            f"{d} ₹{a}→₹{b} (-{p}%)" for d, a, b, p in rec["drops"]))
    lines.append(f"verdict: {_verdict(cur, rec['lowest'], rec['average'])}")
    lines.append(f"url: {page_url}")
    out = "\n".join(lines)
    _cache[key] = (time.time(), out)
    return out
# ---------------------------------------------------------------- India compare

_AMAZON_TLD = {"US": "com", "UK": "co.uk", "DE": "de", "FR": "fr", "AE": "ae", "SG": "sg", "JP": "co.jp",
               "CA": "ca", "AU": "com.au", "IT": "it", "ES": "es", "NL": "nl", "SE": "se", "PL": "pl",
               "BR": "com.br", "MX": "com.mx", "SA": "sa", "EG": "eg", "TR": "com.tr", "IN": "in"}
_AMAZON_CUR = {"in": "INR", "com": "USD", "co.uk": "GBP", "de": "EUR", "fr": "EUR", "it": "EUR",
               "es": "EUR", "nl": "EUR", "ae": "AED", "sg": "SGD", "co.jp": "JPY", "ca": "CAD",
               "com.au": "AUD", "com.br": "BRL", "com.mx": "MXN", "sa": "SAR", "eg": "EGP",
               "com.tr": "TRY", "se": "SEK", "pl": "PLN"}
_AMAZON_LOCALE = {"in": "en_IN", "com": "en_US", "co.uk": "en_GB", "de": "de_DE", "fr": "fr_FR",
                  "co.jp": "ja_JP", "ae": "en_AE", "sg": "en_SG"}


async def _smartprix(query: str) -> list:
    """Smartprix is a comparison site: web search finds the model's product (ppd) pages, whose
    keyless Product ld+json carries the lowest price. No browser needed."""
    hits = await _web_search(f"site:smartprix.com {query}")
    urls, seen = [], set()
    for h in hits:
        u = h["url"]
        if "ppd" in u and "www.smartprix.com" in u and u not in seen:
            seen.add(u)
            urls.append(u)
        if len(urls) >= 4:
            break
    rows = []
    for u in urls:
        try:
            html = (await http(u, timeout=20, headers={"User-Agent": _UA})).text
        except Exception:  # noqa: BLE001, S112 - one dead product page shouldn't sink the source
            continue
        for m in re.finditer(r'<script[^>]*application/ld\+json[^>]*>(.*?)</script>', html, re.DOTALL):
            try:
                d = json.loads(m.group(1))
            except Exception:  # noqa: BLE001, S112 - not every ld+json block is a product
                continue
            if d.get("@type") != "Product":
                continue
            offer = d.get("offers") or {}
            if isinstance(offer, list):
                offer = offer[0] if offer else {}
            price = offer.get("price")
            if price:
                rows.append(_row(d.get("name", ""), float(price), offer.get("priceCurrency", "INR"),
                                 "Smartprix", u))
    return rows


async def _amazon_dp_price(domain: str, asin: str, cookies: dict) -> float | None:
    """A variation/bundle card has no search-page price; read it from the product page."""
    try:
        html = (await http(f"https://www.{domain}/dp/{asin}", timeout=25,
                           headers={"User-Agent": _UA}, cookies=cookies)).text
    except Exception:  # noqa: BLE001 - best-effort
        return None
    m = re.search(r'"priceAmount":\s*([\d.]+)', html)
    return float(m.group(1)) if m else None


async def _amazon_search(query: str, tld: str, seller: str) -> list:
    domain = f"amazon.{tld}"
    cur = _AMAZON_CUR.get(tld, "USD")
    cookies = {"i18n-prefs": cur, "lc-main": _AMAZON_LOCALE.get(tld, "en_US")}
    html = await _fetch_html(f"https://www.{domain}/s?k={quote(query)}", cookies=cookies)
    rows, no_price = [], []
    for card in html.split('data-component-type="s-search-result"')[1:]:
        asin = re.search(r'data-asin="([A-Z0-9]{10})"', card)
        alt = re.search(r'alt="([^"]{15,})"', card)
        if not (asin and alt):
            continue
        title = re.sub(r"^Sponsored Ad\s*[-–—]\s*", "", alt.group(1))
        prices = re.findall(r'a-offscreen">([^<]+)<', card)
        price = next((p for p in prices if p.strip() and "List" not in p), "")
        amount, pc = _parse_price(price)
        if amount and (not pc or pc == cur):  # wrong currency served: never mislabel it
            rows.append(_row(title, amount, cur, seller, f"https://www.{domain}/dp/{asin.group(1)}"))
        elif not price:
            no_price.append((title, asin.group(1)))
    fetched = attempts = 0
    for title, asin in no_price:  # variation cards: get the price from the product page
        if fetched >= 2 or attempts >= 3:
            break
        if not _matches(query, title):
            continue
        attempts += 1
        amount = await _amazon_dp_price(domain, asin, cookies)
        if amount:
            rows.append(_row(title, amount, cur, seller, f"https://www.{domain}/dp/{asin}"))
            fetched += 1
    return rows


async def _flipkart(query: str) -> list:
    html = await _fetch_html(f"https://www.flipkart.com/search?q={quote(query)}")
    rows = []
    for card in re.split(r'data-id="', html)[1:]:
        title = re.search(r'title="([^"]{10,})"', card)
        price = re.search(r'<div[^>]*>₹\s?([\d,]+)', card)
        link = re.search(r'href="(/[^"]+/p/[^"]+)"', card)
        if not (title and price):
            continue
        amount, cur = _parse_price("₹" + price.group(1))
        url = _short_flipkart("https://www.flipkart.com" + htmllib.unescape(link.group(1))) if link else ""
        rows.append(_row(title.group(1), amount, cur or "INR", "Flipkart", url))
    return rows


async def _croma(query: str) -> list:
    """Croma serves an empty shell to curl; the agent Chrome renders the product list."""
    html = await _chrome_html(f"https://www.croma.com/searchB?q={quote(query)}%3Arelevance")
    rows = []
    for it in html.split('<li class="product-item">')[1:]:
        h3 = re.search(r'<h3[^>]*>(.*?)</h3>', it, re.DOTALL)
        price = re.search(r'data-testid="new-price">\s*₹\s?([\d,]+)', it)
        link = re.search(r'href="(/[^"]+/p/\d+)"', it)
        if not (h3 and price):
            continue
        amount, cur = _parse_price("₹" + price.group(1))
        url = "https://www.croma.com" + link.group(1) if link else ""
        rows.append(_row(_clean(h3.group(1)), amount, cur or "INR", "Croma", url))
    return rows


async def _reliance(query: str) -> list:
    """Reliance Digital's /search is a 404; the real results live at /products?q= (browser-only)."""
    url = f"https://www.reliancedigital.in/products?q={quote(query)}&page_no=1&page_size=12&page_type=number"
    html = await _chrome_html(url)
    rows = []
    for c in html.split('class="product-card"')[1:]:
        t = re.search(r'class="product-card-title"[^>]*>(.*?)</div>', c, re.DOTALL)
        p = re.search(r'class="price"[^>]*>(.*?)</div>', c, re.DOTALL)
        link = re.search(r'href="(/product/[^"]+)"', c)
        if not (t and p):
            continue
        amount, cur = _parse_price(_clean(p.group(1)))
        if not amount:
            continue
        u = "https://www.reliancedigital.in" + link.group(1) if link else url
        rows.append(_row(_clean(t.group(1)), amount, cur or "INR", "Reliance Digital", u))
    return rows

async def _tatacliq(query: str) -> list:
    url = f"https://www.tatacliq.com/search/?searchCategory=all&text={quote(query)}"
    html = await _chrome_html(url)
    parts = html.split('class="ProductModule__base"')
    rows = []
    for i in range(1, len(parts)):
        c = parts[i]
        links = re.findall(r'href="(/[^"]+/p-[a-z0-9]+)"', parts[i - 1])
        h2 = re.search(r'ProductDescription__description[^>]*>(.*?)</h2>', c, re.DOTALL)
        price = re.search(r'ProductDescription__discount[^>]*>\s*<h3[^>]*>\s*₹\s?([\d,]+)', c)
        if not (h2 and price):
            continue
        amount, cur = _parse_price("₹" + price.group(1))
        u = "https://www.tatacliq.com" + links[-1] if links else url
        rows.append(_row(_clean(h2.group(1)), amount, cur or "INR", "Tata CLiQ", u))
    return rows


async def _vijaysales(query: str) -> list:
    """Vijay Sales' real search is /search-listing?q= (browser-only; its GraphQL API answers 503)."""
    url = f"https://www.vijaysales.com/search-listing?q={quote(query)}"
    html = await _chrome_html(url, settle=4)
    rows = []
    for c in html.split('product-card__inner')[1:]:
        name = re.search(r'class="product-(?:name|fullname)">([^<]+)', c)
        price = re.search(r'data-price="([\d,]+)"', c)
        link = re.search(r'href="(https://www\.vijaysales\.com/p/[^"]+)"', c)
        if not (name and price):
            continue
        amount, cur = _parse_price("₹" + price.group(1))
        rows.append(_row(name.group(1), amount, cur or "INR", "Vijay Sales", link.group(1) if link else url))
    return rows


async def _walmart(query: str) -> list:
    """Keyless US source: the search page's __NEXT_DATA__ JSON carries items with a numeric USD price.
    Restored / pre-owned / open-box listings are skipped so the comparison reflects new prices."""
    html = await _fetch_html(f"https://www.walmart.com/search?q={quote(query)}")
    m = re.search(r'<script[^>]*id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.DOTALL)
    if not m:
        return []
    try:
        d = json.loads(m.group(1))
    except Exception:  # noqa: BLE001 - malformed JSON: no results
        return []
    sr = d.get("props", {}).get("pageProps", {}).get("initialData", {}).get("searchResult", {})
    items = [it for st in sr.get("itemStacks", []) for it in st.get("items", [])]
    rows = []
    for it in items:
        name, price = it.get("name", ""), it.get("price")
        if not name or not isinstance(price, (int, float)) or price <= 0:
            continue
        if re.search(r"\b(restored|pre-owned|open box|refurbished|renewed)\b", name, re.IGNORECASE):
            continue
        canonical = (it.get("canonicalUrl") or "").split("?")[0]
        url = "https://www.walmart.com" + canonical if canonical else ""
        rows.append(_row(name, float(price), "USD", "Walmart", url))
    return rows

# ---------------------------------------------------------------- compare

def _collect(query: str, fns: list, runs: list) -> tuple[list, list, int]:
    """Model-match each store's rows, drop the wrong ones (counting them), keep the cheapest few."""
    rows, notes, dropped_total = [], [], 0
    seen_urls = set()
    for (name, _), payload in zip(fns, runs):
        if isinstance(payload, Exception):
            notes.append(f"{name}: failed ({type(payload).__name__})")
            continue
        priced = [r for r in payload if r["amount"] > 0]
        matched = [r for r in priced if _matches(query, r["title"]) and not _is_accessory(r["title"])]
        dropped = len(priced) - len(matched)
        dropped_total += dropped
        matched.sort(key=lambda r: r["amount"])
        kept = []
        for r in matched:
            same = (name, " ".join(r["title"].lower().split()), r["amount"])  # one listing under several tracking URLs
            if (r["url"] and r["url"] in seen_urls) or same in seen_urls:
                continue
            seen_urls.update((r["url"], same))
            kept.append(r)
            if len(kept) >= _PER_STORE:
                break
        notes.append(f"{name}: {len(kept)}" + (f" (dropped {dropped})" if dropped else ""))
        rows.extend(kept)
    return rows, notes, dropped_total


async def _compare_in(query: str) -> tuple[list, list, int]:
    fns = [("smartprix", _smartprix(query)),
           ("amazon.in", _amazon_search(query, "in", "Amazon.in")),
           ("flipkart", _flipkart(query)),
           ("croma", _croma(query)),
           ("reliance digital", _reliance(query)),
           ("tata cliq", _tatacliq(query)),
           ("vijay sales", _vijaysales(query))]
    runs = await asyncio.gather(*(f for _, f in fns), return_exceptions=True)
    return _collect(query, fns, runs)


async def _compare_other(query: str, country: str) -> tuple[list, list, int]:
    """That country's Amazon domain in its own currency; Walmart as a second keyless US source."""
    tld = _AMAZON_TLD.get(country, "com")
    fns = [(f"amazon.{tld}", _amazon_search(query, tld, f"Amazon.{tld}"))]
    if country == "US":
        fns.append(("walmart", _walmart(query)))
    runs = await asyncio.gather(*(f for _, f in fns), return_exceptions=True)
    return _collect(query, fns, runs)


def _short_flipkart(url: str) -> str:
    """A Flipkart product link without its ~400 characters of search tracking: the path and pid are enough."""
    parts = urlparse(url)
    pid = parse_qs(parts.query).get("pid", [""])[0]
    return f"https://www.flipkart.com{parts.path}" + (f"?pid={pid}" if pid else "")


async def compare(query: str, country: str = "IN") -> str:
    """Cross-store prices for a product, cheapest first, up to 3 matching listings per store.
    country=IN uses Indian stores; other codes (US, UK, DE, AE, SG...) use that country's Amazon
    domain in its own currency (plus Walmart for the US). Wrong-model listings are dropped."""
    country = (country or "IN").upper()
    key = ("cmp", query.strip().lower(), country)
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < _CACHE_TTL:
        return hit[1]
    if country == "IN":
        rows, notes, dropped = await _compare_in(query)
    else:
        rows, notes, dropped = await _compare_other(query, country)
    rows.sort(key=lambda r: r["amount"])
    if not rows:
        raise ValueError(f"no matching prices found for {query!r} in {country} ({', '.join(notes)})")
    body = "\n".join(_line(r) for r in rows[:20])
    out = f'prices for "{query}" ({country}), cheapest first:\n{body}\n\nsources: {", ".join(notes)}'
    if dropped:
        out += f"\n{dropped} non-matching listing(s) dropped (wrong model or accessory)."
    _cache[key] = (time.time(), out)
    return out
