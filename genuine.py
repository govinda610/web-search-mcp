"""Genuine-content scoring: cheap, explainable signals that nudge hype, SEO listicles, affiliate pages, press
releases and AI-sounding text below first-hand reports, forum threads and primary sources. No model, no
network: domain tiers (genuine_domains.json, user-editable), URL/title/snippet patterns and, when a page was
already fetched (depth=advanced), its text. Results are only reordered and labelled, never dropped.

score(result) -> (adjust, labels): adjust in [-1, 1] (+ = more genuine), labels like "[forum]" or
"[affiliate list: 'best X 2026' title]". apply(results) annotates and (mode=on) reorders by a bounded rank shift."""
import json
import os
import re
from fnmatch import fnmatch
from pathlib import Path
from urllib.parse import parse_qsl, urlparse

DEFAULT_MODE = "on"  # GENUINE_RANKING=on|off|label (label = annotate only, never reorder)
LISTICLE_PENALTY = 0.15  # "best X 2026"-style title or URL alone; halved when the page says it tested things
SEO_TITLE_PENALTY = 0.12  # two or more SEO-template phrases in the title and nothing else flagged
DEFAULT_SHIFT = 15  # most ranks a result can move up or down; relevance stays the primary order
_DOMAINS_FILE = Path(os.environ.get("GENUINE_DOMAINS_FILE", Path(__file__).parent / "genuine_domains.json"))
_domains_cache: tuple[float, dict] = (0.0, {})

# adjust per domain tier, and the label shown
_TIERS = {
    "community": (0.35, "[forum]"), "primary_domains": (0.25, "[primary source]"), "primary_suffixes": (0.25, "[primary source]"),
    "independent": (0.10, "[independent]"), "affiliate": (-0.30, "[affiliate list]"), "farm": (-0.40, "[content farm]"),
    "press_release": (-0.40, "[press release]"), "market_report_spam": (-0.40, "[marketing]"), "marketing": (-0.30, "[marketing]"),
}
_NEGATIVE_TIERS = {"affiliate", "farm", "press_release", "market_report_spam", "marketing"}

_LISTICLE_TITLE = re.compile(
    r"^\s*(?:the\s+)?(?:\d{1,3}\s+(?:best|top|greatest|must|amazing|easy|ways|things|reasons)\b|top\s+\d{1,3}\b)"
    r"|\bbest\b[^|]{0,60}\b20[12]\d\b|\b(?:buying|buyer'?s) guide\b|\breviewed\s*(?:&|and)\s*ranked\b|\bwe ranked\b"
    r"|\b(?:best|top)\s+\d{1,3}\b", re.IGNORECASE)
_LISTICLE_URL = re.compile(r"/(?:best|top)-[\w-]*|/(?:top|best)-?\d{1,3}\b|/(?:deals?|coupons?|promo-codes?|discount)\b|/go/|/recommends?/", re.IGNORECASE)
_DISCLOSURE = re.compile(
    r"\bwe may (?:earn|receive) (?:a |an )?(?:affiliate )?commission\b|\baffiliate (?:link|commission|partner|disclosure)|"
    r"\b(?:sponsored|paid partnership|#ad|advertorial|promoted)\b|\bpromo code\b|\bcoupon code\b|\bdiscount code\b|"
    r"\bwhen you (?:buy|purchase) through (?:our )?links?\b|\bexclusive (?:deal|offer)\b", re.IGNORECASE)
