"""Remote job boards that jobs.py does not cover. Each one has a public feed or API, so plain HTTP is enough here
(no agent Chrome, no login, nothing filled or clicked):
 - We Work Remotely: the search page's HTML (https://weworkremotely.com/remote-jobs/search?term=...) lists every
   matching job with its company, region and age; the job page is plain HTML too (weworkremotely_detail).
 - Working Nomads: public JSON, https://www.workingnomads.com/api/exposed_jobs/ (one list, about 40 jobs).
 - Jobicy: public JSON, https://jobicy.com/api/v2/remote-jobs?count=..&tag=.. (salary, geo, type, description).
None of them takes posted_within, sort or page in a useful way: the kwargs are accepted and ignored here; the
caller filters by date. Query words are matched the jobs._words way (ml -> machine learning, ai -> artificial
intelligence), `location` is matched loosely: a job is kept when it is open "Anywhere"/"Worldwide" or names the
caller's country or its continent ("India" matches "Asia Only"; "Germany" matches "Europe").
Rejected while probing (JS-only listings): Dynamite Jobs, JustRemote; Jobspresso's RSS feed is empty,
remote.co / NoDesk / Remote Rocketship feeds 404, Work at a Startup refuses the connection."""
import re
from urllib.parse import quote

import fetch
from net import http

ATTRIBUTION = {"jobicy": "Jobicy (jobicy.com) — the API asks for a clear credit linking to the source",
               "weworkremotely": "We Work Remotely (weworkremotely.com)"}


# ---------------------------------------------------------------- location matching

# word -> region. Cities of big countries are listed so "Bangalore" counts as India.
_REGION = {"india": "asia", "bengaluru": "asia", "mumbai": "asia", "delhi": "asia",
            "hyderabad": "asia", "pune": "asia", "chennai": "asia", "kolkata": "asia", "gurugram": "asia",
            "pakistan": "asia", "philippines": "asia", "indonesia": "asia", "vietnam": "asia", "thailand": "asia",
            "singapore": "asia", "japan": "asia", "china": "asia", "korea": "asia", "taiwan": "asia",
            "uk": "europe", "kingdom": "europe", "germany": "europe", "france": "europe",
            "spain": "europe", "italy": "europe", "netherlands": "europe", "poland": "europe", "portugal": "europe",
            "ireland": "europe", "sweden": "europe", "norway": "europe", "denmark": "europe", "finland": "europe",
            "greece": "europe", "romania": "europe", "serbia": "europe", "ukraine": "europe", "austria": "europe",
            "belgium": "europe", "switzerland": "europe", "czech": "europe", "bulgaria": "europe", "croatia": "europe",
            "usa": "america", "canada": "america", "mexico": "latam", "brazil": "latam",
            "argentina": "latam", "colombia": "latam", "chile": "latam", "peru": "latam",
            "nigeria": "africa", "kenya": "africa", "egypt": "africa",
            "ghana": "africa",
            "australia": "oceania", "zealand": "oceania", "sydney": "oceania", "israel": "mideast", "turkey": "mideast",
            "dubai": "mideast", "emirates": "mideast", "arabia": "mideast"}
_CONTINENT = {"asia": "asia", "apac": "asia", "europe": "europe", "america": "america", "latam": "latam",
              "africa": "africa", "oceania": "oceania", "mideast": "mideast"}
_WORLD = re.compile(r"anywhere|worldwide|global|international|everywhere|world ?wide|any (country|location)|all countries")
_TZ = ((re.compile(r"\b(cet|cest|gmt ?\+ ?1|utc ?\+ ?1|eet)\b"), " europe "),
       (re.compile(r"\b(est|edt|cst|cdt|mst|mdt|pst|pdt|et|pt)\b"), " north america "))


