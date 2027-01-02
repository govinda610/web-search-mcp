"""Global job boards that jobs.py and jobs_remote.py do not cover. Every source here reads a page or feed the site
sends to any logged-out visitor (plain HTTP through net.http; no agent Chrome, nothing filled or clicked):
 - Work at a Startup (YC): public JSON, https://www.workatastartup.com/jobs/search?q=.. (about 30 jobs, newest
   first, salary and job type on every row). A term it does not know comes back as the unfiltered list, so rows are
   matched against the query here. The job page (workatastartup_detail) is server-rendered JSON in data-page.
 - Y Combinator (ycombinator.com/jobs/role/<role>[/location]): the page's data-page JSON lists a role's jobs with
   salary, equity, experience, visa and the age of the posting. The query picks the role; no free-text search there.
 - Remote Rocketship: __NEXT_DATA__ of https://www.remoterocketship.com/remote-jobs/?jobTitle=..&page=.. (title
   search, newest first, 20 a page, external apply link on every row); remoterocketship_detail reads a job page.
 - 4 Day Week: the job cards of https://4dayweek.io/remote-jobs (50 newest) or a category page (/data-jobs, ...):
   age, company, region (remote or hybrid), salary. Its job-search page renders in the browser only.
 - Built In: the cards of https://builtin.com/jobs/remote?search=..&page=..&daysSinceUpdated=.. (data-id markers).
 - Wellfound: the Apollo state in __NEXT_DATA__ of https://wellfound.com/role/r/<role>?page=.. (company, salary,
   location, posting date). Logged out (plain HTTP and the agent Chrome alike) the role pages are still complete.
Rejected while probing: levels.fyi (its searchText filter runs in the browser, the HTML is the unfiltered list),
remote.co (bot wall for plain clients, and its cards show no company), EU Remote Jobs (cards carry no company or
date; the WordPress REST route is closed), Work at a Startup's ?query= / ?page= on /jobs (ignored server-side)."""
import html as htmllib
import json
import re
import time
from urllib.parse import quote, urlparse

from jobs_stable import check_wall
from net import http

# ---------------------------------------------------------------- shared helpers

async def _get(url: str, site: str, alternative: str):
    """GET one page of a board with plain HTTP. A failure (bot wall, timeout, HTTP error) becomes one sentence that
    names another board to try, since an LLM agent reads these errors."""
    try:
        return await http(url, timeout=20)
    except Exception as e:
        raise RuntimeError(f"{site} did not answer ({str(e)[:120]}). Try {alternative}.") from e


def _next_data(html_text: str) -> dict:
    """props.pageProps of a Next.js page's __NEXT_DATA__ script (raw JSON, so not HTML-unescaped); {} if absent."""
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html_text, re.S)
    try:
        return json.loads(m[1]).get("props", {}).get("pageProps", {}) if m else {}
    except (ValueError, AttributeError):
        return {}


def _data_page(html_text: str) -> dict:
    """props of a Y Combinator / Work at a Startup page's data-page attribute (HTML-escaped JSON); {} if absent."""
    m = re.search(r'data-page="([^"]*)"', html_text)
    try:
        return json.loads(htmllib.unescape(m[1])).get("props", {}) if m else {}
    except (ValueError, AttributeError):
        return {}


def _finish(rows: list, query: str, location: str, limit: int, sort: str, searched: bool = False) -> list:
    """Shared tail of every source: keep the rows that match the query words and are open to `location` (_fits),
    newest first, then the first `limit`. searched: the site already searched, so rows are not matched again."""
    import jobs
    words, place = jobs._words(query), jobs._words(location)
    out = [j for j, text in rows if _fits(j, text, words, place, searched)]
    if sort == "date":
        out.sort(key=_age)  # newest first, a job with no date last
    return _dedupe(out, limit)


def _age(job: dict) -> float:
    """Hours since posting; infinity for a job whose board shows no date."""
    import jobs
    hours = jobs.age_hours(job["date"])
    return hours if hours is not None else float("inf")