_TESTED = re.compile(r"\b(?:we (?:tested|tried|ranked|reviewed)|(?:expert|lab|hands-on|independently)[- ]tested|tested (?:and|&) reviewed|hours of testing|after testing|tested for)\b", re.IGNORECASE)
_AFFILIATE_PARAMS = {"tag", "aff", "affid", "aff_id", "affiliate", "ref_id", "afftrack", "irclickid", "clickid", "subid", "campaign_id"}
_HYPE = re.compile(
    r"\b(?:ultimate|game[- ]?chang(?:er|ing)|revolutionary|revolutionize|supercharge|seamless(?:ly)?|cutting[- ]edge|"
    r"unparalleled|best[- ]in[- ]class|world[- ]class|state[- ]of[- ]the[- ]art|next[- ]level|must[- ]have|"
    r"look no further|unlock (?:the )?(?:power|potential|secrets?)|take (?:it|your \w+) to the next level|"
    r"everything you need to know|one[- ]stop(?: shop| solution)?|trusted by (?:thousands|millions)|"
    r"#1|number one|leading provider|industry[- ]leading|powerful|effortless(?:ly)?|skyrocket|boost your)\b", re.IGNORECASE)
_VENDOR_CTA = re.compile(
    r"\b(?:request (?:a )?demo|book (?:a )?demo|schedule (?:a )?demo|get started (?:for )?free|start (?:your )?free trial|"
    r"try (?:it )?free|sign up (?:today|now|free)|contact (?:our )?sales|get a quote|our (?:platform|solution|team of experts)|"
    r"request a quote|buy now|shop now|order now|limited[- ]time offer|"
    r"buy [\w ]{3,30} online|best prices?|no[- ]cost emi|tour packages?|enquire now|book (?:now|today)|sign in or create)\b", re.IGNORECASE)
_AI_PHRASES = re.compile(
    r"\b(?:delve[sd]? (?:into|deeper)|rich tapestry|testament to|in today'?s (?:fast[- ]paced|digital|ever[- ]evolving)|"
    r"ever[- ]evolving (?:landscape|world)|navigate the (?:complexities|landscape)|it'?s (?:important|worth) (?:to note|noting)|"
    r"plays? a (?:crucial|pivotal|vital) role|a (?:myriad|plethora) of|in the realm of|unlock(?:ing)? the (?:power|potential)|"
    r"elevate your|embark on (?:a|your) journey|as an ai (?:language )?model|in conclusion,|whether you'?re a (?:seasoned|beginner|novice))", re.IGNORECASE)
# SEO-style titles: one pattern is normal; two or more together ("Complete Guide ... Honest ... (2026)") is the template
_SEO_TITLE = [re.compile(x, re.IGNORECASE) for x in (
    r"\b(?:complete|ultimate|definitive|comprehensive|beginner'?s) (?:\w+ ){0,3}guide\b", r"\bhonest\b", r"\(?\b20(?:2[4-9])\b\)?",
    r"\bpros (?:&|and) cons\b", r"\b(?:all|everything) you (?:need|must|should) (?:to )?know\b", r"\bcost breakdown\b|\bbudget guide\b",
    r"\bmy verdict\b|\bour verdict\b|\bunbiased\b", r"\bwhich (?:is|one|should)\b.{0,20}\b(?:best|better|pick|choose)\b", r"\bmonth[- ]wise\b|\bday[- ]by[- ]day\b")]
_MARKET_SPAM = re.compile(r"\bmarket (?:size|share|forecast|report|analysis)\b.{0,60}\b(?:cagr|202\d\s*[-–to]+\s*20[2-4]\d)\b|\bcagr of\b", re.IGNORECASE)

# First-hand experience: a person who did the thing, and says so with specifics
_I_DID = re.compile(
    r"\b(?:i|we|my (?:wife|husband|friend|family|team))(?:'ve| have| had| just)?\s+(?:been using|bought|purchased|used|tried|owned|own|"
    r"switched|visited|stayed|went|got|returned|tested|installed|ordered|booked|travell?ed|drove|rode|ran|lived|flew|"
    r"paid|ditched|replaced|upgraded|cancelled|canceled|regret|love[d]?|hate[d]?)\b", re.IGNORECASE)