def _region_words(text: str) -> tuple[set, set]:
    """(countries, continents) a location text names, by word: 'USA Only' -> ({usa}, {}), 'Europe, LATAM, APAC' ->
    ({}, {europe, latam, asia}). Multi-word names are glued first so 'Latin America' is not read as America
    and EMEA becomes its three regions."""
    import jobs
    t = " " + jobs._norm(text) + " "
    for pattern, glue in ((r"latin america|south america|mexico", " latam "), (r"north america", " america "),
                          (r"united states|u\. ?s\. ?a?\.?", " usa "), (r"\bemea\b", " europe mideast africa "), (r"united kingdom|u\.?k\.?", " uk "),
                          (r"middle east", " mideast ")):
        t = re.sub(pattern, glue, t)
    for pattern, hint in _TZ:
        t = pattern.sub(hint, t)
    words = set(re.findall(r"[a-z]+", t))
    continents = {_CONTINENT[w] for w in words if w in _CONTINENT}  # the alias (apac) becomes its region (asia)
    return ({w for w in words if w in _REGION and w not in continents}, continents)


def _open_to(job_location: str, want: set) -> bool:
    """Whether a remote job's region text admits the caller's location words: open to anywhere, names the place
    itself, or names its continent (the caller's country -> continent). An unknown job location counts as open."""
    import jobs
    if not want or not job_location.strip():
        return True
    if _WORLD.search(jobs._norm(job_location)):
        return True
    countries, continents = _region_words(job_location)
    if countries & want:
        return True
    mine = {r for w in want for r in (_REGION.get(w), _CONTINENT.get(w)) if r}
    if not (countries or continents):
        return True  # the job's region says nothing this module knows ("Remote", a city): treat it as open
    if not mine:
        return False  # the caller's place is not in _REGION: only a literal or worldwide match counts
    if continents & mine:
        return True
    # the job names countries only ("Spain, Poland"): open when every one of them is on the caller's continent
    return bool(countries) and all(_REGION[c] in mine for c in countries)


def _match(rows: list, query: str, location: str, searched: bool = False) -> list:
    """rows: (job, searchable text) pairs. Keep the jobs whose region admits `location` and whose text has a
    query word (jobs._words style, so "machine learning" finds "ML Engineer"). searched: the site already
    searched for the term, so a row that only matches in its description is kept too."""
    import jobs
    words, loc = jobs._words(query), jobs._words(location)
    kept = [(j, text) for j, text in rows if _open_to(j["location"], loc)]
    if words and not searched:
        kept = [(j, text) for j, text in kept if words & jobs._words(text)]
    return [j for j, _ in kept]


def _keep(rows: list, limit: int) -> list:
    """First `limit` rows, dropping duplicates by url."""
    seen, out = set(), []
    for j in rows:
        if j["url"] and j["url"] in seen:
            continue
        seen.add(j["url"])
        out.append(j)
        if len(out) >= limit:
            break
    return out


# ---------------------------------------------------------------- We Work Remotely (search page HTML)

_WWR_CARD = re.compile(r'href="(/remote-jobs/[^"?#]+)"(.*?)(?=<li\b|</ul>|$)', re.S)


def _tag(chunk: str, pattern: str) -> str:
    m = re.search(pattern, chunk, re.S)
    return m[1] if m else ""


def _wwr_date(text: str) -> str:
    """The card's age as words jobs.age_hours reads: "5d" -> "5 days ago", "3h" -> "3 hours ago"; anything else
    ("2 weeks ago") is the site's own wording and passes through."""
    m = re.fullmatch(r"(\d+)\s*([hdwm])\b.*", text.strip().lower())
    return f"{m[1]} { {'h': 'hour', 'd': 'day', 'w': 'week', 'm': 'minute'}[m[2]] }{'s' if m[1] != '1' else ''} ago" if m else text.strip()


def parse_weworkremotely_search(html: str) -> list:
    """The search page's job cards: one <li> per job with a link, title, age, company and category tags (job type,
    region). Read from the semantic class names of the card's parts, which are stable BEM names rather than hashes."""
    import jobs
    out = []
    for m in _WWR_CARD.finditer(html):
        card = m[2]
        title = _tag(card, r'__title__text">\s*(.*?)</span>')
        if not title:
            continue  # a link in the menus, not a card
        cats = [jobs._clean(c, 60) for c in re.findall(r'__category[^"]*">\s*(.*?)</p>', card, re.S)]
        types = [c for c in cats if re.search(r"full ?-?time|part ?-?time|contract|freelance|internship", c, re.I)]
        region = re.sub(r"^[\U0001F1E6-\U0001F1FF\s]+", "", (cats[-1] if cats and cats[-1] not in types else ""))
        out.append((jobs._job("weworkremotely", title, _tag(card, r"__company-name\">\s*(.*?)<"), region,
                             "https://weworkremotely.com" + m[1], _wwr_date(_tag(card, r'__date">\s*([^<]*?)\s*<')),
                             True, jtype=" ".join(types)), title + " " + _tag(card, r"__company-name\">\s*(.*?)<")))
    return out


