"""Ratings and review excerpts for products, places, media, apps and employers."""
import asyncio
import html as htmllib
import json
import os
import re
from urllib.parse import parse_qs, quote, urljoin, urlparse

from rapidfuzz import fuzz

import chrome
import datasets
import genuine
import media
import providers
import quota
from net import http

_UA = "web-search-mcp/1.0 (+https://github.com/govinda610/web-search-mcp)"
# AmbitionBox's wall rejects the repo UA outright (403) but passes a stock Chrome UA.
_BROWSER_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36"
_chrome_lock = asyncio.Lock()
# The agent Chrome is shared: a tab can be taken over by another caller, a navigation can be aborted,
# and a busy browser can refuse the CDP handshake. All three are worth one more try.
_TAB_DIED = "Target page, context or browser has been closed"
_RETRYABLE = (_TAB_DIED, "net::ERR_ABORTED", "connect_over_cdp", "Target closed")


def _clean(value: str, limit: int = 320) -> str:
    value = re.sub(r"(?s)<(script|style)\b.*?</\1>", " ", value or "")
    value = re.sub(r"<br\s*/?>", " ", value, flags=re.IGNORECASE)
    value = re.sub(r"\s+", " ", htmllib.unescape(re.sub(r"<[^>]+>", " ", value))).strip()
    if value.endswith("...") and " " in value:  # a site's own mid-word truncation
        value = value[:-3].rsplit(" ", 1)[0].rstrip(" ,;:.-—") + "…"
    return _cut(value, limit)


def _cut(value: str, limit: int) -> str:
    """Shorten at a word boundary, marking the cut with an ellipsis."""
    if len(value) <= limit:
        return value
    head = value[:limit]
    if value[limit] != " " and " " in head:
        head = head.rsplit(" ", 1)[0]
    return head.rstrip(" ,;:.-—") + "…"


def _n(value, unit: str) -> str:
    """A count with thousands separators and its unit, e.g. '3,865,593 ratings'."""
    digits = re.sub(r"[^\d]", "", str(value or ""))
    return f"{int(digits):,} {unit}" if digits else ""