_MY_EXPERIENCE = re.compile(
    r"\bmy (?:experience|review|trip|visit|stay|ownership|\d+[- ](?:day|week|month|year)|honest|take|setup|journey|story)\b|"
    r"\b(?:trip report|ownership review|long[- ]term (?:review|update|use)|update:|edit:|\d+ (?:days?|weeks?|months?|years?) (?:later|in|of use|with))", re.IGNORECASE)
_SPECIFIC = re.compile(r"(?:₹|rs\.?\s?|inr\s?|\$|€|£)\s?\d[\d,.]*|\b\d+(?:\.\d+)?\s?(?:km|kms|mah|gb|tb|hours?|hrs|mins?|minutes|nights?|days?|weeks?|months?)\b", re.IGNORECASE)
_COMPLAINT = re.compile(
    r"\b(?:problem|issue|downside|disappoint\w*|returned|refund\w*|broke|broken|stopped working|complain\w*|defect\w*|"
    r"overheat\w*|scam|waste|regret|worst|annoying|not worth|poor|bad|lag\w*|drain\w*|rude|dirty|delay\w*|crash\w*)\b", re.IGNORECASE)
_MIXED = re.compile(r"\b(?:but|however|although|except|only issue|one problem|on the other hand|that said)\b", re.IGNORECASE)

_TITLE_COMMUNITY = re.compile(r"^r/\w+|\bon Reddit\b|\| Hacker News|- Stack (?:Overflow|Exchange)\b|\| Team-BHP", re.IGNORECASE)
_SECOND_LEVEL = {"co", "com", "org", "gov", "ac", "net", "edu"}


def _load_domains() -> dict:
    """genuine_domains.json, re-read when the file changes."""
    global _domains_cache
    try:
        mtime = _DOMAINS_FILE.stat().st_mtime
        if mtime != _domains_cache[0]:
            _domains_cache = (mtime, json.loads(_DOMAINS_FILE.read_text()))
    except (OSError, ValueError):
        pass  # keep the last good list (or none)
    return _domains_cache[1]


def _split(url: str) -> tuple[str, str]:
    parsed = urlparse(url if "//" in url else "//" + url)
    return (parsed.hostname or "").lower().removeprefix("www."), parsed.path


def _entry_matches(entry: str, host: str, path: str) -> bool:
    domain, _, prefix = entry.partition("/")
    if not (host == domain or host.endswith("." + domain)):
        return False
    return not prefix or fnmatch(path.lower(), "/" + prefix.lower() + "*")


def domain_tier(url: str) -> str:
    """The tier whose list names this URL ('' when none). Negative tiers are checked first."""
    host, path = _split(url)
    lists = _load_domains()
    for tier in ("press_release", "market_report_spam", "farm", "affiliate", "marketing", "community", "primary_domains", "independent"):
        if any(_entry_matches(e, host, path) for e in lists.get(tier, [])):
            return tier
    if any(host.endswith(s) for s in lists.get("primary_suffixes", [])):
        return "primary_suffixes"
    return ""


def _brand(host: str) -> str:
    """The registrable name: 'apple' for support.apple.com, 'iitb' for cse.iitb.ac.in."""
    parts = host.split(".")
    if len(parts) > 2 and parts[-2] in _SECOND_LEVEL:
        parts = parts[:-1]
    return parts[-2] if len(parts) >= 2 else parts[0]


def _is_navigational(query: str, host: str) -> bool:
    """The query names this site's brand ('iphone 16 specs apple'), so its own pages are what was asked for."""
    brand = _brand(host)
    return len(brand) >= 4 and brand in re.sub(r"[\s_.-]+", "", query.lower())


def _quote(match: re.Match | None) -> str:
    text = match.group(0).strip().lower() if match else ""
    return text if len(text) <= 36 else text[:36].rsplit(" ", 1)[0] + "..."  # cut at a word, not mid-token