def _fits(job: dict, text: str, words: set, place: set, searched: bool) -> bool:
    """Whether a row is kept: it has a query word (unless the site already searched), and it is open to the
    caller's place: a remote job by its region (_open_to), a job on site only by naming the place itself."""
    import jobs
    if words and not searched and not (words & jobs._words(text)):
        return False
    if not place:
        return True
    here = bool(place & jobs._words(job["location"]))
    return (job["remote"] and _open_to(job["location"], place)) or here


def _open_to(job_location: str, place: set) -> bool:
    """Whether a remote job's region admits the caller's place, the jobs_remote._open_to way ("Asia Only" admits
    India, "Anywhere" admits everyone), with "US" read as USA."""
    import jobs_remote
    return jobs_remote._open_to(re.sub(r"\bU\.?S\.?A?\b", "USA", job_location or ""), place)


def _dedupe(rows: list, limit: int) -> list:
    """The first `limit` rows, dropping repeated urls."""
    seen, out = set(), []
    for j in rows:
        if j["url"] and j["url"] in seen:
            continue
        seen.add(j["url"])
        out.append(j)
        if len(out) >= limit:
            break
    return out


# ---------------------------------------------------------------- Work at a Startup (YC's board, public JSON)

_WAS_JOB_URL = re.compile(r"https?://(?:www\.)?workatastartup\.com/jobs/(\d+)/?(?:[?#].*)?$")


def parse_workatastartup_search(data: dict) -> list:
    """The search API's jobs as (job, searchable text) rows: title, company, location, type, salary. The API has no
    posting date and no job URL, so a row's url is the job page /jobs/<id>."""
    import jobs
    rows = []
    for j in (data or {}).get("jobs", []) if isinstance(data, dict) else []:
        if not isinstance(j, dict) or not j.get("id"):
            continue
        text = " ".join(str(j.get(k) or "") for k in ("title", "roleType", "companyName"))
        rows.append((jobs._job("workatastartup", j.get("title"), j.get("companyName"), j.get("location"),
                               f"https://www.workatastartup.com/jobs/{j['id']}", "",
                               salary=j.get("salary"), jtype=j.get("jobType")), text))
    return rows


async def workatastartup_jobs(query: str, location: str = "", limit: int = 25, posted_within: int = 0,
                              sort: str = "date", page: int = 1) -> list:
    """Work at a Startup by keyword, from its public search JSON (https://www.workatastartup.com/jobs/search?q=):
    about 30 jobs, newest first, with salary and job type. The API ignores every other parameter (and answers a
    term it does not know with its unfiltered list, which the query match here removes), so posted_within, sort and
    page are the caller's; rows carry no posting date."""
    url = "https://www.workatastartup.com/jobs/search?q=" + quote(query)
    return _finish(parse_workatastartup_search((await _get(url, "Work at a Startup", "ycombinator or builtin")).json()),
                   query, location, limit, sort)


# ---------------------------------------------------------------- Y Combinator (role pages)

YC_ROLES = {"software-engineer": ("software", "engineer", "engineering", "developer", "programming", "sde", "backend",
                                  "frontend", "fullstack", "stack", "web", "devops", "infrastructure", "mobile"),
            "science": ("data", "science", "scientist", "research", "machine", "learning", "ml", "ai", "deep"),
            "product-manager": ("product", "pm"), "designer": ("design", "designer", "ux", "ui"),
            "marketing": ("marketing", "growth"), "operations": ("operations", "ops"),
            "recruiting-hr": ("recruiting", "hr", "people"), "sales-manager": ("sales"), "support": ("support")}
YC_LOCATIONS = {"san-francisco": ("san", "francisco", "sf"), "new-york": ("new", "york", "nyc"), "los-angeles": ("la",),
                "seattle": ("seattle",), "austin": ("austin",), "chicago": ("chicago",), "india": ("india", "indian")}


def _yc_role(query: str) -> str:
    """The YC role page for a query: the role whose keywords it hits most ("data scientist" -> science, "frontend
    engineer" -> software-engineer); "" when it names none, and ycombinator_jobs then lists the latest jobs instead."""
    import jobs
    words = jobs._words(query)
    hits = [(len(words & set(keys)), role) for role, keys in YC_ROLES.items()]
    return max(hits)[1] if words and max(hits)[0] else ""