async def weworkremotely_jobs(query: str, location: str = "", limit: int = 25, posted_within: int = 0,
                              sort: str = "date", page: int = 1) -> list:
    """We Work Remotely, from its search page (plain HTML, no login): the term searches titles, an empty term
    lists everything. The page shows no salary. No paging; posted_within/sort/page are the caller's job."""
    html = (await http(f"https://weworkremotely.com/remote-jobs/search?term={quote(query)}", timeout=20)).text
    return _finish(parse_weworkremotely_search(html), query, location, limit, sort, searched=True)


_WWR_JOB_URL = re.compile(r"https?://(?:www\.)?weworkremotely\.com/remote-jobs/[^/?#]+/?$")


def parse_weworkremotely_job(url: str, html: str) -> dict | None:
    """A We Work Remotely job page: title, company, the facts in its sidebar (posted, apply before, job type,
    category, the countries it is geo-locked to) and the description. Applying needs a free WWR account, so the
    page has no external apply link to return."""
    import jobs
    if not re.search(r"company-info__title", html):
        return None
    company = _tag(html, r'alt="([^"<]+?) is hiring a remote') or _tag(html, r'href="/company/[^"]+"[^>]*>')
    facts = [_wwr_fact(f) for f in re.findall(r'job-about__list__item[^"]*">\s*(.*?)</li>', html, re.S)]
    posted = _tag(html, r"Posted\s+(.+?)\s*</span>")
    start = re.search(r'class="lis-container__job__content__description">', html)
    body = html[start.end():] if start else ""
    desc = fetch.strip_html(body.split('lis-container__job__content__description__hr"')[0])
    return {"url": url, "title": jobs._clean(_tag(html, r'company-info__title">\s*(.*?)</h1>'), 160),
            "company": jobs._clean(company, 80), "location": next((f.split(": ", 1)[1] for f in facts if f.startswith("Country:")), ""),
            "facts": ([f"posted {posted}"] if posted else []) + [f for f in facts if not f.startswith("Posted")] + [
                "apply: on weworkremotely.com (free account needed)"], "skills": [], "desc": desc, "apply_url": ""}


def _wwr_fact(item_html: str) -> str:
    """One sidebar line as "Job type: Full-Time": the label is the bare text, then the value (in a span or link).
    The Country line loses its "(This job is GeoLocked)" note and flag emojis."""
    import jobs
    m = re.match(r"\s*([^<]*)(?:<[^>]*>)?(.*)", item_html, re.S)  # the bare label, then the value's first tag
    label, rest = m[1], m[2]
    value = fetch.strip_html(rest)
    if label.strip() == "Country":
        value = re.sub(r"[\U0001F1E6-\U0001F1FF]+\s*", ", ", value).replace("(This job is GeoLocked)", "")
        value = re.sub(r"\s+,", ",", value).strip(", ")
    return ": ".join(p for p in (jobs._clean(label, 40), jobs._clean(value, 200)) if p)


async def weworkremotely_detail(url: str) -> dict | None:
    """One We Work Remotely job page read with plain HTTP (it is server-rendered). None for any other site's URL."""
    if not _WWR_JOB_URL.match(url.split("?")[0]):
        return None
    html = (await http(url, timeout=20)).text
    return parse_weworkremotely_job(url, html)


# ---------------------------------------------------------------- Working Nomads (public JSON)

async def workingnomads_jobs(query: str, location: str = "", limit: int = 25, posted_within: int = 0,
                             sort: str = "date", page: int = 1) -> list:
    """Working Nomads' public JSON (https://www.workingnomads.com/api/exposed_jobs/): one undivided list of a few
    dozen curated jobs with company, region text, tags, category, ISO date and the description. It has no search
    or paging parameters, so the query and location are matched here."""
    import jobs
    data = (await http("https://www.workingnomads.com/api/exposed_jobs/", timeout=20)).json()
    rows = []
    for j in data if isinstance(data, list) else []:
        if not isinstance(j, dict):
            continue
        text = " ".join(str(j.get(k) or "") for k in ("title", "company_name", "tags", "category_name"))
        rows.append((jobs._job("workingnomads", j.get("title"), j.get("company_name"), j.get("location"),
                               j.get("url", ""), (j.get("pub_date") or "")[:10], True), text))
    return _finish(rows, query, location, limit, sort)