def score(result: dict, query: str = "") -> tuple[float, list[str]]:
    """(adjust, labels) for one search result dict (title, url, snippet, optional content). Never raises."""
    url, title = result.get("url", ""), result.get("title", "")
    snippet = result.get("snippet", "") or ""
    body = f"{title}. {snippet} {(result.get('content') or '')[:3000]}"
    host, path = _split(url)
    tier = domain_tier(url) or ("community" if not host and _TITLE_COMMUNITY.search(title) else "")  # unresolved redirect URLs
    adjust, labels = 0.0, []
    navigational = bool(query) and _is_navigational(query, host)

    def add(delta: float, label: str):
        nonlocal adjust
        adjust += delta
        if label and label not in labels:
            labels.append(label)

    if tier:
        delta, label = _TIERS[tier]
        if tier in _NEGATIVE_TIERS and navigational:
            add(0.0, "[vendor site: you named it]")
        else:
            add(delta, f"{label[:-1]}: {host}]" if tier in _NEGATIVE_TIERS else label)
    community_or_primary = tier in ("community", "primary_domains", "primary_suffixes")

    if not community_or_primary:
        listicle = _LISTICLE_TITLE.search(title) or (_LISTICLE_URL.search(path) if host else None)
        disclosure = _DISCLOSURE.search(body)
        tagged = any(k.lower() in _AFFILIATE_PARAMS for k, _ in parse_qsl(urlparse(url).query))
        if tier not in _NEGATIVE_TIERS and (disclosure or tagged):
            why = [f"'{_quote(disclosure)}'" if disclosure else "", "affiliate tag in URL" if tagged else ""]
            add(-0.30, f"[affiliate list: {', '.join(w for w in why if w)[:60]}]")
        elif tier not in _NEGATIVE_TIERS and listicle:
            tested = _TESTED.search(body)  # "we tested 40 laptops" still names a ranking, but someone did the work
            add(-LISTICLE_PENALTY / (2 if tested else 1), f"[listicle: '{_quote(listicle)}'{', claims hands-on tests' if tested else ''}]")
        if not navigational:
            hype = {m.group(0).lower() for m in _HYPE.finditer(body)}
            cta = _VENDOR_CTA.search(body)
            if len(hype) >= 2 or cta:
                add(-0.15 - 0.1 * bool(cta), f"[marketing: {', '.join(sorted(hype)[:2]) if len(hype) >= 2 else _quote(cta)}]")
            elif hype:
                add(-0.05, "")
            seo = [m.group(0).lower() for m in (p.search(title) for p in _SEO_TITLE) if m]
            if len(seo) >= 2 and not labels:
                add(-SEO_TITLE_PENALTY, f"[SEO-style title: {', '.join(seo[:2])[:40]}]")
            if _MARKET_SPAM.search(body) and tier != "market_report_spam":
                add(-0.25, "[marketing: market-report boilerplate]")
        phrases = {m.group(0).lower() for m in _AI_PHRASES.finditer(body)}
        if len(body.split()) >= 25 and len(phrases) >= 3:  # weak signal: capped, never fires on one or two stock phrases
            add(-0.1, f"[likely AI-written: {len(phrases)} stock phrases]")

    first_person = _I_DID.search(body) or _MY_EXPERIENCE.search(body)
    if first_person and not any(l.startswith(("[affiliate", "[content farm", "[press", "[marketing")) for l in labels):
        specifics = bool(_SPECIFIC.search(body)) + bool(_COMPLAINT.search(body)) + bool(_MIXED.search(body))
        if specifics >= 1 and (bool(_MY_EXPERIENCE.search(body)) or specifics >= 2):
            add(0.20 if specifics >= 2 else 0.12, "[first-hand]")
    return max(-1.0, min(1.0, adjust)), labels


def mode() -> str:
    value = os.environ.get("GENUINE_RANKING", DEFAULT_MODE).strip().lower()
    return value if value in ("on", "off", "label") else DEFAULT_MODE


def shift() -> int:
    try:
        return max(0, min(25, int(os.environ.get("GENUINE_SHIFT", DEFAULT_SHIFT))))
    except ValueError:
        return DEFAULT_SHIFT