def _yc_location_path(location: str) -> str:
    """"remote" or /india or /new-york: the location pages YC's role pages have, matched on the caller's words."""
    import jobs
    words = jobs._words(location)
    if not words:
        return ""
    if "remote" in words:
        return "/remote"
    hits, slug = max((len(words & set(keys)), slug) for slug, keys in YC_LOCATIONS.items())
    return "/" + slug if hits else ""


def parse_ycombinator_jobs(html_text: str) -> list:
    """The jobPostings of a ycombinator.com/jobs page's data-page as (job, searchable text) rows: title, company,
    location, salary, equity, experience, job type with visa note, and the posting's age in the site's words
    ("4 months")."""
    import jobs
    rows = []
    for j in _data_page(html_text).get("jobPostings") or []:
        if not isinstance(j, dict) or not (j.get("title") and j.get("url")):
            continue
        rows.append((jobs._job("ycombinator", j.get("title"), j.get("companyName"), j.get("location"),
                               "https://www.ycombinator.com" + j["url"], j.get("createdAt") or "", False,
                               salary=j.get("salaryRange"), exp=j.get("minExperience") or "",
                               jtype=" · ".join(str(v) for v in (j.get("type"), j.get("visa")) if v),
                               skills=[s for s in (j.get("skills") or []) if isinstance(s, str)]),
                     " ".join(str(j.get(k) or "") for k in ("title", "roleSpecificType", "companyName", "companyOneLiner"))))
    return rows


async def ycombinator_jobs(query: str, location: str = "", limit: int = 25, posted_within: int = 0,
                           sort: str = "date", page: int = 1) -> list:
    """Y Combinator's own jobs pages by role (https://www.ycombinator.com/jobs/role/<role>[/remote|/india...]):
    the query picks the role ("data scientist" -> science, "python developer" -> software-engineer) and its words
    are then matched on every row; with no role in the query the landing page's latest jobs are listed. One page
    per role (20-40 jobs), no search, no date or sort parameters, so posted_within/sort/page are the caller's."""
    role = _yc_role(query)
    path = "/jobs/role/" + role + _yc_location_path(location) if role else "/jobs"
    html_text = (await _get("https://www.ycombinator.com" + path, "Y Combinator", "workatastartup")).text
    return _finish(parse_ycombinator_jobs(html_text), query, location, limit, sort)


# ---------------------------------------------------------------- Remote Rocketship (Next.js data)

_RRS_JOB_URL = re.compile(r"https?://(?:www\.)?remoterocketship\.com/company/([\w-]+)/jobs/([\w-]+)/?(?:[?#].*)?$")
_RRS_LEVELS = {"isEntryLevel": "entry level", "isJunior": "junior", "isMidLevel": "mid level",
               "isSenior": "senior", "isLead": "lead"}


def _rrs_url(j: dict) -> str:
    """A job's page on Remote Rocketship, built from its company slug and job slug (the API gives neither a path
    nor a host, only the external apply link)."""
    slug = (j.get("company") or {}).get("slug") or ""
    return f"https://www.remoterocketship.com/company/{slug}/jobs/{j.get('slug')}/" if slug and j.get("slug") else ""


def _rrs_salary(j: dict) -> str:
    """The salary the employer stated ("$79,370 - $134,929 per year"), else Remote Rocketship's own estimate
    marked as such ("~$62k - $112k est."), else ""."""
    stated = j.get("salaryRange")
    if isinstance(stated, dict):
        return str(stated.get("salaryHumanReadableText") or "")
    est = j.get("salaryEstimate")
    if isinstance(est, dict) and est.get("minUsd") and est.get("maxUsd"):
        return f"~${est['minUsd'] // 1000}k - ${est['maxUsd'] // 1000}k est."
    return ""