# ---------------------------------------------------------------- Jobicy (public JSON)

_MONEY = {"USD": "$", "EUR": "€", "GBP": "£", "CAD": "C$", "AUD": "A$", "INR": "₹"}


def _jobicy_salary(j: dict) -> str:
    """"123300-188100 USD yearly" as "$123k-188k/yr"; "" when the API gives no salary."""
    low, high, cur = j.get("salaryMin"), j.get("salaryMax"), j.get("salaryCurrency") or ""
    if not isinstance(low, (int, float)) or not low:
        return ""
    per = {"yearly": "yr", "monthly": "mo", "hourly": "hr", "weekly": "wk"}.get(j.get("salaryPeriod") or "", "")
    amt = lambda n: f"{n / 1000:.0f}k" if n >= 1000 else str(int(n))
    rng = amt(low) + (f"-{amt(high)}" if isinstance(high, (int, float)) and high > low else "")
    return f"{_MONEY.get(cur, cur + ' ')}{rng}{'/' + per if per else ''}"


def parse_jobicy(data: dict) -> list:
    """The API's jobs as (job, searchable text) rows: title, company, geo ("USA", "Anywhere in the World"),
    ISO date, type, salary."""
    import jobs
    rows = []
    for j in (data or {}).get("jobs", []) if isinstance(data, dict) else []:
        if not isinstance(j, dict):
            continue
        jtype = "/".join(t for t in (j.get("jobType") or []) if isinstance(t, str))
        text = " ".join([str(j.get("jobTitle") or ""), str(j.get("companyName") or ""), str(j.get("jobGeo") or ""),
                         " ".join(j.get("jobIndustry") or []), str(j.get("jobExcerpt") or "")])
        rows.append((jobs._job("jobicy", j.get("jobTitle"), j.get("companyName"), j.get("jobGeo"), j.get("url", ""),
                               (j.get("pubDate") or "")[:10], True, salary=_jobicy_salary(j), jtype=jtype), text))
    return rows


async def jobicy_jobs(query: str, location: str = "", limit: int = 25, posted_within: int = 0, sort: str = "date",
                      page: int = 1) -> list:
    """Jobicy's public v2 API (https://jobicy.com/api/v2/remote-jobs?count=50&tag=..): 50 of its newest jobs in one
    request, whole descriptions included. Its tag filter seeds the list with the query ("machine learning" brings
    ML and AI roles), and the query words are then matched on the rows here, as for the other boards. The tag list
    is loose, so a rare role can still be missing from the 50."""
    import jobs
    tag = f"&tag={quote(query)}" if query else ""
    try:
        data = (await http(f"https://jobicy.com/api/v2/remote-jobs?count=50{tag}", timeout=30)).json()
    except Exception as e:  # curl timeouts and HTTP errors alike
        raise RuntimeError(f"Jobicy's API did not answer ({type(e).__name__}). It is often slow; retry, or use "
                           f"weworkremotely or workingnomads.") from e
    specific = " ".join(sorted(jobs._words(query) - jobs._GENERIC)) or query  # "engineer" alone matches anything
    return _finish(parse_jobicy(data), specific, location, limit, sort)


def _finish(rows: list, query: str, location: str, limit: int, sort: str, searched: bool = False) -> list:
    """Shared tail of every source here: query/location matching, newest first (the sites' own order is not by
    date, and none takes a sort parameter), then the first `limit`."""
    import jobs
    out = _match(rows, query, location, searched)
    if sort == "date":
        out.sort(key=lambda j: jobs.age_hours(j["date"]) if jobs.age_hours(j["date"]) is not None else 1e9)  # unknown age last
    return _keep(out, limit)


SOURCES = {"weworkremotely": weworkremotely_jobs, "workingnomads": workingnomads_jobs, "jobicy": jobicy_jobs}
DETAIL = {"weworkremotely": weworkremotely_detail}
