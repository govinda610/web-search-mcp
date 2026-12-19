"""Freelance / contract job boards and AI-expert gigs that jobs.py does not cover. Extraction follows the
stability rule per site: a public JSON API (freelancer.com's REST API), JSON embedded in the page
(__NEXT_DATA__ on truelancer and alignerr), and server-rendered DOM text only where nothing else exists
(upwork job tiles carry stable data-test attributes and guru.com's records are plain server HTML - no JSON
API or embedded state on either, so DOM text is the only source; parsing keys off data-* attributes and
stable link shapes, never CSS class names).
Working sources: upwork, freelancer, guru, truelancer, alignerr.
Rejected while probing: toptal publishes no public listings (its "jobs" page is a join form); topcoder's
challenge API returns 404 for every query shape tried; braintrust (app.usebraintrust.com) 403s without a
session; mercor, contra and turing are JS shells whose listings load through client-side app APIs; arc.dev
embeds a single job in __NEXT_DATA__, the rest load client-side; gun.io and twine.net render listings
client-side and have no public API (twine's /api/jobs 404s); micro1's jobs page carries only
WebSite/Corporation JSON-LD, no postings; outlier.ai and dataannotation.tech 404 on their listing URLs;
kaggle needs an API key (none found on this machine), so its competitions are skipped.
Anonymous marketplaces: upwork, freelancer, guru and truelancer do not show the client's name on search
results, so `company` is empty on those rows; alignerr posts every gig under its own name.
"""
import json
import re
import time
from urllib.parse import quote, urlparse

import net
from jobs_stable import check_wall


def _strip(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", s)).strip()


def _ld_jobs(html: str):
    """The page's __NEXT_DATA__ props, or None when it carries none."""
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html or "", re.DOTALL)
    try:
        return json.loads(m.group(1))["props"]["pageProps"] if m else None
    except ValueError:
        return None


# ---------------------------------------------------------------- upwork

def _up_search_url(query: str, posted_within: int, sort: str, page: int) -> str:
    u = "https://www.upwork.com/nx/search/jobs/?q=" + quote(query)
    if sort in ("date", "recency", "newest"):
        u += "&sort=recency"
    if posted_within:  # upwork only takes one of 1, 3, 7, 14, 30 days
        days = min((1, 3, 7, 14, 30), key=lambda d: abs(d - posted_within))
        u += f"&t={days}"
    if page > 1:
        u += f"&page={page}"
    return u


def _up_tiles(html: str) -> list:
    return re.findall(r"<article [^>]*data-ev-job-uid.*?</article>", html, re.DOTALL)


def _up_tile(block: str) -> dict | None:
    """One search tile: date, title, link, type, budget and skill tokens from its data-test attributes."""
    d = re.search(r'data-test="job-pubilshed-date"><span>([^<]+)<', block)
    anchor = re.search(r'<a\b([^>]*data-test="job-tile-title-link"[^>]*)>(.*?)</a>', block, re.DOTALL)
    if not anchor:
        return None
    href = re.search(r'href="(/jobs/[^"]+)"', anchor.group(1))
    if not href:
        return None
    label = re.search(r'data-test="job-type-label"><strong>([^<]+)<', block)
    jtype, salary = "", ""
    hourly = re.match(r"\s*Hourly:\s*\$?([\d.,]+)\s*-\s*\$?([\d.,]+)", label.group(1)) if label else None
    if hourly:
        jtype, salary = "hourly", f"${hourly.group(1)}-${hourly.group(2)}/hr"
    else:
        jtype = label.group(1).strip().lower() if label else ""
        fixed = re.search(r'Est\. budget:</strong><strong[^>]*>\$?([\d.,]+)', block)
        salary = f"${fixed.group(1)}" if fixed else ""
    exp = re.search(r'data-test="experience-level"><strong>([^<]+)<', block)
    return {"date": d.group(1) if d else "", "url": "https://www.upwork.com" + href.group(1).split("?")[0],
            "title": _strip(anchor.group(2)), "salary": salary, "jtype": jtype,
            "exp": exp.group(1) if exp else "",
            "skills": [t.strip() for t in re.findall(r'data-test="token"[^>]*>(?:<span[^>]*>)?([^<]+)', block)]}