def parse_remoterocketship(data: dict) -> list:
    """initialJobOpenings of the search page as (job, searchable text) rows. The site already searched the title,
    so the text is only used for ordering and duplicates."""
    import jobs
    rows = []
    for j in (data or {}).get("initialJobOpenings") or []:
        if not isinstance(j, dict) or not j.get("roleTitle"):
            continue
        company = j.get("company") if isinstance(j.get("company"), dict) else {}
        level = next((name for flag, name in _RRS_LEVELS.items() if j.get(flag)), "")
        stack = [s for s in (j.get("techStack") or []) if isinstance(s, str)]
        remote = "remote" in str(j.get("locationType") or "").lower() or not j.get("locationType")
        rows.append((jobs._job("remoterocketship", j.get("roleTitle"), company.get("name"), j.get("location"),
                               _rrs_url(j), str(j.get("created_at") or "")[:10], remote, salary=_rrs_salary(j),
                               exp=level, jtype=j.get("employmentType"), skills=stack),
                     " ".join([str(j.get("roleTitle") or ""), str(company.get("name") or "")] + stack)))
    return rows


async def remoterocketship_jobs(query: str, location: str = "", limit: int = 25, posted_within: int = 0,
                                sort: str = "date", page: int = 1) -> list:
    """Remote Rocketship by job title (https://www.remoterocketship.com/remote-jobs/?jobTitle=..&page=..): newest
    first (the page's own order), 20 a page, every row with the external apply link on its job page. posted_within
    and sort have no URL form there (relevance is the only other order and it is not by date), so the caller
    filters by date; `location` is matched on the row's region (see _finish)."""
    url = f"https://www.remoterocketship.com/remote-jobs/?jobTitle={quote(query)}&page={max(1, int(page))}"
    html_text = (await _get(url, "Remote Rocketship", "weworkremotely")).text
    data = _next_data(html_text)
    if not data:  # a results page always embeds its list; without it the page is a wall or a new layout
        check_wall(html_text)
        raise RuntimeError("Remote Rocketship served a page with no job list (its layout may have changed)")
    return _finish(parse_remoterocketship(data), query, location, limit, sort, searched=True)


def _employees(employee_range) -> str:
    """"5001,10000" (Remote Rocketship's bracket) as "5,001-10,000 employees"; "size unknown" when absent."""
    low, _, high = str(employee_range or "").partition(",")
    return f"{int(low):,}-{int(high):,} employees" if low.isdigit() and high.isdigit() else "company size unknown"


def parse_remoterocketship_job(url: str, data: dict) -> dict | None:
    """jobOpening of a job page's __NEXT_DATA__ as a job dict: description (what the role is, needs, offers), tech
    stack, the company's site as its external apply link when the posting has no own URL."""
    import jobs
    j = data.get("jobOpening") if isinstance(data.get("jobOpening"), dict) else {}
    if not j.get("roleTitle"):
        return None
    company = j.get("company") if isinstance(j.get("company"), dict) else {}
    company_name = company.get("name") or jobs._clean(urlparse(url).path.split("/")[2].replace("-", " "))
    levels = [name for flag, name in _RRS_LEVELS.items() if j.get(flag)]
    apply_url = j.get("url") or company.get("homePageURL") or ""
    facts = [f for f in ("posted " + str(j.get("created_at") or "")[:10], j.get("employmentType"), j.get("location"),
                         _rrs_salary(j), "experience: " + ", ".join(levels) if levels else "",
                         _employees(company.get("employeeRange")),
                         "remote rocketship estimate" if not isinstance(j.get("salaryRange"), dict) and j.get("salaryEstimate")
                         else "",
                         "apply: " + apply_url if apply_url else "apply: on remoterocketship.com") if f]
    desc = "\n\n".join(p for p in (j.get("roleDescription"), j.get("roleRequirements"), j.get("benefits")) if p)
    return {"url": url, "title": jobs._clean(j.get("roleTitle"), 160), "company": jobs._clean(company_name, 80),
            "location": jobs._clean(j.get("location"), 120), "facts": facts,
            "skills": [jobs._clean(s, 30) for s in (j.get("techStack") or []) if isinstance(s, str)][:20],
            "desc": desc or j.get("jobDescriptionSummary") or "", "apply_url": apply_url}


