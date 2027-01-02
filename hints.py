"""One-line pointers to the tool that answers a question better than the one the agent called.

Measured on real agent sessions: of ~1,700 calls, 1,490 were web_search or fetch_page, and the purpose-built tools (prices,
reviews, jobs_search, live_data, knowledge_search) were almost never used, because an agent calls what it already knows and
a client may show only a short description of the rest. So the two tools every agent does call say, at the end of their
answer, when a better one exists. A tip appears only when the question clearly matches, only for tools this server has
enabled, and is a single line the agent can ignore.
"""
import re
from urllib.parse import urlparse

_RULES = (
    ("live_data", re.compile(r"\b(stock price|share price|exchange rate|weather|forecast|crypto|bitcoin|flight status|scores?)\b", re.I),
     'live_data(...) returns stocks, rates, crypto, weather, flights and scores directly'),
    ("prices", re.compile(r"\b(price|prices|cost|costs|cheapest|cheap|deal|deals|discount|how much|buy|in stock|offers?)\b", re.I),
     'prices(query="<product with model number>") compares stores and shows price history'),
    ("reviews", re.compile(r"\b(reviews?|ratings?|worth it|is it good|good seller|trusted|trustworthy|legit|reputation|scam|"
                           r"complaints?|reliable|any good)\b", re.I),
     'reviews(kind="product|place|film|book|game|app|employer", query="<name>") gathers ratings and reviews from several sites'),
    ("jobs_search", re.compile(r"\b(jobs?|hiring|vacanc(?:y|ies)|openings?|careers?|internships?|recruit\w*)\b", re.I),
     'jobs_search(query, location, posted_within=1) reads LinkedIn, Naukri, Indeed, company boards and more, newest first'),
    ("knowledge_search", re.compile(r"\b(stack ?overflow|github issue|python package|npm|pypi|arxiv|wikipedia|api reference|how to .* in "
                                   r"(?:python|rust|go|javascript|sql))\b", re.I),
     'knowledge_search(query, sites=[...]) searches Stack Overflow, GitHub, Wikipedia, package indexes and forums directly'),
)
_SHOP_HOST = re.compile(r"(amazon|noon|flipkart|ebay|aliexpress|walmart|bestbuy|croma|myntra|jiomart|sharafdg|emax|microless)\.", re.I)
_SHOP_PATH = re.compile(r"/(?:dp|gp/product|product|products|p|item|itm|ip)/|[?&](?:sku|asin|pid)=", re.I)


def for_query(query: str, enabled: set, skip: tuple = ()) -> str:
    """A tip for a web_search query, or "". At most one, the first rule that matches; `skip` names tools already in use."""
    for tool, pattern, text in _RULES:
        if tool in enabled and tool not in skip and pattern.search(query):
            return f"Tip: {text}."
    return ""


_JOB_PAGE = re.compile(
    r"linkedin\.com/jobs|naukri\.com/|indeed\.[a-z.]+/(?:viewjob|jobs|rc/clk|m/)|glassdoor\.[a-z.]+/(?:job|Job)|foundit\.in/|"
    r"shine\.com/jobs|hirist\.|iimjobs\.com|apna\.co/job|myworkdayjobs\.com|greenhouse\.io|jobs\.lever\.co|jobs\.ashbyhq\.com|"
    r"smartrecruiters\.com|workable\.com|oraclecloud\.com/hcmUI|reed\.co\.uk/jobs|dice\.com/job|seek\.com\.au/job|"
    r"jobstreet\.com/job|mycareersfuture\.gov\.sg/job/|naukrigulf\.com/.*-jid-|gulftalent\.com/.*/jobs/|bayt\.com/.*/jobs?/|jobup\.ch/.*/jobs|hellowork\.com/.*/emplois|wellfound\.com/(?:jobs|company)|"
    r"weworkremotely\.com/remote-jobs|ycombinator\.com/(?:jobs|companies/.+/jobs)", re.I)


def for_site(url: str, enabled: set) -> str:
    """A tip for a fetched or opened URL whose site has saved APIs (site_api.py), or ""."""
    import site_apis

    working = [r for r in site_apis.saved(site_apis.site_of(url)) if not r.get("failing")] if "site_api" in enabled else []
    if not working:
        return ""
    more = f" Also saved for this site: {', '.join(r['name'] for r in working[1:6])}." if working[1:] else ""
    return f"Tip: {site_apis.usage(working[0])} gets this site's data without the page.{more}"


def for_url(url: str, enabled: set) -> str:
    """A tip for a fetched or opened URL, or "": a job board page or a store's product page."""
    if "jobs_search" in enabled and _JOB_PAGE.search(url):
        return ('Tip: jobs_search(url="<this job link>") reads a job in full (description, skills, salary, apply link) in one '
                'call; jobs_search(query, location, sources=[...]) lists a board\'s jobs without clicking through pages.')
    parsed = urlparse(url)
    if not _SHOP_HOST.search(parsed.netloc + "."):
        return ""
    if not _SHOP_PATH.search(parsed.path + "?" + parsed.query):
        return ""
    tips = []
    if "prices" in enabled:
        tips.append('prices(query="<model>") compares other stores and shows price history')
    if "reviews" in enabled:
        tips.append('reviews(kind="product", query="<model>") has independent reviews')
    return ("Tip: " + "; ".join(tips) + ".") if tips else ""
