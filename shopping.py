"""Shopping: price history and cross-store price comparison, India-first.

price_history reads pricehistory.app product pages (keyless; the meta description alone carries
lowest/average/highest/MRP/current). compare gathers cross-store prices: India uses Smartprix's
comparison table plus live Amazon.in/Flipkart/Croma/Reliance Digital search pages; other countries
use Google Shopping through the agent Chrome with DOM-level price extraction. Prices are normalised
with a currency, sorted cheapest first, and cached in memory for 6 hours.
"""
import asyncio
import html as htmllib
import json
import os
import re
import time
from urllib.parse import quote

import chrome
import providers
from media import http

_UA = "web-search-mcp/1.0 (+https://github.com/govinda610/web-search-mcp)"
_CACHE_TTL = 6 * 3600
_cache: dict[tuple, tuple[float, str]] = {}
_chrome_lock = asyncio.Lock()  # simultaneous CDP targets can abort one another's navigation

_SYM = {"INR": "₹", "USD": "$", "GBP": "£", "EUR": "€", "AED": "AED ", "SGD": "S$", "JPY": "¥"}


# ---------------------------------------------------------------- helpers

def _clean(text: str, limit: int = 300) -> str:
    return re.sub(r"\s+", " ", htmllib.unescape(re.sub(r"<[^>]+>", " ", text or ""))).strip()[:limit]


def _words(text: str) -> set:
    return set(re.findall(r"[a-z0-9]+", (text or "").lower()))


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


async def _fetch_html(url: str) -> str:
    """Raw HTML via media.http, falling back to the agent Chrome on a bot check / block."""
    try:
        html = (await http(url, timeout=25, headers={"User-Agent": _UA})).text
        if len(html) > 2000 and not any(x in html for x in (
                "Robot Check", "Enter the characters you see below", "challenge-container",
                "Access Denied", "awsWafCookieDomainList", "captcha")):
            return html
    except Exception:  # noqa: BLE001, S110 - anonymous HTTP blocked: Chrome is the fallback
        pass
    async with _chrome_lock:
        _, html, _ = await chrome.render(url, timeout=45, retry_hint="call shop_compare again", settle=4)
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


async def _resolve_pricehistory(term: str) -> str | None:
    """A product link / ASIN / name -> a pricehistory.app /p/ page. The site's own search via the agent
    Chrome accepts a store link directly (and passes Cloudflare); web search is the fallback."""
    try:
        async with _chrome_lock, chrome.session("https://pricehistory.app/", "call price_history again",
                                                settle=4, timeout=40) as page:
            inp = page.locator("input#search")
            await inp.fill(term)
            await inp.press("Enter")
            await asyncio.sleep(5)
            if "/p/" in page.url:
                return page.url
            links = await page.evaluate(
                "() => [...new Set([...document.querySelectorAll('a[href*=\"/p/\"]')].map(a=>a.href))]")
            if links:
                return links[0]
    except Exception:  # noqa: BLE001, S110 - Chrome unavailable: fall back to web search
        pass
    for h in await _web_search(f"site:pricehistory.app {term}"):
        if "pricehistory.app/p/" in h["url"]:
            return h["url"]
    return None