async def remoterocketship_detail(url: str) -> dict | None:
    """One Remote Rocketship job page (plain HTML, server-rendered JSON). None for any other site's URL."""
    m = _RRS_JOB_URL.match(url)
    if not m:
        return None
    return parse_remoterocketship_job(url, _next_data((await _get(url, "Remote Rocketship", "weworkremotely")).text))


# ---------------------------------------------------------------- 4 Day Week (job cards)

_FDW_CARD = re.compile(r'<div data-testid="job-card"(.*?)(?=<div data-testid="job-card"|<div data-landing-row=|$)', re.S)
_FDW_CATEGORIES = {"data-jobs": ("data", "analyst", "analytics", "science", "scientist", "machine", "learning"),
                   "engineering-jobs": ("engineer", "engineering", "developer", "software", "python", "backend",
                                        "frontend", "fullstack", "devops")}
_FDW_AGES = {"h": "hour", "d": "day", "w": "week", "mo": "month", "y": "year"}


def _plain(html_text: str) -> str:
    """Tag-free, whitespace-collapsed text."""
    return re.sub(r"\s+", " ", htmllib.unescape(re.sub(r"<[^>]+>", " ", html_text))).strip()


def _fdw_age(text: str) -> str:
    """The card's short age as words jobs.age_hours reads: "3d" -> "3 days ago", "7mo" -> "7 months ago"."""
    m = re.fullmatch(r"(\d+)\s*(h|d|w|mo|y)", text.strip().lower())
    return f"{m[1]} {_FDW_AGES[m[2]]}{'s' if m[1] != '1' else ''} ago" if m else ""


def _fdw_category(query: str) -> str:
    """The listing page for a query: the category whose keywords it hits most, else the newest remote jobs."""
    import jobs
    words = jobs._words(query)
    hits = [(len(words & set(keys)), page) for page, keys in _FDW_CATEGORIES.items()]
    return "/" + max(hits)[1] if words and max(hits)[0] else "/remote-jobs"


def parse_fourdayweek(html_text: str) -> list:
    """The job cards of a 4dayweek.io listing as (job, searchable text) rows, read from the data-testid marker,
    the card's links and its time element rather than class names: title, company, where ("UK or Belgium" after its
    "Remote" or "Hybrid" prefix; only the first counts as remote), salary, schedule badge ("4 Day Work Week"), age."""
    import jobs
    rows = []
    for card in _FDW_CARD.findall(html_text):
        link = re.search(r'href="(/job/[^"?#]+)"[^>]*>(.*?)</a>', card, re.S)
        company = re.search(r'href="/company/[^"]+"[^>]*>(.*?)</a>\s*(.*?)</p>', card, re.S)
        age = re.search(r'<time datetime="([^"]+)"[^>]*>(.*?)</time>', card, re.S | re.I)  # the markup says dateTime
        salary = re.search(r'text-ink">\s*([^<]*?)\s*</span>', card)
        if salary and not re.search(r"[$€£]\d", salary[1]):
            salary = None  # another span of a card that shows no salary
        badge = re.search(r'data-testid="schedule-tag".*?<span>\s*([^<]*\S)\s*</span>\s*</span>', card, re.S)
        if not (link and company):
            continue
        arrangement, _, where = _plain(company[2]).strip(" ·").partition(" ·")  # "Remote · UK", "Hybrid · Turin"
        rows.append((jobs._job("fourdayweek", _plain(link[2]), _plain(company[1]), where, "https://4dayweek.io" + link[1],
                               (_fdw_age(_plain(age[2])) or age[1][:10]) if age else "", arrangement.lower() == "remote",
                               salary=_plain(salary[1]) if salary else "", jtype=_plain(badge[1]) if badge else ""),
                     _plain(card)[:300]))
    return rows


async def fourdayweek_jobs(query: str, location: str = "", limit: int = 25, posted_within: int = 0,
                           sort: str = "date", page: int = 1) -> list:
    """4 Day Week from a listing page's cards: the category the query fits (/data-jobs, /engineering-jobs) or the
    newest jobs of its remote companies (https://4dayweek.io/remote-jobs; some are hybrid), newest first, then the
    query words matched on each
    card (the category pages list analysts and coordinators too). The keyword search on this site renders in the
    browser only and ?page= is ignored, so posted_within/sort/page are the caller's."""
    html_text = (await _get("https://4dayweek.io" + _fdw_category(query), "4 Day Week", "weworkremotely")).text
    return _finish(parse_fourdayweek(html_text), query, location, limit, sort)


