"""The facts a shopper needs from a product or seller page, read from the page's own data, so an agent doesn't have to
find them in 20k characters of page text (which on a store page starts with warranty upsells and menus, and often
drops the buy box altogether).

Sources, in order: the page's schema.org JSON-LD (Product, Offer, AggregateRating), its price meta tags, and for Amazon
the buy-box elements (availability, seller, fulfilment, rating) and a seller profile page's rating and legal name.
Everything returned is a plain "label: value" line; nothing is guessed, and a field the page doesn't carry is left out.
"""
import json
import re
import threading
from urllib.parse import parse_qs, urlparse

from lxml import html as lxml_html

LXML = threading.RLock()  # held while lxml parses a page or its tree is read: two threads at once can crash the whole server (lxml GH#594, fixed in 7.0)

RETAIL_PATH = re.compile(r"/(?:dp|gp/product|product|products|p|item|itm|ip)/|[?&](?:sku|asin|pid)=", re.IGNORECASE)


def _text(node) -> str:
    return re.sub(r"\s+", " ", node.text_content()).strip() if node is not None else ""


def _first(tree, *paths) -> str:
    """Text of the first element any XPath finds (ids are written as //*[@id="x"])."""
    for path in paths:
        found = tree.xpath(path)
        if found and (t := _text(found[0])):
            return t
    return ""


def _id(name: str) -> str:
    return f'//*[@id="{name}"]'


def _walk(data):
    """Every dict inside a JSON-LD document (it may be a list, nested, or use @graph)."""
    if isinstance(data, dict):
        yield data
        for v in data.values():
            yield from _walk(v)
    elif isinstance(data, list):
        for v in data:
            yield from _walk(v)


def _kind(node: dict) -> str:
    t = node.get("@type")
    return " ".join(t) if isinstance(t, list) else str(t or "")


def _name(value) -> str:
    return str(value.get("name", "")) if isinstance(value, dict) else str(value or "")


def _offer(node) -> dict:
    """The first offer of a Product's `offers` (a dict, a list, or an AggregateOffer), or {}."""
    offers = node.get("offers")
    offers = offers if isinstance(offers, list) else [offers]
    return next((o for o in offers if isinstance(o, dict) and (o.get("price") or o.get("lowPrice"))), {})


def jsonld_facts(tree) -> dict:
    """price, currency, availability, seller, rating, review count, brand, name from the page's JSON-LD Product."""
    out: dict = {}
    for script in tree.xpath('//script[@type="application/ld+json"]'):
        try:
            data = json.loads(script.text or "")
        except ValueError:
            continue
        for node in _walk(data):
            if "Product" not in _kind(node) or "name" not in node or "name" in out:
                continue
            out["name"] = str(node["name"])[:160]
            out["brand"] = _name(node.get("brand"))
            rating = node.get("aggregateRating")
            if isinstance(rating, dict) and rating.get("ratingValue"):
                out["rating"] = str(rating["ratingValue"])
                out["reviews"] = str(rating.get("reviewCount") or rating.get("ratingCount") or "")
            if offer := _offer(node):
                out["price"] = str(offer.get("price") or offer.get("lowPrice"))
                out["currency"] = str(offer.get("priceCurrency", ""))
                out["availability"] = str(offer.get("availability", "")).rsplit("/", 1)[-1]
                out["seller"] = _name(offer.get("seller"))
    return {k: v for k, v in out.items() if v}