async def price_history(url_or_query: str) -> str:
    """pricehistory.app summary for a product URL, ASIN, or name: store, current, lowest (+date),
    average, highest (+date), MRP, recent drops, and a good/average/high verdict."""
    key = ("ph", url_or_query.strip().lower())
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < _CACHE_TTL:
        return hit[1]
    target = url_or_query.strip()
    if "pricehistory.app/p/" in target:
        page_url = target
    else:
        term = f"https://www.amazon.in/dp/{target}" if re.fullmatch(r"[A-Z0-9]{10}", target) else target
        page_url = await _resolve_pricehistory(term)
        if not page_url:
            raise ValueError(f"no pricehistory.app page found for {url_or_query!r}")
    html = await _fetch_html(page_url)
    rec = _parse_pricehistory(html)
    if rec["current"] is None and rec["lowest"] is None:
        raise ValueError(f"could not parse price history from {page_url}")
    cur = rec["current"]
    lines = [rec["title"] or target,
             f"store: {rec['store']}" + (f" · code: {rec['code']}" if rec["code"] else ""),
             f"current: {_money(cur, 'INR')}" + (f" · MRP: {_money(rec['mrp'], 'INR')}" if rec["mrp"] else ""),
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

async def _smartprix(query: str) -> list:
    hits = await _web_search(f"site:smartprix.com {query}")
    url = next((h["url"] for h in hits if "ppd" in h["url"]), None)
    if not url:
        return []
    text = _clean(await _fetch_html(url), 200000)
    pairs = re.findall(
        r"\b(Amazon|Flipkart|Myntra|Croma|Reliance Digital|Tata CLiQ|Vijay Sales|Sony Center)\s*₹\s?([\d,]+)", text)
    rows, seen = [], set()
    for store, price in pairs:
        if store in seen:
            continue
        seen.add(store)
        amount, cur = _parse_price("₹" + price)
        rows.append(_row(query, amount, cur or "INR", store, url))
    return rows


_AMAZON_TLD = {"US": "com", "UK": "co.uk", "DE": "de", "FR": "fr", "AE": "ae", "SG": "sg", "JP": "co.jp",
               "CA": "ca", "AU": "com.au", "IT": "it", "ES": "es", "NL": "nl", "SE": "se", "PL": "pl",
               "BR": "com.br", "MX": "com.mx", "SA": "sa", "EG": "eg", "TR": "com.tr", "IN": "in"}


async def _amazon_search(query: str, domain: str, seller: str) -> list:
    html = await _fetch_html(f"https://www.{domain}/s?k={quote(query)}")
    words = _words(query)
    best = None
    for card in html.split('data-component-type="s-search-result"')[1:]:
        asin = re.search(r'data-asin="([A-Z0-9]{10})"', card)
        title = _clean(" ".join(re.findall(r"<h2[^>]*>(.*?)</h2>", card, re.DOTALL)))
        price_m = re.search(r'a-offscreen">([^<]+)<', card)
        if price_m:
            price = price_m.group(1)
        else:
            whole = re.search(r'a-price-whole">([^<]*)<', card)
            sym = re.search(r'a-price-symbol">([^<]*)<', card)
            price = ((sym.group(1) if sym else "") + whole.group(1)) if whole else ""
        if not (asin and price and title):
            continue
        score = len(words & _words(title))
        if score and (best is None or score > best[0]):
            best = (score, title, price, asin.group(1))
    if best:
        amount, cur = _parse_price(best[2])
        return [_row(best[1], amount, cur, seller, f"https://www.{domain}/dp/{best[3]}")]
    return []


async def _amazon_in(query: str) -> list:
    return await _amazon_search(query, "amazon.in", "Amazon.in")


async def _flipkart(query: str) -> list:
    html = await _fetch_html(f"https://www.flipkart.com/search?q={quote(query)}")
    words = _words(query)
    for card in re.split(r'data-id="', html)[1:]:
        title = re.search(r'title="([^"]{10,})"', card)
        price = re.search(r'<div[^>]*>₹\s?([\d,]+)', card)
        link = re.search(r'href="(/[^"]+/p/[^"]+)"', card)
        if title and price and (words & _words(title.group(1))):
            amount, cur = _parse_price("₹" + price.group(1))
            url = "https://www.flipkart.com" + htmllib.unescape(link.group(1)) if link else ""
            return [_row(title.group(1), amount, cur or "INR", "Flipkart", url)]
    return []


async def _store_search(query: str, seller: str, url: str) -> list:
    """Best-effort live price from a retailer's search page (Croma, Reliance Digital)."""
    try:
        text = _clean(await _fetch_html(url), 200000)
        price = re.search(r"₹\s?([\d,]+)", text)
        if price:
            amount, cur = _parse_price(price.group(0))
            return [_row(query, amount, cur or "INR", seller, url)]
    except Exception:  # noqa: BLE001, S110 - one retailer down shouldn't sink the comparison
        pass
    return []


async def _compare_in(query: str) -> tuple[list, list]:
    fns = [_smartprix(query), _amazon_in(query), _flipkart(query),
           _store_search(query, "Croma", f"https://www.croma.com/searchB?q={quote(query)}%3Arelevance"),
           _store_search(query, "Reliance Digital", f"https://www.reliancedigital.in/search?q={quote(query)}")]
    runs = await asyncio.gather(*fns, return_exceptions=True)
    rows, notes = [], []
    for name, payload in zip(("smartprix", "amazon.in", "flipkart", "croma", "reliance digital"), runs):
        if isinstance(payload, Exception):
            notes.append(f"{name}: failed ({type(payload).__name__})")
            continue
        notes.append(f"{name}: {len(payload)}")
        rows.extend(payload)
    return rows, notes


# ---------------------------------------------------------------- Google Shopping (other countries)

_GSHOP_JS = """() => {
  const seen=new Set(); const out=[];
  const cards=[...document.querySelectorAll('div.UC8ZCe, div.sh-dgr__grid-result, div[data-offer-docid]')];
  for(const c of cards){
    const lines=(c.innerText||'').split('\\n').map(s=>s.trim()).filter(Boolean);
    if(!lines.length)continue;
    const title=lines[0].split('About this result')[0].trim();
    const pm=(c.innerText||'').match(/[₹$£€]\\s?[\\d,]+(?:\\.\\d+)?|AED\\s?[\\d,]+|S\\$\\s?[\\d,]+/);
    if(!pm)continue;
    const price=pm[0];
    let seller='';
    for(const ln of lines.slice(1)){
      if(/[₹$£€]/.test(ln)||/% off|& more|Free delivery|delivery by|^[\\d.]+\\(/.test(ln)||ln===title)continue;
      seller=ln;break;
    }
    const key=title+'|'+price;
    if(seen.has(key))continue; seen.add(key);
    const a=c.querySelector('a[href*="aclk"], a[href*="adurl"]');
    let url='';
    if(a){const m=a.href.match(/adurl=([^&]+)/);url=m?decodeURIComponent(m[1]):a.href;}
    out.push({title,price,seller,url});
  }
  return JSON.stringify(out);
}"""


async def _google_shopping(query: str, country: str) -> tuple[list, list]:
    url = f"https://www.google.com/search?q={quote(query)}&tbm=shop&gl={country.lower()}&hl=en"
    async with _chrome_lock:
        final, _, text = await chrome.render(url, timeout=45, retry_hint="call shop_compare again",
                                             settle=5, scrolls=1, js=_GSHOP_JS)
    if "/sorry/" in final or "unusual traffic" in text:
        raise ValueError("Google Shopping bot check (CAPTCHA); solve it once in the agent Chrome, then call again")
    rows = []
    for r in json.loads(text):
        amount, cur = _parse_price(r["price"])
        if amount:
            rows.append(_row(r["title"], amount, cur, r.get("seller", ""), r.get("url", "")))
    return rows, [f"google shopping ({country}): {len(rows)}"]


async def _compare_other(query: str, country: str) -> tuple[list, list]:
    """Google Shopping first; when it is bot-blocked, fall back to that country's Amazon domain."""
    notes = []
    try:
        rows, gnotes = await _google_shopping(query, country)
        notes += gnotes
        if rows:
            return rows, notes
    except Exception as e:  # noqa: BLE001 - CAPTCHA / block: try the Amazon fallback
        notes.append(f"google shopping: failed ({type(e).__name__})")
    tld = _AMAZON_TLD.get(country, "com")
    rows = await _amazon_search(query, f"amazon.{tld}", f"Amazon.{tld}")
    notes.append(f"amazon.{tld}: {len(rows)}")
    return rows, notes


# ---------------------------------------------------------------- compare

async def compare(query: str, country: str = "IN") -> str:
    """Cross-store prices for a product, cheapest first. country=IN uses Indian stores; other codes
    (US, UK, DE, AE, SG...) use Google Shopping via the agent Chrome, falling back to that country's
    Amazon domain when Google is bot-blocked."""
    country = (country or "IN").upper()
    key = ("cmp", query.strip().lower(), country)
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < _CACHE_TTL:
        return hit[1]
    if country == "IN":
        rows, notes = await _compare_in(query)
    else:
        rows, notes = await _compare_other(query, country)
    rows = [r for r in rows if r["amount"] > 0]
    rows.sort(key=lambda r: r["amount"])
    if not rows:
        raise ValueError(f"no prices found for {query!r} in {country} ({', '.join(notes)})")
    body = "\n".join(_line(r) for r in rows[:20])
    out = f'prices for "{query}" ({country}), cheapest first:\n{body}\n\nsources: {", ".join(notes)}'
    _cache[key] = (time.time(), out)
    return out