# ---------------------------------------------------------------- Built In (job cards, data-id markers)

_BI_CARD = re.compile(r'<div id="job-card-(\d+)"(.*?)(?=<div id="job-card-\d+"|id="search-results-bottom"|$)', re.S)
_BI_DATE = re.compile(r'class="fs-xs fw-bold bg-gray-01[^"]*"[^>]*>(.*?)</span>', re.S)
_BI_FACT = re.compile(r'class="font-barlow text-gray-04">(.*?)</span>', re.S)


def parse_builtin(html_text: str) -> list:
    """The job cards of a Built In listing as (job, searchable text) rows. Every field hangs on a marker that
    survives restyling: data-id="company-title", data-id="job-card-title" (with the job url in data-alias), the
    posted label ("3 Days Ago", "Reposted 4 Months Ago", "An Hour Ago") and the gray fact spans (work arrangement,
    place, level; a job open in several places keeps them in a tooltip)."""
    import jobs
    rows = []
    for _, card in _BI_CARD.findall(html_text):
        link = re.search(r'data-id="job-card-title"[^>]*data-alias="([^"]+)"[^>]*>(.*?)</a>', card, re.S)
        company = re.search(r'data-id="company-title"[^>]*>(.*?)</a>', card, re.S)
        if not (link and company):
            continue
        age = _BI_DATE.search(card)
        facts = [_plain(f) for f in _BI_FACT.findall(card)]
        if age:
            posted = re.sub(r"^reposted\s+", "", _plain(age[1]), flags=re.I)
        else:
            posted = ""
        posted = {"an hour ago": "1 hour ago"}.get(posted.lower(), posted)
        # fact spans in order: work arrangement, (place), level; a job with several places lists them in a tooltip
        rest = facts[1:]
        level = next((f for f in rest if re.search(r"level|leader|hourly", f, re.I)), "")
        place = next((f for f in rest if f != level), "")
        places = re.search(r'data-bs-title="([^"]*text-truncate[^"]*)"', card)
        remote = bool(facts and "remote" in facts[0].lower())
        rows.append((jobs._job("builtin", _plain(link[2]), _plain(company[1]),
                               place or (_plain(htmllib.unescape(places[1])) if places else ""),
                               "https://builtin.com" + link[1], posted, remote, exp=level),
                     _plain(card)[:300]))
    return rows


async def builtin_jobs(query: str, location: str = "", limit: int = 25, posted_within: int = 0, sort: str = "date",
                       page: int = 1) -> list:
    """Built In's remote jobs by keyword (https://builtin.com/jobs/remote?search=..&page=..&daysSinceUpdated=..):
    server-rendered cards, 25 a page, newest first, posted_within in days on the site. Its results lean to the
    country the request comes from (India here), so `location` is matched on each row's place as well."""
    url = f"https://builtin.com/jobs/remote?search={quote(query)}&page={max(1, int(page))}"
    if posted_within:
        url += f"&daysSinceUpdated={int(posted_within)}"
    return _finish(parse_builtin((await _get(url, "Built In", "weworkremotely")).text), query, location, limit, sort,
                   searched=True)


# ---------------------------------------------------------------- Wellfound (Apollo state in __NEXT_DATA__)

_WF_ROLE = {"data-scientist": ("data", "scientist", "science"), "ml-engineer": ("machine", "learning", "ml"),
            "data-engineer": ("data", "engineer", "analytics", "pipeline"), "software-engineer": ("software", "engineer",
             "developer", "programming", "sde", "backend", "frontend", "fullstack", "stack", "python"),
            "ai-engineer": ("ai", "llm", "genai"), "product-manager": ("product", "pm"), "designer": ("design", "ux", "ui"),
            "marketing": ("marketing", "growth"), "sales": ("sales"), "devops": ("devops", "infrastructure", "sre")}