def _amazon_facts(url: str, tree) -> dict:
    out = {}
    price = _first(tree, _id("corePrice_feature_div") + '//*[contains(@class,"a-offscreen")]',
                   _id("apex_desktop") + '//*[contains(@class,"a-offscreen")]',
                   '//*[contains(@class,"a-price")]//*[contains(@class,"a-offscreen")]')
    if price:
        out["price"] = price
    out["availability"] = _first(tree, _id("availability"))
    seller_link = tree.xpath(_id("sellerProfileTriggerId") + "|" + _id("merchant-info") + "//a|" + _id("merchantInfoFeature_feature_div") + "//a")
    if seller_link:
        out["seller"] = _text(seller_link[0])
        href = seller_link[0].get("href", "")
        seller_id = (parse_qs(urlparse(href).query).get("seller") or [""])[0]
        if seller_id:
            out["seller_profile"] = f"{urlparse(url).scheme}://{urlparse(url).netloc}/sp?seller={seller_id}"
    fulfiller = _first(tree, _id("fulfillerInfoFeature_feature_div"))
    ships = re.search(r"(?:Ships from|Fulfilled by|Dispatched from)\s*:?\s*(.+?)(?:\s+(?:Ships from|Fulfilled by|Dispatched from)\b|$)", fulfiller)
    out["fulfilled_by"] = ships.group(1).strip() if ships else ""
    if not out.get("seller"):
        sold = re.search(r"Sold by\s*:?\s*(.+?)(?:\s+Sold by\b|\s+Returns|\s+Payment|$)",
                         _first(tree, _id("merchantInfoFeature_feature_div"), _id("tabular-buybox")))
        out["seller"] = sold.group(1).strip() if sold else ""
    stars = _first(tree, _id("acrPopover"))
    if stars:
        out["rating"] = (re.search(r"[\d.]+ out of 5", stars) or [stars])[0]
    out["reviews"] = _first(tree, _id("acrCustomerReviewText"))
    other = _first(tree, _id("dynamic-aod-ingress-box"), _id("olp_feature_div"))
    if other:
        out["other_offers"] = other[:120]
    return {k: _dedupe(v) for k, v in out.items() if v}


def _dedupe(value: str) -> str:
    """Amazon repeats a name in its markup ("Amazon Amazon"): collapse a value that is the same words twice."""
    words = value.split()
    half = len(words) // 2
    return " ".join(words[:half]) if len(words) % 2 == 0 and words[:half] == words[half:] else value


def _seller_profile(tree) -> dict:
    """An Amazon seller profile (/sp?seller=): star rating and ratings count, legal name, and how many of the visible
    reviews are struck through because Amazon fulfilled the order and took responsibility (excluded from the score)."""
    out = {}
    summary = _first(tree, _id("seller-info-feedback-summary"), _id("feedback-summary-table"))
    if summary:
        out["seller_rating"] = summary[:200]
    detail = _first(tree, _id("page-section-detail-seller-info"))
    if detail:
        out["seller_details"] = re.sub(r"^Detailed Seller Information\s*", "", detail)[:300]
    page = _text(tree.body) if tree.body is not None else ""
    struck = len(re.findall(r"we take responsibility for this fulfil?lment experience", page, re.IGNORECASE))
    if struck:
        out["excluded_from_score"] = (f"{struck} of the visible reviews are struck through (Amazon fulfilled the order and "
                                       "took responsibility, so they don't lower the score): read them, they are real complaints")
    return out


def facts(url: str, html: bytes | str) -> dict:
    """Facts found on a product or seller page, or {} when the page carries none (or isn't one)."""
    parsed = urlparse(url)
    seller_page = parsed.path.startswith("/sp") and "seller=" in parsed.query and "amazon." in parsed.netloc
    if not (RETAIL_PATH.search(parsed.path + "?" + parsed.query) or seller_page):
        return {}
    try:
        with LXML:
            tree = lxml_html.fromstring(html if isinstance(html, bytes) else html.encode("utf-8", "ignore"))
    except (ValueError, lxml_html.etree.ParserError):
        return {}
    if seller_page:
        return _seller_profile(tree)
    out = jsonld_facts(tree)
    meta = tree.xpath('//meta[@property="product:price:amount" or @property="og:price:amount"]/@content')
    if meta and "price" not in out:
        out["price"] = meta[0]
    if "amazon." in parsed.netloc:
        out.update(_amazon_facts(url, tree))
    return out


_ORDER = ("name", "brand", "price", "currency", "availability", "seller", "fulfilled_by", "rating", "reviews", "seller_profile",
          "other_offers", "seller_rating", "seller_details", "excluded_from_score")


def block(url: str, html: bytes | str) -> str:
    """The facts as a short text block to put ahead of the page text, or "" when there are none."""
    with LXML:
        found = facts(url, html)
    if not found:
        return ""
    lines = [f"{k.replace('_', ' ')}: {found[k]}" for k in _ORDER if found.get(k)]
    return "PAGE FACTS (read from the page's own data; the text below is the rest of the page)\n" + "\n".join(lines) + "\n\n"