async def upwork_jobs(query, location="", limit=25, posted_within=0, sort="date", page=1) -> list:
    """Upwork job search, read from the server-rendered tiles of the search page (DOM text: upwork has no
    public JSON API and no embedded state; the tiles carry stable data-test attributes). sort=date becomes
    upwork's recency order; posted_within snaps to upwork's 1/3/7/14/30-day filter; page maps 1:1."""
    import jobs
    r = await net.http(_up_search_url(query, posted_within, sort, page), timeout=25)
    check_wall(r.text)
    out = []
    for block in _up_tiles(r.text):
        t = _up_tile(block)
        if not t or not t["title"]:
            continue
        out.append(jobs._job("upwork", t["title"], "", location, t["url"], t["date"], bool(location),
                             salary=t["salary"], exp=t["exp"], jtype=t["jtype"], skills=t["skills"]))
        if len(out) >= limit:
            break
    return out


async def upwork_detail(url):
    """The JSON-LD JobPosting embedded in an upwork job page (jobs_structured.jobposting). None when the url
    is not an upwork job page."""
    import jobs_structured
    host = urlparse(url).hostname or ""
    if "upwork.com" not in host or "/jobs/" not in url:
        return None
    r = await net.http(url, timeout=25)
    return jobs_structured.jobposting(r.text)


# ---------------------------------------------------------------- freelancer

async def freelancer_jobs(query, location="", limit=25, posted_within=0, sort="date", page=1) -> list:
    """freelancer.com's public REST API (no key): the role is looked up as Freelancer skills (jobs/search), then the
    open projects with those skills, newest first. posted_within has no API parameter; page maps to offset."""
    import jobs
    lim = max(1, min(limit, 50))
    url = (f"https://www.freelancer.com/api/projects/0.1/projects/active/?limit={lim}&offset={(page - 1) * lim}"
           "&jobs=true&sort_field=time_updated")
    if query:  # its full-text `query` is ignored now; projects are found by skill, so the role becomes skill ids
        found = []
        field = re.sub(r"\b(senior|junior|lead|staff|expert|freelance|engineer|developer|specialist|consultant)\b", "",
                       query.lower().replace("scientist", "science").replace("analyst", "analysis")).strip()
        for name in dict.fromkeys(x for x in (query, " ".join(field.split())) if x):  # "data scientist" is the skill "Data Science"
            found = (await net.http("https://www.freelancer.com/api/projects/0.1/jobs/search/?job_names[]=" + quote(name),
                                    timeout=20)).json().get("result") or []
            if found:
                break
        if not found:
            return []
        url += "".join(f"&jobs[]={j['id']}" for j in found[:5])
    r = await net.http(url, timeout=20)
    out = []
    for p in (json.loads(r.text).get("result", {}).get("projects") or []):
        budget = p.get("budget") or {}
        cur = (p.get("currency") or {}).get("code") or "$"
        hourly = p.get("type") == "hourly"
        salary = ""
        if budget.get("minimum") is not None:
            salary = f"{cur} {budget.get('minimum', '?')}-{budget.get('maximum', '?')}" + ("/hr" if hourly else "")
        skills = [str(j.get("name", "")) for j in p.get("jobs") or [] if isinstance(j, dict)]
        out.append(jobs._job("freelancer", p.get("title"), "", location, "https://www.freelancer.com/projects/"
                             + str(p.get("seo_url", "")).lstrip("/"),
                             time.strftime("%Y-%m-%d", time.gmtime(p["submitdate"])) if p.get("submitdate") else "",
                             bool(location), salary=salary, jtype="hourly" if hourly else "fixed", skills=skills))
        if len(out) >= limit:
            break
    return out


# ---------------------------------------------------------------- guru

async def guru_jobs(query, location="", limit=25, posted_within=0, sort="date", page=1) -> list:
    """Guru.com's newest jobs (its keyword search ignores the words, so jobs.py keeps the rows naming the role), read from
    the server-rendered record blocks of the search page (DOM text: guru has no public JSON API and no embedded state). posted_within/sort are not offered by the search page and
    are ignored; page maps 1:1."""
    import jobs
    u = "https://www.guru.com/d/jobs/?q=" + quote(query)  # the newest jobs: its ?q= is ignored, jobs.py keeps the role's
    if page > 1:
        u += f"&page={page}"
    r = await net.http(u, timeout=25)
    out = []
    for block in re.findall(r'<div class="record jobRecord" data-gid.*?(?=<div class="record jobRecord|'
                            r'<div id="load_more_job"|$)', r.text, re.DOTALL):
        title = re.search(r'jobRecord__title[^>]*>\s*<a [^>]*href="(/jobs/[^"]+)"[^>]*>([^<]+)<', block)
        if not title:
            continue
        posted = re.search(r"Posted\s*<strong>([^<]+)</strong>", block)
        budget = re.search(r'jobRecord__budget">\s*<strong>([^<]+)</strong>(?:.*?<strong>([^<]+)</strong>)?',
                           block, re.DOTALL)
        skills = re.findall(r'href="/d/jobs/c/[^"]+/skill/([^"/]+)/"', block)
        out.append(jobs._job("guru", title.group(2), "", location, "https://www.guru.com" + title.group(1).split("&")[0],
                             posted.group(1) if posted else "", bool(location),
                             salary=_strip(budget.group(2)) if budget else "",
                             jtype=_strip(budget.group(1)).lower() if budget else "",
                             skills=[s.replace("-", " ").title() for s in skills]))
        if len(out) >= limit:
            break
    return out