def _wf_role(query: str) -> str:
    """The Wellfound role page for a query: the role whose keywords it hits most; "" (every remote role, filtered
    here) when the query names none of them."""
    import jobs
    words = jobs._words(query)
    hits = [(len(words & set(keys)), role) for role, keys in _WF_ROLE.items()]
    return max(hits)[1] if words and max(hits)[0] else ""


def _wf_iso(stamp) -> str:
    """liveStartAt (unix seconds) as an ISO date; "" when missing."""
    return time.strftime("%Y-%m-%d", time.gmtime(stamp)) if isinstance(stamp, (int, float)) else ""


def parse_wellfound(data: dict) -> list:
    """The Apollo cache of a Wellfound role page as (job, searchable text) rows. Each startup lists its jobs, each
    with title, salary ("$72k – $120k"), location names, remote regions and posting date. Logged out the page
    shows the same listings; applying needs an account, so there is no external apply link to return."""
    import jobs
    cache = data.get("apolloState")
    state = cache.get("data") if isinstance(cache, dict) else None
    state = state if isinstance(state, dict) else {}
    jobs_by_id = {v.get("id"): v for v in state.values() if isinstance(v, dict) and v.get("__typename") == "JobListingSearchResult"}
    rows = []
    for company in state.values():
        if not isinstance(company, dict) or company.get("__typename") != "StartupResult":
            continue
        for ref in company.get("highlightedJobListings") or []:
            j = jobs_by_id.get(str(ref.get("__ref", "")).split(":")[-1]) if isinstance(ref, dict) else None
            if not j or not j.get("title"):
                continue
            places = ", ".join(j.get("locationNames") or [])
            if j.get("remote"):
                regions = ", ".join(j.get("acceptedRemoteLocationNames") or [])
                places = "Remote" + (f" ({regions})" if regions else "") + (f" · {places}" if places else "")
            exp = f"{j['yearsExperienceMin']}+ years" if isinstance(j.get("yearsExperienceMin"), int) else ""
            rows.append((jobs._job("wellfound", j.get("title"), company.get("name"), places,
                                   f"https://wellfound.com/jobs/{j['id']}-{j.get('slug') or ''}",
                                   _wf_iso(j.get("liveStartAt")), bool(j.get("remote")), salary=j.get("compensation"),
                                   exp=exp, jtype=j.get("jobType")),
                         f"{j.get('title')} {company.get('name')} {company.get('highConcept')}"))
    return rows


async def wellfound_jobs(query: str, location: str = "", limit: int = 25, posted_within: int = 0, sort: str = "date",
                         page: int = 1) -> list:
    """Wellfound's remote jobs by role (https://wellfound.com/role/r/<role>?page=N): the query picks the role
    ("data scientist" -> data-scientist; no known role -> every remote role, matched here), newest first, 20
    companies' jobs a page. posted_within and sort have no URL form there, so the caller filters by date."""
    known, role = _wf_role(query), _wf_role(query) or "all"
    url = f"https://wellfound.com/role/r/{role}?page={max(1, int(page))}"
    html_text = (await _get(url, "Wellfound", "weworkremotely")).text
    return _finish(parse_wellfound(_next_data(html_text)), query, location, limit, sort, searched=bool(known))


# ---------------------------------------------------------------- one YC job in full (two page shapes)

_YC_JOB_URL = re.compile(r"https?://(?:www\.)?ycombinator\.com/companies/[\w-]+/jobs/[\w-]+/?(?:[?#].*)?$")


def _yc_facts(j: dict, extra: list) -> list:
    """The short facts a YC job page shows, each only when present: salary, equity, experience, job type, visa,
    the posting's age in the site's words ("posted 4 months ago"), then the caller's `extra` lines."""
    import jobs
    out = [f"{label}: {jobs._clean(j.get(key), 80)}" for label, key in (
        ("salary", "salaryRange"), ("equity", "equityRange"), ("experience", "minExperience")) if j.get(key)]
    out += [jobs._clean(v, 120) for v in (j.get("type") or j.get("jobType"), j.get("visa")) if v]
    if j.get("createdAt"):
        out.append(f"posted {j['createdAt']} ago")
    return out + [f for f in extra if f]