def apply(query: str, ordered: list[dict], how: str = "") -> list[dict]:
    """Annotate each result (r["labels"] list, r["genuine_adjust"]) and, in mode "on", move it up or down by at
    most shift() ranks in proportion to its adjust (how: per-call on|off|label, default from the env). Stable, so equal adjusts keep the relevance order."""
    how = how if how in ("on", "off", "label") else mode()  # a per-call mode beats the GENUINE_RANKING env
    if how == "off":
        return ordered
    for r in ordered:
        r["genuine_adjust"], r["labels"] = score(r, query)
    if how == "label" or len(ordered) < 2:
        return ordered
    k = shift()
    keyed = sorted(enumerate(ordered), key=lambda p: p[0] - p[1]["genuine_adjust"] * k)
    return [r for _, r in keyed]


def label_text(result: dict) -> str:
    """The labels as one string for a result line ('' when none), e.g. ' [forum] [first-hand]'."""
    return "".join(f" {x}" for x in result.get("labels", []))


# Reviews: flag, never drop. Short reason strings; generic praise alone is only "low-information", which is
# normal and common in genuine Indian-English reviews ("nice product, value for money"), so it never counts as fake.
_INCENTIVISED = re.compile(
    r"in exchange for (?:an? |my )?(?:honest |unbiased )?review|received (?:this|it|the product|the item) (?:for free|free|as a gift|at a discount)|"
    r"(?:free|complimentary|discounted) (?:sample|product|unit) (?:for|in return)|got (?:this|it) for free|"
    r"\b(?:sponsored|gifted|#ad|#sponsored)\b|honest review (?:in return|for a (?:free|discount))", re.IGNORECASE)
_SUPERLATIVES = re.compile(
    r"\b(?:best|amazing|awesome|perfect|excellent|fantastic|incredible|outstanding|superb|flawless|life[- ]?changing|"
    r"must[- ]?buy|highly recommend(?:ed)?|five stars?|10/10|100%)\b", re.IGNORECASE)
_CONCRETE = re.compile(r"\d|\b(?:but|however|although|except|after|since|battery|delivery|broke|returned|customer|support|size|fit|weeks?|months?|days?)\b", re.IGNORECASE)


def review_flag(text: str) -> str:
    """Why one review looks suspicious ('' when nothing stands out): incentivised wording, or only superlatives
    with nothing concrete in a short text."""
    if _INCENTIVISED.search(text):
        return "incentivised wording"
    if len(text) <= 160 and len(_SUPERLATIVES.findall(text)) >= 2 and not _CONCRETE.search(text):
        return "superlatives only, no specifics"
    return ""


def review_set_flag(reviews: list[dict]) -> str:
    """Why a set of review dicts (text, label 'positive (5/5)', optional date 'YYYY-MM-DD') looks suspicious:
    all positive, duplicated text, a burst of dates, or most reviews individually flagged. '' when fine."""
    if len(reviews) < 3:
        return ""
    texts = [re.sub(r"\W+", " ", (r.get("text") or "").lower()).strip() for r in reviews]
    if len(set(texts)) < len(texts) - 1:
        return "duplicate review text"
    dates = sorted(r["date"][:10] for r in reviews if r.get("date"))
    if len(dates) >= 4 and dates[-1][:7] == dates[0][:7] and len(set(dates)) <= max(1, len(dates) // 3):
        return f"{len(dates)} reviews on {len(set(dates))} day(s)"
    flagged = sum(1 for r in reviews if r.get("flag") or review_flag(r.get("text", "")))
    if flagged * 2 >= len(reviews):
        return f"{flagged} of {len(reviews)} reviews flagged"
    positive = sum(1 for r in reviews if str(r.get("label", "")).startswith("positive"))
    if len(reviews) >= 4 and positive == len(reviews) and flagged:
        return "all positive, some generic"
    return ""