async def guru_detail(url):
    """The JSON-LD JobPosting embedded in a guru job page. None when the url is not one."""
    import jobs_structured
    host = urlparse(url).hostname or ""
    if "guru.com" not in host or "/jobs/" not in url:
        return None
    r = await net.http(url, timeout=20)
    return jobs_structured.jobposting(r.text)


# ---------------------------------------------------------------- truelancer

async def truelancer_jobs(query, location="", limit=25, posted_within=0, sort="date", page=1) -> list:
    """Truelancer job search. The search page embeds its results as JSON in __NEXT_DATA__ - no API, no DOM
    parsing. The site shows no budget on the listing JSON (its `budget` field is a numeric code), so rows
    carry no salary; posted_within/sort are not offered and are ignored; page maps 1:1."""
    import jobs
    u = "https://www.truelancer.com/freelance-jobs?search=" + quote(query)
    if page > 1:
        u += f"&page={page}"
    r = await net.http(u, timeout=25)
    props = _ld_jobs(r.text)
    if props is None:  # the results page always embeds its list: without it, a wall or a new layout
        check_wall(r.text)
        raise RuntimeError("Truelancer served a page with no job list (its layout may have changed)")
    props = props or {}
    projects = ((props.get("data") or {}).get("projects") or {}).get("data") or []
    out = []
    for p in projects:
        city = (p.get("city") or "").strip()
        country = (p.get("countryObj") or {}).get("name", "") if isinstance(p.get("countryObj"), dict) else ""
        out.append(jobs._job("truelancer", p.get("title"), "", location or ", ".join(x for x in (city, country) if x),
                             p.get("link", ""), (p.get("created_at") or "")[:10], bool(p.get("addon_location")),
                             jtype=(p.get("jobTypeName") or "").lower(),
                             skills=[str(s.get("name", "")) for s in p.get("skills") or [] if isinstance(s, dict)]))
        if len(out) >= limit:
            break
    return out


# ---------------------------------------------------------------- alignerr

async def alignerr_jobs(query, location="", limit=25, posted_within=0, sort="date", page=1) -> list:
    """Alignerr (AI model-training gigs). The jobs page embeds its whole listing (about 60 jobs, no dates) as
    JSON in __NEXT_DATA__ - there is no query API, so the query words are matched locally against title,
    description and category, falling back to the whole (small, all-AI) listing when nothing matches;
    posted_within/sort/page have nothing to act on."""
    import jobs
    r = await net.http("https://www.alignerr.com/jobs", timeout=25)
    rows = (getattr(_ld_jobs(r.text), "get", lambda *_: None)("initialJobs")) or []
    words = [w for w in re.findall(r"[a-z0-9]+", query.lower()) if len(w) > 1]
    out = []
    hits = []
    for p in rows:
        blob = " ".join(str(p.get(k, "")).lower() for k in ("title", "description", "category"))
        if words and any(w in blob for w in words):
            hits.append(p)
    # the blurbs are short and often keyword-free; every gig is AI-expert work, so an unmatched query falls
    # back to the whole (small) listing rather than nothing
    for p in (hits or rows):
        out.append(jobs._job("alignerr", p.get("title"), "Alignerr", location or str(p.get("location") or "Remote"),
                             "https://www.alignerr.com" + str(p.get("applyUrl") or ""), "", True,
                             salary=str(p.get("pay") or ""), jtype="hourly" if "/hr" in str(p.get("pay") or "") else "",
                             skills=[str(p.get("category") or "")]))
        if len(out) >= limit:
            break
    return out


SOURCES = {"upwork": upwork_jobs, "freelancer": freelancer_jobs, "guru": guru_jobs,
           "truelancer": truelancer_jobs, "alignerr": alignerr_jobs}
DETAIL = {"upwork.com": upwork_detail, "guru.com": guru_detail}
FREELANCE = ["upwork", "freelancer", "truelancer", "alignerr"]  # guru: by name only (mostly design/admin gigs)