def _company_line(company: dict) -> str:
    """One fact line about the hiring startup: YC batch, website, team size, industry."""
    website = re.sub(r"^https?://(www\.)?", "", str(company.get("url") or company.get("website") or ""))
    size = company.get("teamSize") or company.get("team_size")
    return "company: " + " · ".join(str(x) for x in (company.get("batch") or company.get("batch_name"), website,
                                                     f"{size} people" if size else "", company.get("industry")) if x)


def _yc_desc(text: str) -> str:
    """A YC job description with its paragraph and list breaks kept: markdown on ycombinator.com is only tidied up,
    the html of Work at a Startup gets one line per paragraph or list item."""
    text = str(text or "")
    if re.search(r"<[a-z][^>]*>", text):
        text = re.sub(r"(?s)<(script|style)\b.*?</\1>", " ", text)
        text = re.sub(r"(?i)<(?:/?(?:div|li|p|tr|h[1-6]|section|article|ul|ol|table)\b[^>]*|br\s*/?)>", "\n", text)
        text = htmllib.unescape(re.sub(r"<[^>]+>", " ", text))
    lines = [re.sub(r"[ \t\r]+", " ", line).strip(" •") for line in text.split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _yc_job_dict(url: str, j: dict, company: dict, description: str) -> dict | None:
    """Both YC job pages as one job dict. Applying goes through a YC account on the page itself, so there is no
    external apply link to return (apply_url is "")."""
    import jobs
    if not (j.get("title") and company.get("name")):
        return None
    facts = _yc_facts(j, [j.get("location"), _company_line(company), "apply: on the page (free YC account needed)"])
    return {"url": url, "title": jobs._clean(j.get("title"), 160), "company": jobs._clean(company.get("name"), 80),
            "location": jobs._clean(j.get("location"), 120), "facts": facts,
            "skills": [jobs._clean(s, 30) for s in (j.get("skills") or []) if isinstance(s, str)][:20],
            "desc": _yc_desc(description), "apply_url": ""}


def parse_workatastartup_job(url: str, props: dict) -> dict | None:
    """props of a workatastartup.com/jobs/<id> page (JobDetailV2Page): the job, the startup, description and
    interview process. None when the page is not a job."""
    j = props.get("job") if isinstance(props.get("job"), dict) else {}
    company = props.get("company") if isinstance(props.get("company"), dict) else {}
    desc = "\n\n".join(t for t in (_yc_desc(j.get("descriptionHtml") or ""), _yc_desc(j.get("interviewProcessHtml") or "")) if t)
    return _yc_job_dict(url, j, company, desc)


def parse_ycombinator_job(url: str, props: dict) -> dict | None:
    """props of a ycombinator.com/companies/<slug>/jobs/<id-slug> page (WaasShowJobPage): the job (markdown
    description) and the startup. None when the page is not a job."""
    j = props.get("job") if isinstance(props.get("job"), dict) else {}
    company = props.get("company") if isinstance(props.get("company"), dict) else {}
    return _yc_job_dict(url, j, company, j.get("description") or "")


async def workatastartup_detail(url: str) -> dict | None:
    """One Work at a Startup job page (server-rendered JSON in its data-page). None for any other site's URL."""
    if not _WAS_JOB_URL.match(url):
        return None
    return parse_workatastartup_job(url, _data_page((await _get(url, "Work at a Startup", "ycombinator")).text))


async def ycombinator_detail(url: str) -> dict | None:
    """One Y Combinator job page (server-rendered JSON in its data-page). None for any other site's URL."""
    if not _YC_JOB_URL.match(url):
        return None
    return parse_ycombinator_job(url, _data_page((await _get(url, "Y Combinator", "workatastartup")).text))


SOURCES = {"workatastartup": workatastartup_jobs, "ycombinator": ycombinator_jobs,
           "remoterocketship": remoterocketship_jobs, "fourdayweek": fourdayweek_jobs, "builtin": builtin_jobs,
           "wellfound": wellfound_jobs}
DETAIL = {"workatastartup.com": workatastartup_detail, "ycombinator.com": ycombinator_detail,
          "remoterocketship.com": remoterocketship_detail}