def _tokens(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", text.lower())


def _matches(query: str, title: str) -> bool:
    """Does a result's title name what was asked for? Model numbers must appear; at least half of the
    other query words must fuzzy-match a title word (a trailing city name may be missing)."""
    words, compact = _tokens(title), "".join(_tokens(title))
    wanted = _tokens(query)
    for token in wanted:
        if any(c.isdigit() for c in token) and not re.fullmatch(r"(19|20)\d\d", token) and token not in compact:
            return False
    named = [t for t in wanted if not any(c.isdigit() for c in t)]
    hits = [t for t in named if any(fuzz.ratio(t, w) >= 85 for w in words)]
    return not named or (bool(hits) and len(hits) * 2 >= len(named))


def _rating_str(value) -> str:
    """A rating as a plain number string ('3.5'), '' when it is not a number."""
    try:
        return f"{float(str(value).strip()):g}"
    except (TypeError, ValueError):
        return ""


def _plain_int(value) -> int:
    """A count as a plain integer: '1,494 reviews' -> 1494, '1700+' -> 1700, anything else -> 0."""
    digits = re.sub(r"[^\d]", "", str(value or "").split("(")[-1])
    return int(digits) if digits else 0


def _about(parts: list) -> str:
    """'Internet · Bangalore · 5,532 employees · nobroker.in', unknown facts dropped."""
    return " · ".join(_clean(str(x), 60) for x in parts if x)


def _subratings(pairs: list) -> str:
    """'work-life 2.8 · culture 2.8', in the source's own order, unknown ratings dropped."""
    parts = []
    for label, value in pairs:
        rating = _rating_str(value)
        if rating:
            parts.append(f"{label} {rating}")
    return " · ".join(parts[:12])


def _breakdown(items: list, cap: int = 12) -> str:
    """'Bengaluru 2.9 (1706) · Mumbai 3 (177)' from (name, rating, count) tuples, largest counts first,
    any item without both a rating and a count dropped."""
    rows = []
    for name, rating, count in items:
        value, n = _rating_str(rating), _plain_int(count)
        if value and n and name:
            rows.append((n, f"{_clean(name, 60)} {value} ({n})"))
    return " · ".join(text for _, text in sorted(rows, key=lambda x: -x[0])[:cap])


def _next_flight(page: str) -> str:
    """A Next.js App Router page's flight payload (its embedded React Server Component JSON)."""
    out = []
    for chunk in re.findall(r'self\.__next_f\.push\(\[1,\s*"((?:[^"\\]|\\.)*)"\]\)', page):
        try:
            out.append(json.loads(f'"{chunk}"'))
        except (ValueError, json.JSONDecodeError):
            pass
    return "".join(out)


def _review(text: str, stars=None, label: str = "", scale: int = 5) -> dict:
    if not label:
        label = _sentiment(stars, scale)
    review = {"label": label, "text": _clean(text)}
    if flag := genuine.review_flag(review["text"]):
        review["flag"] = flag  # shown next to the review; the review is kept
    return review


def _result(source: str, title: str, url: str, rating="", count="", info="", reviews=None, *, extras=None) -> dict:
    reviews = (reviews or [])[:4]
    rating = re.sub(r"^(\d+\.\d{3,})", lambda m: f"{float(m.group(1)):.2f}", str(rating or ""))  # API floats
    result = {"source": source, "title": _clean(title, 180), "url": url, "rating": rating,
              "count": str(count or ""), "info": _clean(info, 500), "reviews": reviews,
              "extras": [(label, text) for label, text in (extras or []) if text]}
    if suspicion := genuine.review_set_flag(reviews):
        result["suspicion"] = suspicion
    return result


async def _render(url: str, js: str = "", scrolls: int = 0, tries: int = 3):
    """Render a page in the agent Chrome. The tab can die under us (another caller took it over,
    or the site closed it), so a dead tab is retried with a fresh one."""
    for attempt in range(tries):
        try:
            async with _chrome_lock:  # simultaneous CDP targets can abort one another's navigation
                return await chrome.render(url, timeout=50, retry_hint="call reviews again", settle=4,
                                           js=js, scrolls=scrolls)
        except Exception as e:  # a closed target is worth one more try
            if attempt + 1 == tries or not any(x in str(e) for x in _RETRYABLE):
                raise
            await asyncio.sleep(2 + attempt)


async def _page(url: str):
    try:
        r = await http(url, timeout=25, headers={"User-Agent": _UA})
        final, page, text = str(r.url), r.text, _clean(r.text, 100000)
    except Exception:  # noqa: BLE001 - anonymous HTTP blocked: Chrome is the fallback
        return await _render(url)
    if any(x in page for x in ("awsWafCookieDomainList", "challenge-container", "Robot Check",
                               "Enter the characters you see below")):
        return await _render(url)
    return final, page, text


def _json_scripts(page: str, script_id: str = "", ld: bool = False) -> list:
    if script_id:
        found = re.findall(rf"<script[^>]*id=[\"']{re.escape(script_id)}[\"'][^>]*>(.*?)</script>", page, re.DOTALL)
    elif ld:
        found = re.findall(r"<script[^>]+type=[\"']application/ld\+json[\"'][^>]*>(.*?)</script>", page, re.DOTALL)
    else:
        found = []
    out = []
    for raw in found:
        try:
            raw = raw.replace("/* <![CDATA[ */", "").replace("/* ]]> */", "")
            out.append(json.loads(raw))
        except (ValueError, json.JSONDecodeError):
            pass
    return out


def _first(value, default=""):
    return value[0] if isinstance(value, list) and value else value if not isinstance(value, list) else default


def _walk(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _walk(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk(child)


def _schema(page: str, wanted: str = "") -> dict:
    for script in _json_scripts(page, ld=True):
        for node in _walk(script):
            kind = node.get("@type", "")
            kinds = kind if isinstance(kind, list) else [kind]
            if wanted in kinds:
                return node
    return {}


def _schema_reviews(node: dict, limit: int = 4) -> list[dict]:
    out = []
    for r in node.get("review", []) if isinstance(node.get("review"), list) else []:
        rating = (r.get("reviewRating") or {}).get("ratingValue")
        body = r.get("reviewBody") or r.get("description") or ""
        if body:
            out.append(_review(body, rating))
        if len(out) >= limit:
            break
    return out


def _sentiment(stars, scale: int = 5) -> str:
    """positive/mixed/negative from the reviewer's own star rating, e.g. 'positive (4/5)'; 'review' without one."""
    try:
        value = float(stars)
    except (TypeError, ValueError):
        return "review"
    mood = "positive" if value >= 0.8 * scale else "negative" if value <= 0.4 * scale else "mixed"
    return f"{mood} ({value:g}/{scale})"


def _amazon_reviews(page: str, wanted: str, limit: int) -> list[dict]:
    out = []
    for card in page.split('data-hook="review"')[1:]:
        body = (re.search(r'data-hook="review-body"[^>]*>(.*?)</div>', card, re.DOTALL)
                or re.search(r'data-hook="reviewRichContentContainer"[^>]*>(.*?)</div></div>', card, re.DOTALL)
                or re.search(r'data-hook="reviewText"[^>]*>(.*?)</div>', card, re.DOTALL))
        title = (re.search(r'data-hook="review-title"[^>]*>(.*?)</a>', card, re.DOTALL)
                 or re.search(r'data-hook="reviewTitle"[^>]*>(.*?)</h5>', card, re.DOTALL))
        stars = re.search(r'([\d.]+) out of 5 stars', card)
        if body:
            label = wanted or _sentiment(stars.group(1) if stars else None)
            text = (_clean(title.group(1)) + " — " if title else "") + _clean(body.group(1), 250)
            out.append({"label": label, "text": _cut(text, 320)})
        if len(out) >= limit:
            break
    return out


def _amazon_price(page: str, domain: str) -> str:
    """The main price as '₹47,897.20' / '$165.99', from the symbol, whole and fraction spans."""
    # only the buy box counts: carousels further down carry other products' prices
    starts = [page.find(x) for x in ('id="corePrice_feature_div"', 'id="corePriceDisplay_desktop_feature_div"',
                                     'id="apex_desktop"', 'id="corePrice_desktop"')]
    start = min((x for x in starts if x >= 0), default=-1)
    block = page[start:start + 1500] if start >= 0 else ""
    symbol = re.search(r'a-price-symbol">([^<]*)<', block)
    whole = re.search(r'a-price-whole">([^<]*)<', block)
    fraction = re.search(r'a-price-fraction">([^<]*)<', block)
    if not (symbol and whole):
        offscreen = re.search(r'class="a-offscreen">([^<]+)</span>', block)
        return _clean(offscreen.group(1)) if offscreen else ""
    sign = {"INR": "₹", "Rs.": "₹"}.get(symbol.group(1).strip(), symbol.group(1).strip())
    amount = re.sub(r"[^\d,]", "", whole.group(1)) + ("." + re.sub(r"\D", "", fraction.group(1)) if fraction else "")
    note = " (amazon.com is pricing in INR for our India location)" if sign == "₹" and domain == "amazon.com" else ""
    return f"{sign}{amount}{note}"


async def _amazon(query: str, limit: int, domain: str) -> list[dict]:
    base = f"https://www.{domain}"
    _, search, _ = await _page(f"{base}/s?k={quote(query)}")
    cards = search.split('data-component-type="s-search-result"')[1:]
    words = set(re.findall(r"[a-z0-9]+", query.lower()))
    ranked = []
    for card in cards:
        found = re.search(r'data-asin="([A-Z0-9]{10})"', card)
        title = _clean(" ".join(re.findall(r"<h2[^>]*>(.*?)</h2>", card, re.DOTALL)[:2]))  # brand + name
        if found and _matches(query, title):
            score = sum(word in title.lower() for word in words) + (query.lower() in title.lower()) * 10
            ranked.append((score, found.group(1)))
    if not ranked:
        if cards:
            return []
        raise ValueError("no Amazon product match (possibly a bot check)")
    for _, asin in sorted(ranked, reverse=True)[:3]:  # the product page's own title has the last word
        url = f"{base}/dp/{asin}"
        _, product, _ = await _page(url)
        title = re.search(r'id="productTitle"[^>]*>(.*?)</span>', product, re.DOTALL)
        if not title:
            title = re.search(r'<meta[^>]+property="og:title"[^>]+content="([^"]+)', product)
        if title and _matches(query, _clean(title.group(1))):
            break
    else:
        return []
    rating = re.search(r'id="acrPopover"[^>]*title="([\d.]+) out of 5 stars"', product)
    count = re.search(r'id="acrCustomerReviewText"[^>]*>(.*?)</span>', product, re.DOTALL)
    price = _amazon_price(product, domain) or "no price shown for our India location"
    all_reviews = _amazon_reviews(product, "", 14)
    each = max(1, min(limit, 4) // 2)
    negative = [x for x in all_reviews if x["label"].startswith("negative")]
    positive = [x for x in all_reviews if x["label"].startswith("positive")]
    reviews = negative[:each] + positive[:each]
    if not reviews:
        reviews = all_reviews[:limit]
    return [_result(f"amazon.{domain.split('.')[-1]}", _clean(title.group(1)) if title else query, url,
                    f"{rating.group(1)}/5" if rating else "", _n(count.group(1), "ratings") if count else "",
                    price, reviews)]


async def amazon_in(query: str, limit: int) -> list[dict]:
    return await _amazon(query, limit, "amazon.in")


async def amazon_com(query: str, limit: int) -> list[dict]:
    return await _amazon(query, limit, "amazon.com")


def _flipkart_reviews(page: str, limit: int) -> list[dict]:
    out = []
    for card in re.split(r'data-item-key="\d+-REVIEWS"', page)[1:]:
        card = card.split('data-item-key="', 1)[0]
        values = [_clean(x) for x in re.findall(r"<div[^>]*>([^<>]+)</div>", card)]
        stars = next((x for x in values if re.fullmatch(r"[1-5]\.0", x)), None)
        if not stars:
            continue
        i = values.index(stars)
        title = values[i + 2] if len(values) > i + 2 else ""
        body = next((x for x in values[i + 3:] if not x.startswith(("Review for:", "Helpful", "Verified"))), "")
        if body:
            out.append(_review(f"{title} — {body}", stars))
        if len(out) >= limit:
            break
    return out


async def flipkart(query: str, limit: int) -> list[dict]:
    _, search, _ = await _page(f"https://www.flipkart.com/search?q={quote(query)}")
    links = re.findall(r'href="([^"]+/p/[^"]+)"', search)
    if not links:
        raise ValueError("no Flipkart product match")
    parsed = urlparse(urljoin("https://www.flipkart.com", htmllib.unescape(links[0])))
    pid = parse_qs(parsed.query).get("pid", [""])[0]
    product_url = f"https://www.flipkart.com{parsed.path}" + (f"?pid={pid}" if pid else "")
    review_base = urljoin(product_url, parsed.path.replace("/p/", "/product-reviews/")) + f"?pid={pid}"
    product, negative, positive = await asyncio.gather(
        _page(product_url), _page(review_base + "&sortOrder=NEGATIVE_FIRST"),
        _page(review_base + "&sortOrder=POSITIVE_FIRST"))
    node = _schema(product[1], "Product")
    agg, offers = node.get("aggregateRating") or {}, node.get("offers") or {}
    each = max(1, min(limit, 4) // 2)
    reviews = _flipkart_reviews(negative[1], each) + _flipkart_reviews(positive[1], each)
    price = f"₹{float(offers['price']):,.0f}" if offers.get("price") and offers.get("priceCurrency") == "INR" else ""
    count = " · ".join(x for x in (_n(agg.get("ratingCount"), "ratings"), _n(agg.get("reviewCount"), "reviews")) if x)
    return [_result("flipkart", node.get("name") or query, product_url,
                    f"{agg.get('ratingValue', '')}/5" if agg else "", count, price, reviews)]


async def openstreetmap(query: str, limit: int) -> list[dict]:
    text = await datasets.places(query)
    title, _, info = text.partition("\n")
    return [_result("openstreetmap", title, next((x for x in text.splitlines() if x.startswith("http")), ""),
                    info=info)]


async def _google_places_api(query: str, limit: int, key: str) -> list[dict]:
    fields = ("places.displayName,places.formattedAddress,places.rating,places.userRatingCount,"
              "places.reviews,places.googleMapsUri")
    r = await http("https://places.googleapis.com/v1/places:searchText",
                   {"textQuery": query, "pageSize": 1},
                   headers={"X-Goog-Api-Key": key, "X-Goog-FieldMask": fields})
    places = r.json().get("places", [])
    if not places:
        return []
    p = places[0]
    reviews = [_review((x.get("text") or {}).get("text", ""), x.get("rating"))
               for x in p.get("reviews", [])[:limit]]
    return [_result("google_places", (p.get("displayName") or {}).get("text", query),
                    p.get("googleMapsUri", ""), f"{p.get('rating', '')}/5", _n(p.get("userRatingCount"), "reviews"),
                    p.get("formattedAddress", ""), reviews)]


_MAPS_JS = """() => JSON.stringify({title: document.querySelector('h1')?.innerText || '',
 rating: document.querySelector('.F7nice')?.innerText || '', url: location.href,
 reviews: [...document.querySelectorAll('div.jftiEf')].map(c => ({
   text: c.querySelector('.wiI7pd')?.innerText || '',
   stars: c.querySelector('[role=img]')?.getAttribute('aria-label') || ''})).filter(x => x.text)})"""


async def _session(url: str, js: str, tries: int = 3):
    """Run js in a tab of the agent Chrome, retrying when the tab dies under us."""
    for attempt in range(tries):
        try:
            async with _chrome_lock, chrome.session(url, "call reviews again", settle=5, timeout=50) as page:
                return json.loads(await page.evaluate(js))
        except Exception as e:  # a closed target is worth one more try
            if attempt + 1 == tries or not any(x in str(e) for x in _RETRYABLE):
                raise
            await asyncio.sleep(2 + attempt)


async def google_maps(query: str, limit: int) -> list[dict]:
    # The key is billed (Text Search with reviews = an Enterprise + Atmosphere SKU, ~1,000 free calls a month);
    # count every call and use the agent Chrome once this month's cap is spent.
    key = os.environ.get("GOOGLE_PLACES_API_KEY")
    cap = int(os.environ.get("GOOGLE_PLACES_MONTHLY_CAP", "200"))
    if key and quota.used_this_month("google_places") < cap:
        quota.record("google_places")
        return await _google_places_api(query, limit, key)
    url = f"https://www.google.com/maps/search/{quote(query)}"
    data = await _session(url, _MAPS_JS)
    rating = re.search(r"[\d.]+", data.get("rating", ""))
    count = re.search(r"\([\d,]+\)", data.get("rating", ""))
    reviews = [_review(x["text"], re.search(r"[\d.]+", x["stars"]).group(0)
                       if re.search(r"[\d.]+", x["stars"]) else None) for x in data["reviews"][:limit]]
    return [_result("google_maps", data["title"] or query, data["url"], rating.group(0) if rating else "",
                    _n(count.group(0), "reviews") if count else "", "via agent Chrome", reviews)]


def _links(page: str, pattern: str, base: str) -> list[str]:
    out = []
    for link in re.findall(rf'href="({pattern})"', page):
        link = urljoin(base, htmllib.unescape(link))
        if link not in out:
            out.append(link)
    return out


async def _indexed_url(query: str, domain: str, pattern: str) -> str:
    hits = await providers.search_searxng(f"site:{domain} {query}", 8, dict(os.environ), 20)
    return next((x["url"] for x in hits if re.search(pattern, x["url"])), "")


def _tripadvisor_reviews(page: str, limit: int) -> list[dict]:
    out = []
    for match in re.finditer(r'data-test-target="review-body"[^>]*>(.*?)(?:Read more|</div>)', page, re.DOTALL):
        nearby = page[max(0, match.start() - 4000):match.start()]
        bubbles = re.findall(r"bubble_(\d)0|([\d.]) of 5 bubbles", nearby)
        stars = next((a or b for a, b in reversed(bubbles)), None)
        out.append(_review(match.group(1), stars))
        if len(out) >= limit:
            break
    return out


async def tripadvisor(query: str, limit: int) -> list[dict]:
    """A place on Tripadvisor: its rating and a few review excerpts. Plain HTTP is refused (403),
    so the agent Chrome reads the page."""
    _, search, _ = await _page(f"https://www.tripadvisor.com/Search?q={quote(query)}")
    links = _links(search, r'[^" ]*(?:Restaurant|Attraction)_Review-[^" ]+', "https://www.tripadvisor.com")
    if not links:
        found = await _indexed_url(query, "tripadvisor.com", r"(?:Restaurant|Attraction)_Review-")
        links = [found] if found else []
    if not links:
        return []
    _, page, _ = await _render(links[0])  # one render: the page's scripts fill in the review cards
    node = (_schema(page, "FoodEstablishment") or _schema(page, "Restaurant")
            or _schema(page, "TouristAttraction") or _schema(page, "Attraction"))
    title = re.search(r"<title>(.*?)(?: - Tripadvisor| Reviews)", page, re.DOTALL)
    agg = node.get("aggregateRating") or {}
    reviews = _schema_reviews(node, limit) or _tripadvisor_reviews(page, limit)
    if not reviews:  # the cards load as the page scrolls: give it one more pass
        _, page, _ = await _render(links[0], scrolls=2)
        reviews = _tripadvisor_reviews(page, limit)
    return [_result("tripadvisor", node.get("name") or (_clean(title.group(1)) if title else query), links[0],
                    agg.get("ratingValue", ""), _n(agg.get("reviewCount") or agg.get("ratingCount"), "reviews"),
                    node.get("description") or ", ".join(node.get("servesCuisine") or []), reviews)]


async def _yelp_api(query: str, limit: int, key: str) -> list[dict]:
    headers = {"Authorization": f"Bearer {key}"}
    words = query.rsplit(" ", 1)
    term, location = words if len(words) == 2 else (query, "")
    data = (await http("https://api.yelp.com/v3/businesses/search?term=" + quote(term)
                       + "&limit=1" + ("&location=" + quote(location) if location else ""),
                       headers=headers)).json()
    if not data.get("businesses"):
        return []
    b = data["businesses"][0]
    reviews = (await http(f"https://api.yelp.com/v3/businesses/{b['id']}/reviews?limit=3",
                          headers=headers)).json().get("reviews", [])
    return [_result("yelp", b["name"], b["url"], f"{b.get('rating', '')}/5", _n(b.get("review_count"), "reviews"),
                    b.get("location", {}).get("display_address", []),
                    [_review(x.get("text", ""), x.get("rating")) for x in reviews[:limit]])]


async def yelp(query: str, limit: int) -> list[dict]:
    if key := os.environ.get("YELP_API_KEY"):
        return await _yelp_api(query, limit, key)
    words = query.rsplit(" ", 1)
    term, location = words if len(words) == 2 else (query, "")
    search_url = "https://www.yelp.com/search?find_desc=" + quote(term)
    if location:
        search_url += "&find_loc=" + quote(location)
    _, search, _ = await _page(search_url)
    links = _links(search, r'/biz/[^" ?]+', "https://www.yelp.com")
    if not links:
        found = await _indexed_url(query, "yelp.com", r"/biz/")
        links = [found] if found else []
    if not links:
        return []
    _, page, _ = await _page(links[0])
    node = _schema(page, "LocalBusiness") or _schema(page, "Restaurant")
    agg = node.get("aggregateRating") or {}
    reviews = _schema_reviews(node, limit)
    if not reviews:
        for raw in re.findall(r'class="comment_[^"]*"[^>]*>(.*?)</p>', page, re.DOTALL)[:limit]:
            reviews.append(_review(raw))
    return [_result("yelp", node.get("name") or query, links[0], agg.get("ratingValue", ""),
                    _n(agg.get("reviewCount") or agg.get("ratingCount"), "reviews"), node.get("description", ""), reviews)]


async def imdb_reviews(query: str, limit: int) -> list[dict]:
    slug = re.sub(r"\s+", "_", query.strip().lower())
    first = quote(slug[0] if slug else "a")
    data = (await http(f"https://v2.sg.media-imdb.com/suggestion/{first}/{quote(slug)}.json")).json()
    hit = next((x for x in data.get("d", []) if x.get("id", "").startswith("tt")), None)
    if not hit:
        return []
    url = f"https://www.imdb.com/title/{hit['id']}/reviews/"
    _, page, _ = await _page(url)
    reviews = []
    for body in re.findall(r'<div class="ipc-html-content-inner-div"[^>]*>(.*?)</div>', page, re.DOTALL):
        nearby = page[max(0, page.find(body, 1) - 5000):page.find(body, 1)]
        stars = re.findall(r'ipc-rating-star--rating">(\d+)</span>', nearby)
        title = re.findall(r'<h4 class="ipc-title__text">(.*?)<svg', nearby, re.DOTALL)
        reviews.append(_review((_clean(title[-1]) + " — " if title else "") + _clean(body, 250),
                               stars[-1] if stars else None, scale=10))
        if len(reviews) >= limit:
            break
    info = " · ".join(str(x) for x in (hit.get("y", ""), hit.get("qid", ""), hit.get("s", "")) if x)
    return [_result("imdb", hit.get("l", query), url, info=info, reviews=reviews)]


async def _rt_quotes(url: str, ems_id: str, kind: str, limit: int) -> list[dict]:
    try:
        data = (await http(f"https://www.rottentomatoes.com/napi/rtcf/v1/movies/{ems_id}/reviews?type={kind}")).json()
    except Exception:  # noqa: BLE001 - scores and consensus on the main page are still useful
        return []
    out = []
    for x in data.get("reviews", [])[:limit]:
        text = x.get("quote") or x.get("review") or x.get("reviewText") or ""
        if text:
            out.append(_review(text, x.get("score"), f"{kind} " + _sentiment(x.get("score"))))
    return out


async def rotten_tomatoes(query: str, limit: int) -> list[dict]:
    _, search, _ = await _page(f"https://www.rottentomatoes.com/search?search={quote(query)}")
    links = _links(search, r'https://www\.rottentomatoes\.com/(?:m|tv)/[^"?]+', "https://www.rottentomatoes.com")
    if not links:
        raise ValueError("no Rotten Tomatoes title match")
    url = links[0]
    _, page, _ = await _page(url)
    node = _schema(page, "Movie") or _schema(page, "TVSeries")
    score = (_json_scripts(page, "media-scorecard-json") or [{}])[0]
    critics, audience = score.get("criticsScore") or {}, score.get("audienceScore") or {}
    consensus = re.search(r'<div id="critics-consensus".*?<p>(.*?)</p>', page, re.DOTALL)
    rating = f"Tomatometer {critics.get('scorePercent', '?')} · Popcornmeter {audience.get('scorePercent', '?')}"
    count = f"{critics.get('ratingCount', '?')} critic ratings · {audience.get('bandedRatingCount', '')}"
    ems = re.search(r'"emsId":"([^"]+)', page)
    each = max(1, min(limit, 4) // 2)
    quotes = []
    if ems:
        both = await asyncio.gather(_rt_quotes(url, ems.group(1), "critic", each),
                                    _rt_quotes(url, ems.group(1), "audience", each))
        quotes = both[0] + both[1]
    info = _clean(consensus.group(1)) if consensus else node.get("description", "")
    return [_result("rotten_tomatoes", node.get("name") or query, url, rating, count, info, quotes)]


async def letterboxd(query: str, limit: int) -> list[dict]:
    _, search, _ = await _page(f"https://letterboxd.com/s/search/{quote(query)}/")
    links = _links(search, r'/film/[^" ]+/', "https://letterboxd.com")
    if not links:
        raise ValueError("no Letterboxd film match")
    url = links[0]
    _, page, _ = await _page(url)
    node = _schema(page, "Movie")
    agg = node.get("aggregateRating") or {}
    reviews = []
    for card in page.split('<article class="production-viewing -viewing')[1:]:
        body = re.search(r'<div class="body-text[^>]*>(.*?)</div>', card, re.DOTALL)
        stars = re.search(r'class="glyph -rating"[^>]*aria-label="([^"]+)', card)
        if body:
            n = (stars.group(1).count("★") + stars.group(1).count("½") * 0.5) if stars else None
            reviews.append(_review(body.group(1), n))
        if len(reviews) >= limit:
            break
    return [_result("letterboxd", node.get("name") or query, url,
                    f"{agg.get('ratingValue', '')}/5" if agg else "",
                    " · ".join(x for x in (_n(agg.get("ratingCount"), "ratings"), _n(agg.get("reviewCount"), "reviews")) if x),
                    node.get("description", ""), reviews)]


async def _goodreads_book(query: str) -> dict:
    """The first book of a Goodreads search, read from the search page. Goodreads' search redirects
    in a loop for plain HTTP clients, so the agent Chrome reads it."""
    _, page, _ = await _page(f"https://www.goodreads.com/search?q={quote(query)}")
    for card in page.split('data-testid="book-item-content">')[1:]:
        title = re.search(r'data-testid="book-item-title"><a href="([^"]+)">(.*?)</a>', card)
        if not title:
            continue
        rating = re.search(r'aria-label="Rating ([\d.]+) out of 5"', card)
        count = re.search(r'data-testid="book-item-ratings-count">(.*?)</span>', card, re.DOTALL)
        return {"title": _clean(title.group(2)),
                "url": title.group(1) if title.group(1).startswith("http") else "https://www.goodreads.com" + title.group(1),
                "info": " · ".join(x for x in (f"rating {rating.group(1)}" if rating else "",
                                               _clean(count.group(1)) if count else "") if x)}
    return {}


async def goodreads_reviews(query: str, limit: int) -> list[dict]:
    found = []
    try:
        found = await media.goodreads(query, 1)
    except Exception:  # noqa: BLE001 - Goodreads' search page refuses plain HTTP clients
        found = []
    book = found[0] if found else await _goodreads_book(query)
    if not book:
        return []
    _, page, _ = await _page(book["url"])
    node = _schema(page, "Book")
    agg = node.get("aggregateRating") or {}
    if not agg:
        rating = re.search(r'RatingStatistics__rating[^>]*>([\d.]+)<', page)
        count = re.search(r'data-testid="ratingsCount"[^>]*>(.*?)</span>', page, re.DOTALL)
        agg = {"ratingValue": rating.group(1) if rating else "", "ratingCount": _clean(count.group(1)) if count else ""}
    reviews = []
    for card in page.split('<article class="ReviewCard"')[1:]:
        body = re.search(r'data-testid="contentContainer"[^>]*>(.*?)</section>', card, re.DOTALL)
        stars = re.search(r'aria-label="Rating (\d) out of 5"', card)
        if body:
            reviews.append(_review(body.group(1), stars.group(1) if stars else None))
        if len(reviews) >= limit:
            break
    return [_result("goodreads", book["title"], book["url"],
                    f"{agg.get('ratingValue', '')}/5" if agg else "", _n(agg.get("ratingCount"), "ratings"),
                    book.get("info", ""), reviews)]


async def _steam_api(appid: str, review_type: int, count: int = 20) -> dict:
    params = {"appid": int(appid), "filter": 0, "languages": ["english"], "purchase_type": 1,
              "review_type": review_type, "num_per_page": count}
    url = "https://api.steampowered.com/IUserReviewsService/GetAppReviews/v1/?input_json=" + quote(json.dumps(params))
    return (await http(url)).json().get("response", {})


async def steam_reviews(query: str, limit: int) -> list[dict]:
    found = await media.steam(query, 1)
    if not found:
        return []
    game = found[0]
    appid = re.search(r"/app/(\d+)", game["url"])
    if not appid:
        raise ValueError("Steam result has no app id")
    summary, positive, negative = await asyncio.gather(*(_steam_api(appid.group(1), kind, 20)
                                                         for kind in (0, 1, 2)))
    stats = summary.get("query_summary") or {}
    each = max(1, min(limit, 4) // 2)
    reviews = []
    for data, label, n in ((negative, "negative", each), (positive, "positive", each)):
        rows = sorted(data.get("reviews", []), key=lambda x: -x.get("votes_up", 0))
        reviews += [{"label": label, "text": _clean(x.get("review", ""))} for x in rows[:n]]
    rating = f"{stats.get('review_score_desc', '')} · {stats.get('review_score', '')}/10"
    count = f"{stats.get('total_reviews', 0):,} reviews · {stats.get('total_positive', 0):,} positive"
    return [_result("steam", game["title"], game["url"], rating.strip(" ·"), count, game.get("info", ""), reviews)]


async def app_store(query: str, limit: int) -> list[dict]:
    search = (await http("https://itunes.apple.com/search?term=" + quote(query)
                         + "&entity=software&country=us&limit=1")).json()
    if not search.get("results"):
        return []
    app = search["results"][0]
    appid = app["trackId"]
    feed = (await http(f"https://itunes.apple.com/us/rss/customerreviews/id={appid}/sortby=mostrecent/json")).json()
    entries = feed.get("feed", {}).get("entry", [])
    reviews = []
    for x in entries:
        if "im:rating" not in x:
            continue
        stars = x["im:rating"].get("label")
        text = f"{x.get('title', {}).get('label', '')} — {x.get('content', {}).get('label', '')}"
        reviews.append(_review(text, stars))
        if len(reviews) >= limit:
            break
    return [_result("apple_app_store", app.get("trackName", query), app.get("trackViewUrl", ""),
                    f"{app.get('averageUserRating', '')}/5", _n(app.get("userRatingCount"), "ratings"),
                    f"{app.get('sellerName', '')} · {app.get('primaryGenreName', '')}", reviews)]


async def google_play(query: str, limit: int) -> list[dict]:
    _, search, _ = await _page(f"https://play.google.com/store/search?q={quote(query)}&c=apps&hl=en&gl=US")
    ids = re.findall(r'href="(/store/apps/details\?id=[^"&]+)', search)
    if not ids:
        raise ValueError("no Google Play app match")
    url = urljoin("https://play.google.com", ids[0]) + "&hl=en&gl=US"
    _, page, _ = await _page(url)
    node = _schema(page, "SoftwareApplication")
    agg = node.get("aggregateRating") or {}
    reviews = []
    for match in re.finditer(r'<div class="h3YV2d">(.*?)</div>', page, re.DOTALL):
        nearby = page[max(0, match.start() - 5000):match.start()]
        stars = re.findall(r'aria-label="Rated (\d) stars? out of five stars"', nearby)
        reviews.append(_review(match.group(1), stars[-1] if stars else None))
        if len(reviews) >= limit:
            break
    return [_result("google_play", node.get("name") or query, url, f"{agg['ratingValue']}/5" if agg.get("ratingValue") else "",
                    _n(agg.get("ratingCount"), "ratings"), node.get("description", ""), reviews)]


_GLASSDOOR_JS = """() => JSON.stringify({
  reviews: [...document.querySelectorAll('[data-test=review-detail]')].map(c => ({
    title: c.querySelector('h2, h3')?.innerText || '', who: c.querySelector('[data-test=review-identity-row]')?.innerText || '',
    rating: c.querySelector('[data-test=review-rating-label]')?.innerText || '',
    pros: c.querySelector('[data-test=review-text-PROS]')?.innerText || '',
    cons: c.querySelector('[data-test=review-text-CONS]')?.innerText || ''})),
  categories: [...document.querySelectorAll('[data-test="summary-category-ratings"] a[href*="searchCategory"]')].map(a => {
    const value = a.querySelector('p')?.textContent?.trim() || '';
    return [a.textContent.replace(value, '').replace(/\\s+/g, ' ').trim(), value]; }),
  trend: (() => { const t = document.querySelector('[data-test="review-rating-trend"]');
    return t ? { subtitle: t.querySelector('[data-test="review-trend-subtitle"]')?.innerText || '',
      dots: [...t.querySelectorAll('[data-test^="review-trend-dot"]')].map(d => d.getAttribute('aria-label') || '') } : null; })()})"""


def glassdoor_employer(query: str, page: str) -> tuple | None:
    """(name, employer id) of the company on a Glassdoor search page closest to query (an exact name
    wins over fuzzy hits like 'X Colombia' when both pass the name check)."""
    best = None
    for slug, eid in re.findall(r"/Overview/Working-at-([^\"/]+)-EI_IE(\d+)\.", page):
        name = slug.replace("-", " ")
        if not _matches(query, name):
            continue
        score = (name.lower() == query.lower(), fuzz.ratio(query.lower(), name.lower()))
        if best is None or score > best[0]:
            best = (score, name, eid)
    return (best[1], best[2]) if best else None


async def glassdoor_search(query: str) -> str:
    """Glassdoor's company search page (HTML), its bot check passed once when it shows one."""
    search = "https://www.glassdoor.com/Search/results.htm?keyword=" + quote(query)
    _, page, text = await _render(search)
    if "Humans only" in text[:300]:  # its bot check, shown to datacenter addresses: passed once in the Chrome, then again
        import solver
        if await solver.solve(search):
            _, page, text = await _render(search)
        if "Humans only" in text[:300]:
            raise ValueError("Glassdoor showed its 'Humans only' bot check and it didn't clear (it blocks datacenter "
                             "addresses); the AmbitionBox result covers Indian employers, or try from the Mac server")
    if re.search(r"sign in (?:to|now)|log in to (?:view|continue)", text, re.IGNORECASE) and len(text) < 5000:
        raise chrome.LoginRequired(
            "Not logged in to glassdoor.com. A tab is open at its login page in the agent Chrome: ask the "
            "user to log in there, then call again.")
    return page


def _glassdoor_rating(html: str) -> tuple:
    """(rating, count) regex matches from the page's EmployerAggregateRating schema."""
    rating = re.search(r'"ratingValue"\s*:\s*"?([\d.]+)', html)
    count = re.search(r'"ratingCount"\s*:\s*"?(\d+)', html)
    return rating, count


async def glassdoor(query: str, limit: int) -> list[dict]:
    page = await glassdoor_search(query)
    found = glassdoor_employer(query, page)
    if not found:
        return []
    name, eid = found
    slug = name.replace(" ", "-")
    url = f"https://www.glassdoor.co.in/Reviews/{slug}-Reviews-E{eid}.htm"
    # the review page shows a short "Humans only" check first; a longer settle lets Chrome pass it
    async with _chrome_lock, chrome.session(url, "call reviews again", settle=9, timeout=50) as tab:
        data = json.loads(await tab.evaluate(_GLASSDOOR_JS))
        html = await tab.content()
        body = await tab.evaluate("document.body.innerText")
    if "Humans only" in body[:300]:
        raise ValueError("Glassdoor bot check did not clear; try again later")
    rating, count = _glassdoor_rating(html)
    reviews = []
    for x in (data.get("reviews") or [])[:limit]:
        pros, cons = (re.sub(r"^(Pros|Cons)\s*", "", x[k]).strip() for k in ("pros", "cons"))
        stars = re.search(r"[\d.]+", x["rating"])
        reviews.append(_review(f"{x['title']} — Pros: {_cut(pros, 150)} Cons: {_cut(cons, 150)}", stars.group(0)
                               if stars else None))
    return [_result("glassdoor", name, url, f"{rating.group(1)}/5" if rating else "",
                    _n(count.group(1), "ratings") if count else "", "via agent Chrome", reviews,
                    extras=_glassdoor_extras(html, data))]


_GLASSDOOR_CATEGORIES = (("Work/Life balance", "work-life"), ("Culture and values", "culture"),
                         ("Compensation and benefits", "salary"), ("Career opportunities", "growth"),
                         ("Senior management", "management"), ("Diversity and inclusion", "diversity"))


def _glassdoor_extras(html: str, data: dict) -> list:
    """The about/sub-ratings/by-location/by-role/recent lines of a Glassdoor reviews page. Job-title and
    location breakdowns are read from the FAQ schema, which currently carries counts but no per-item
    ratings, so those lines stay empty until Glassdoor adds ratings to them."""
    extras = []
    site = re.search(r'"sameAs"\s*:\s*"(http[^"]+)', html)
    industry = re.search(r"above similar ([A-Za-z][\w /&'-]{1,50}?) companies", html)
    about = _about([industry.group(1).strip() if industry else "",
                    re.sub(r"^https?://(www\.)?", "", site.group(1)).split("/")[0] if site else ""])
    if about:
        extras.append(("about", about))
    categories = dict(data.get("categories") or [])
    subs = _subratings([(label, categories.get(source)) for source, label in _GLASSDOOR_CATEGORIES])
    if subs:
        extras.append(("sub-ratings", subs))
    faq = next((s for s in _json_scripts(html, ld=True)
                if isinstance(s, dict) and s.get("@type") == "FAQPage"), {})
    jobs, locations = [], []
    for qa in faq.get("mainEntity") or []:
        if not isinstance(qa, dict):
            continue
        question, answer = qa.get("name", ""), str((qa.get("acceptedAnswer") or {}).get("text", ""))
        found = re.findall(r"([A-Za-z][\w /&'.,()-]{1,60}?)\s*\(\s*([\d,]+)\s*\)", answer)
        if "top reviewed jobs" in question:
            jobs = found
        elif "top reviewed" in question and "location" in question:
            locations = found
    lines = [("by location", _breakdown([(name_, "", count) for name_, count in locations])),
             ("by role", _breakdown([(name_, "", count) for name_, count in jobs])),
             ("recent", _glassdoor_recent(data.get("trend") or {}))]
    return extras + [(label, text) for label, text in lines if text]


def _glassdoor_recent(trend: dict) -> str:
    """'4.0 (6 months, 1494)': the average of the ratings-trend dots over their window."""
    values = [float(m.group(1)) for d in trend.get("dots") or [] if (m := re.search(r"([\d.]+)\s*out of 5", d))]
    count = _plain_int(trend.get("subtitle", ""))
    if values and count:
        return f"{sum(values) / len(values):.1f} ({len(values)} months, {count})"
    return ""


_AB_SUBRATINGS = (("work-life", "workLifeRating"), ("culture", "companyCultureRating"),
                  ("job security", "jobSecurityRating"), ("salary", "compensationBenefitsRating"),
                  ("growth", "careerGrowthRating"), ("satisfaction", "workSatisfactionRating"),
                  ("learning", "skillDevelopmentRating"))


async def _ab_page(url: str) -> str:
    """An AmbitionBox page's HTML: plain HTTP with a Chrome UA (its wall rejects our repo UA). Returns
    '' when the page does not exist; the agent Chrome reads it when the wall blocks us anyway."""
    try:
        r = await http(url, timeout=25, headers={"User-Agent": _BROWSER_UA})
    except Exception as e:  # noqa: BLE001 - a 404 is a real answer; a block or drop is not
        if "HTTP 404" in str(e):
            return ""
        _, page, _ = await _render(url)
        return page
    page = r.text or ""
    if any(x in page for x in ("awsWafCookieDomainList", "challenge-container", "Robot Check",
                               "Enter the characters you see below")):
        _, rendered, _ = await _render(url)
        return rendered
    return page


def _ab_props(page: str) -> dict:
    """pageProps of an AmbitionBox page's __NEXT_DATA__; {} for a 404 or a page without the JSON."""
    data = _json_scripts(page, "__NEXT_DATA__")
    if not data:
        return {}
    props = data[0].get("props", {}).get("pageProps", {})
    return props if props.get("companyHeaderData") else {}


def _ab_slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


async def _employer_name(query: str) -> str:
    """The canonical company name from AmbitionBox's suggest API (Naukri's taxonomy service), which
    knows how employers abbreviate their names ('NoBroker.com' -> 'NoBroker'). '' when it finds nothing.
    Other employer sources reuse it to resolve their slugs."""
    try:
        r = await http("https://taxonomy-suggest.naukri.com/suggest/abcommonsuggest?astext="
                       + quote(query) + "&appId=112&category=ab_company&limit=10",
                       timeout=12, headers={"Accept": "application/json", "User-Agent": _BROWSER_UA})
        for hit in (r.json().get("resultList", {}).get("merged") or []):
            name = _first(hit.get("name"), "")
            if name and _matches(query, name):
                return name
    except Exception:  # noqa: BLE001 - suggest is optional: the slug guessed from the query still works
        return ""
    return ""


def _ab_about(props: dict) -> list:
    """industry · HQ city · size · website, from the overview page when it was fetched, else the
    reviews page's header tags."""
    info = props.get("companyMetaInformation") or {}
    if info:
        hq = ((info.get("hq") or {}).get("cityState") or "").split(",")[0].strip()
        size = info.get("indianEmployeeCount") or info.get("indianEmployeeCountRange") or ""
        size = f"{int(size):,} employees" if str(size).isdigit() else f"{size} employees" if size else ""
        return [info.get("primaryIndustryName"), hq, size,
                (info.get("website") or "").replace("https://", "").replace("http://", "").rstrip("/")
                or info.get("websiteName")]
    industry = city = size = ""
    for tag in (props.get("companyHeaderData") or {}).get("infoTags") or []:
        name = tag.get("name", "")
        if tag.get("type") == "headquarters":
            city = name.split("-", 1)[-1].split(",")[0].strip()  # 'HQ - Bangalore,Karnataka, India'
        elif tag.get("type") == "indianEmployeeCount":
            size = name.split("(")[0].strip()  # '5k-10k Employees (India)'
        elif name and not tag.get("type"):
            industry = name  # the bare industry tag, e.g. 'Internet'
    return [industry, city, size]


def _ambitionbox_result(query: str, page: str, overview: str, limit: int, url: str) -> dict | None:
    """The ambitionbox result from the fetched reviews and overview pages; None when the reviews page
    is a 404 or otherwise unknown."""
    props = _ab_props(page)
    if not props:
        return None
    name = _first((props.get("companyHeaderData") or {}).get("companyName"), query) or query
    title = re.search(r"<title[^>]*>(.*?)</title>", page, re.DOTALL)
    clean_title = _clean(title.group(1)) if title else ""
    rating = re.search(r"Rated ([\d.]+)/5", clean_title)
    count = re.search(r"Reviews by ([^|]+) Employees", clean_title)
    description = re.search(r'<meta name="description" content="([^"]*)', page)
    likes = re.findall(r'data-testid="ReviewCard_\d+_Likes"[^>]*>Likes</h3><p[^>]*>(.*?)</p>', page, re.DOTALL)
    dislikes = re.findall(r'data-testid="ReviewCard_\d+_Dislikes"[^>]*>Dislikes</h3><p[^>]*>(.*?)</p>', page, re.DOTALL)
    if not likes and not dislikes:  # the review cards as JSON, when the SSR markup changed again
        rows = props.get("reviewsData") or props.get("latestReviewsData") or []
        likes = [r.get("likesText") or "" for r in rows]
        dislikes = [r.get("disLikesText") or "" for r in rows]
    each = max(1, min(limit, 4) // 2)
    reviews = [_review(x, label="positive") for x in likes[:each] if _clean(x)]
    reviews += [_review(x, label="negative") for x in dislikes[:each] if _clean(x)]
    overview_props = _ab_props(overview)
    ratings = props.get("ratingsData") or {}
    extras = [("about", _about(_ab_about(overview_props or props))),
              ("sub-ratings", _subratings([(label, ratings.get(key)) for label, key in _AB_SUBRATINGS])),
              ("by location", _breakdown([(o.get("name"), o.get("avgCompanyRating"), o.get("reviewsCount"))
                                          for o in overview_props.get("officeLocations") or []])),
              ("by role", _breakdown([(p.get("name"), p.get("rating"), p.get("count"))
                                      for p in props.get("topJobProfiles") or []]))]
    return _result("ambitionbox", name, url, rating.group(1) + "/5" if rating else "",
                   _n(count.group(1), "employee reviews").replace(" employee", ("+" if "+" in count.group(1) else "") + " employee") if count else "",
                   htmllib.unescape(description.group(1)) if description else "",
                   reviews, extras=extras)


async def ambitionbox(query: str, limit: int) -> list[dict]:
    canonical = await _employer_name(query)
    page, overview, slug = "", "", ""
    for candidate in dict.fromkeys([canonical, query]):  # canonical name first, then the raw query
        slug = _ab_slug(candidate or "")
        if not slug:
            continue
        page = await _ab_page(f"https://www.ambitionbox.com/reviews/{slug}-reviews")
        if _ab_props(page):
            overview = await _ab_page(f"https://www.ambitionbox.com/overview/{slug}-overview")
            break
    result = _ambitionbox_result(query, page, overview, limit,
                                 f"https://www.ambitionbox.com/reviews/{slug}-reviews")
    return [result] if result else []


_INDEED_SUBRATINGS = (("work-life", "workLifeBalance"), ("culture", "culture"),
                      ("job security", "jobSecurityAdvancement"), ("salary", "compensationBenefits"),
                      ("management", "management"))


def _indeed_result(query: str, data: dict, limit: int, url: str) -> dict | None:
    """The indeed result from a fetched comp-initialData payload; None when the employer is not the
    one asked for (a misspelled slug redirects to another employer)."""
    header = ((data.get("companyPageHeader") or {}).get("companyHeader")) or {}
    name = header.get("name") or ""
    if not name or not _matches(query, name):
        return None
    stats = (data.get("sidebarWidgets") or {}).get("companyPageStats") or {}
    overall = stats.get("overallCompanyRating") or {}
    rating = overall.get("rating") or header.get("rating")
    count = overall.get("totalReviewCount") or header.get("reviewCount")
    cats = stats.get("reviewCategories") or {}
    reviews = []
    for x in (data.get("reviewsList") or {}).get("items") or []:
        if len(reviews) >= limit:
            break
        pros, cons = x.get("pros"), x.get("cons")
        pros = pros.get("text") if isinstance(pros, dict) else pros
        cons = cons.get("text") if isinstance(cons, dict) else cons
        title = (x.get("title") or {}).get("text", "")
        reviews.append(_review(f"{title} — Pros: {_cut(pros or '', 150)} Cons: {_cut(cons or '', 150)}",
                               x.get("overallRating")))
    subs = _subratings([(label, cats.get(key)) for label, key in _INDEED_SUBRATINGS])
    return _result("indeed", name, url, f"{rating}/5" if rating else "", _n(count, "reviews") if count else "",
                   "", reviews, extras=[("sub-ratings", subs)] if subs else [])


async def indeed(query: str, limit: int) -> list[dict]:
    """Indeed company reviews: its comp-initialData JSON carries the overall rating, the five category
    ratings and the reviews, all signed out. The per-location filter is floc=<city> (no per-location
    ratings are exposed, so no 'by location' line)."""
    for candidate in dict.fromkeys([query, await _employer_name(query)]):
        slug = re.sub(r"[^a-z0-9]+", "-", (candidate or "").lower()).strip("-")
        if not slug:
            continue
        for host in ("in.indeed.com", "www.indeed.com"):
            try:
                r = await http(f"https://{host}/cmp/{quote(slug)}/reviews", timeout=25)
                found = (_json_scripts(r.text or "", "comp-initialData") or [{}])[0]
            except Exception:  # noqa: BLE001 - try the other domain, then fail soft
                found = {}
            if found:
                result = _indeed_result(query, found, limit, str(r.url))
                if result:
                    return [result]
    return []


_COMPARABLY_CATEGORIES = (("culture_values", "culture"), ("leadership", "management"),
                          ("compensation", "salary"), ("team", "team"), ("environment", "environment"),
                          ("career_growth", "growth"))


def _comparably_result(query: str, page: str, url: str) -> dict | None:
    """The comparably result from a fetched company page; None when it is a different employer or holds
    no ratings (profiles the site has emptied return 'averageRating': 0)."""
    payload = _next_flight(page)
    name = re.search(r'"companyName":"([^"]+)', payload)
    rating = re.search(r'"averageRating":([\d.]+)', payload)
    count = re.search(r'"totalReviewCount":(\d+)', payload)
    if not name or not _matches(query, name.group(1)):
        return None  # the slug resolved to a different employer
    if not rating or float(rating.group(1)) <= 0:
        return None  # a claimed-but-empty profile (e.g. NoBroker)
    cats = {key: value for key, value, _ in re.findall(
        r'"categoryKey":"([^"]+)","categoryName":"[^"]*","averageRating":([\d.]+)(?:,"reviewCount":(\d+))?', payload)}
    org = _schema(page, "Organization")
    site = re.sub(r"^https?://(www\.)?", "", org.get("url")).rstrip("/") if isinstance(org.get("url"), str) else ""
    extras = [("about", _about([site.replace("https://", "").replace("http://", "").rstrip("/")])),
              ("sub-ratings", _subratings([(label, cats.get(key)) for key, label in _COMPARABLY_CATEGORIES]))]
    return _result("comparably", name.group(1), url, f"{rating.group(1)}/5",
                   _n(count.group(1) if count else "", "reviews"), "", [], extras=[x for x in extras if x[1]])


async def comparably(query: str, limit: int) -> list[dict]:
    for candidate in dict.fromkeys([query, await _employer_name(query)]):
        slug = re.sub(r"[^a-z0-9]+", "-", (candidate or "").lower()).strip("-")
        if not slug:
            continue
        r = None
        try:
            r = await http(f"https://www.comparably.com/companies/{quote(slug)}", timeout=25)
        except Exception:  # noqa: BLE001 - unknown slug: fail soft
            r = None
        if r is None:
            continue
        result = _comparably_result(query, r.text or "", str(r.url))
        if result:
            return [result]
    return []


def _kununu_result(query: str, page: str, url: str, limit: int) -> dict | None:
    """The kununu result from a fetched company page; None when the employer is not the one asked for or
    the score is missing."""
    title = (re.search(r'property="og:title" content="([^"]+)', page)
             or re.search(r'content="([^"]+)"\s+property="og:title', page)
             or re.search(r"<title[^>]*>(.*?)</title>", page, re.DOTALL))
    name = _clean(title.group(1)) if title else ""
    if not name or not _matches(query, name):
        return None
    # the score sits in its own span right before the 'kununu Score' label; the round German thousands
    # format ('3.787 Bewertungen') is a count, not a decimal
    score = (re.search(r'>([\d.,]+)</span>(?:</?[^>]+>)*<span[^>]*>\s*kununu Score', page)
             or re.search(r'"(?:kununuScore|score)"\s*:\s*"?([\d.,]+)', page))
    count = re.search(r'"reviewCount"\s*:\s*"?(\d+)', page) or re.search(r'([\d.,]+)\s*Bewertungen', page)
    value = _rating_str(str(score.group(1)).replace(",", ".")) if score else ""
    n = _plain_int(str(count.group(1)).replace(",", "")) if count else 0
    if not value or not n:
        return None
    node = _schema(page, "Organization") or _schema(page, "Product")
    return _result("kununu", name, url, f"{value}/5", f"{n:,} reviews",
                   (node.get("description") or "") if node else "", _schema_reviews(node, limit))


async def kununu(query: str, limit: int) -> list[dict]:
    """kununu.com (DACH employer reviews). Its wall refuses plain HTTP clients (405 today) and its slugs
    are not derivable from the company name ('amazonde' for Amazon), so this finds a page only when both
    resolve; it stays plain HTTP and fails soft rather than spending Chrome renders on guesses."""
    slug = re.sub(r"[^a-z0-9]+", "-", query.lower()).strip("-")
    for cc in ("de", "at", "ch", "us"):
        r = None
        try:
            r = await http(f"https://www.kununu.com/{cc}/{quote(slug)}", timeout=15)
        except Exception:  # noqa: BLE001 - blocked or unknown slug: try the next country
            r = None
        if r is None:
            continue
        result = _kununu_result(query, r.text or "", str(r.url), limit)
        if result:
            return [result]
    return []


def _jobbuzz_result(query: str, page: str, url: str, limit: int) -> dict | None:
    """The jobbuzz result from a fetched page, via its schema.org aggregate; None when there is none."""
    node = _schema(page, "Organization") or _schema(page, "Product")
    agg = node.get("aggregateRating") or {}
    title = re.search(r"<title[^>]*>(.*?)</title>", page, re.DOTALL)
    name = node.get("name") or (_clean(title.group(1)) if title else "")
    if not name or not _matches(query, name) or not agg.get("ratingValue"):
        return None
    return _result("jobbuzz", name, url, f"{agg['ratingValue']}/5",
                   _n(agg.get("reviewCount") or agg.get("ratingCount"), "reviews"),
                   node.get("description", ""), _schema_reviews(node, limit))


async def jobbuzz(query: str, limit: int) -> list[dict]:
    """JobBuzz by TimesJobs. Its review pages lived at jobbuzz.timesjobs.com/review/<slug>?compids=<id>,
    but the review site is gone from the live domain today (the old static host no longer resolves), so
    this fails soft; it parses the schema.org aggregate if the pages ever come back."""
    slug = re.sub(r"[^a-z0-9]+", "-", query.lower()).strip("-")
    for url in (f"https://jobbuzz.timesjobs.com/review/{quote(slug)}",
                f"https://staticjb.timesjobs.com/company/{quote(slug)}"):
        r = None
        try:
            r = await http(url, timeout=12, headers={"User-Agent": _BROWSER_UA})
        except Exception:  # noqa: BLE001 - dead site: fail soft
            r = None
        if r is None:
            continue
        result = _jobbuzz_result(query, r.text or "", str(r.url), limit)
        if result:
            return [result]
    return []


def _blind_result(query: str, page: str, url: str) -> dict | None:
    """The blind result from a fetched company page; None when it is not the employer asked for or the
    rating is missing."""
    name = re.search(r'companyName\\?"\s*:\s*\\?"([^"\\]+)', page)
    star = re.search(r'starOverall\\?"\s*:\s*\\?"([\d.]+)', page)
    count = re.search(r'reviewCount\\?"\s*:\s*(\d+)', page)
    industry = re.search(r'industryName\\?"\s*:\s*\\?"([^"\\]+)', page)
    if not name or not _matches(query, name.group(1)) or not star or not count:
        return None
    return _result("blind", name.group(1), url, f"{star.group(1)}/5", _n(count.group(1), "reviews"),
                   "overall rating visible signed-out; review texts need a login", [],
                   extras=[("about", _about([industry.group(1) if industry else ""]))])


async def blind(query: str, limit: int) -> list[dict]:
    """TeamBlind company pages: the overall star rating, review count and industry are visible signed
    out (the reviews themselves need a login, so no excerpts)."""
    for candidate in dict.fromkeys([query, await _employer_name(query)]):
        if not candidate:
            continue
        r = None
        try:
            r = await http(f"https://www.teamblind.com/company/{quote(candidate.strip())}", timeout=20)
        except Exception:  # noqa: BLE001 - unknown company or blocked: fail soft
            r = None
        if r is None:
            continue
        result = _blind_result(query, r.text or "", str(r.url))
        if result:
            return [result]
    return []


_FILM_SOURCES = (imdb_reviews, rotten_tomatoes, letterboxd)
KINDS = {
    "product": (amazon_in, amazon_com, flipkart),
    "place": (openstreetmap, google_maps, tripadvisor, yelp),
    "film": _FILM_SOURCES,
    "tv": _FILM_SOURCES,
    "book": (goodreads_reviews,),
    "game": (steam_reviews,),
    "app": (app_store, google_play),
    "employer": (glassdoor, ambitionbox, indeed, comparably, kununu, jobbuzz, blind),
}


def _format(result: dict) -> str:
    bits = [x for x in (result.get("rating"), result.get("count"), result.get("info")) if x]
    lines = [result["title"], "  " + " | ".join(bits) if bits else ""]
    lines += [f"  {label}: {text}" for label, text in result.get("extras") or []]
    lines += [f"  - {x['label']}: {x['text']}" + (f" [suspicious: {x['flag']}]" if x.get("flag") else "")
              for x in result.get("reviews", [])]
    if result.get("suspicion"):
        lines.append(f"  [review set looks suspicious: {result['suspicion']}; kept, read with care]")
    lines.append("  " + result["url"])
    return "\n".join(x for x in lines if x)


async def search(query: str, kind: str, limit: int) -> str:
    """What a product/place/title/app/employer is, plus a few labelled review excerpts per source."""
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {', '.join(KINDS)}")
    limit = max(2, min(limit, 4))
    functions = KINDS[kind]
    if not os.environ.get("YELP_API_KEY"):  # Yelp's own pages wall scripts and know few places outside the US
        functions = tuple(f for f in functions if f is not yelp)
    runs = await asyncio.gather(*(f(query, limit) for f in functions), return_exceptions=True)
    logins, notes, parts, problems = [], [], [], []
    for f, payload in zip(functions, runs):
        name = f.__name__
        if isinstance(payload, chrome.LoginRequired):
            if f"LOGIN NEEDED: {payload}" not in logins:
                logins.append(f"LOGIN NEEDED: {payload}")
            notes.append(f"{name}: login needed")
            continue
        if isinstance(payload, Exception):
            if kind == "place":  # one place source down must not hide the other three
                notes.append(f"{name}: no matching result")
                problems.append(f"{name} failed: {type(payload).__name__}: {payload}"[:220])
                continue
            notes.append(f"{name}: failed ({type(payload).__name__}: {payload})"[:220])
            continue
        matched = [x for x in payload if _matches(query, x["title"])]
        notes.append(f"{name}: ok ({len(matched)})" if matched else f"{name}: no matching result")
        parts += [f"== {name} ==\n{_format(x)}" for x in matched]
    head = "\n".join(logins) + "\n\n" if logins else ""
    tail = "\n".join(f"(source problem) {p}" for p in problems)
    return head + f"sources: {', '.join(notes)}\n\n" + "\n\n".join(parts) + ("\n\n" + tail if tail else "")
