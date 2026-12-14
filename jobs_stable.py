"""Structured-data readers for the large job boards and two salary sites.

LinkedIn's guest endpoints and Glassdoor's streamed Next.js props use plain HTTP. Indeed reads its Mosaic object in
Chrome; Naukri captures the search API response its signed-out page makes (a direct API request triggers reCAPTCHA).
No reader clicks, applies, logs in, or writes to a site. Search rows use jobs._job's common contract.
"""
import asyncio
import contextlib
import html as htmllib
import json
import os
import re
from urllib.parse import quote, urlparse

import chrome
import fetch
from net import http


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")


def _html_text(value: str) -> str:
    """HTML markup to readable text without depending on presentation classes or a third-party parser."""
    value = re.sub(r"<(?:script|style)\b[^>]*>.*?</(?:script|style)>", "", value or "", flags=re.S | re.I)
    value = re.sub(r"<br\s*/?>|</(?:p|div|li|h[1-6])>", "\n", value, flags=re.I)
    value = re.sub(r"<li\b[^>]*>", "• ", value, flags=re.I)
    value = htmllib.unescape(re.sub(r"<[^>]+>", " ", value))
    value = re.sub(r"[ \t]+", " ", re.sub(r"\n\s*\n+", "\n\n", value)).strip()
    return "\n".join(line.strip() for line in value.splitlines())


def _next_data(html_text: str) -> dict:
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html_text or "", re.S)
    try:
        return json.loads(m[1]).get("props", {}).get("pageProps", {}) if m else {}
    except (ValueError, AttributeError):
        return {}


# ---------------------------------------------------------------- LinkedIn guest HTML (ids in data-entity-urn)

def _element(html_text: str, class_name: str) -> str:
    m = re.search(rf'<(\w+)\b[^>]*class="[^"]*\b{re.escape(class_name)}\b[^"]*"[^>]*>(.*?)</\1>',
                  html_text or "", re.S)
    return _html_text(m[2]) if m else ""


def parse_linkedin_guest(html_text: str) -> list:
    import jobs
    out = []
    cards = re.findall(r'<div\b[^>]*data-entity-urn="urn:li:jobPosting:(\d+)"[^>]*>(.*?)(?=<div\b[^>]*data-entity-urn=|\Z)',
                       html_text or "", re.S)
    for job_id, card in cards:
        posted = re.search(r'<time\b[^>]*datetime="([^"]+)"', card)
        out.append(jobs._job("linkedin_guest", _element(card, "base-search-card__title"),
                             _element(card, "base-search-card__subtitle"),
                             _element(card, "job-search-card__location"),
                             f"https://www.linkedin.com/jobs/view/{job_id}/", posted[1] if posted else ""))
    return out


async def linkedin_guest_jobs(query: str, location: str = "", limit: int = 25, posted_within: int = 0,
                              sort: str = "date", page: int = 1) -> list:
    """Logged-out LinkedIn search, 25 cards a page. Site-supported freshness, date sort and start offset."""
    url = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search?keywords=" + quote(query)
    url += "&location=" + quote(location)
    if posted_within:
        url += f"&f_TPR=r{int(posted_within) * 86400}"
    if sort == "date":
        url += "&sortBy=DD"
    url += f"&start={max(0, page - 1) * 25}"
    return parse_linkedin_guest((await http(url, timeout=25)).text)[:limit]


def parse_linkedin_guest_detail(html_text: str, url: str) -> dict:
    facts = []
    for label, value in re.findall(r'<h3\b[^>]*description__job-criteria-subheader[^>]*>(.*?)</h3>\s*'
                                   r'<span\b[^>]*description__job-criteria-text[^>]*>(.*?)</span>',
                                   html_text or "", re.S):
        facts.append(f"{_html_text(label)}: {_html_text(value)}")
    posted = _element(html_text, "posted-time-ago__text")
    if posted:
        facts.insert(0, posted)
    desc = re.search(r'<div\b[^>]*class="[^"]*show-more-less-html__markup\b[^"]*"[^>]*>(.*?)</div>',
                     html_text or "", re.S)
    flavors = re.findall(r'<span\b[^>]*class="[^"]*topcard__flavor[^"]*"[^>]*>(.*?)</span>', html_text or "", re.S)
    location = _html_text(flavors[1]) if len(flavors) > 1 else ""
    return {"title": _element(html_text, "top-card-layout__title"),
            "company": _element(html_text, "topcard__org-name-link"), "location": location,
            "facts": facts, "skills": [], "desc": _html_text(desc[1]) if desc else "", "apply_url": "", "url": url}


async def linkedin_guest_detail(url: str) -> dict | None:
    m = re.match(r"https?://(?:[\w-]+\.)?linkedin\.com/jobs/view/(?:[^/?#]*-)?(\d+)", url or "")
    if not m:
        return None
    api = f"https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{m[1]}"
    return parse_linkedin_guest_detail((await http(api, timeout=25)).text, url)


# ---------------------------------------------------------------- Indeed Mosaic JSON

_INDEED_MOSAIC_JS = """() => JSON.stringify(window.mosaic?.providerData?.['mosaic-provider-jobcards'] || null)"""


def parse_indeed_json(data: dict, host: str = "in.indeed.com") -> list:
    import jobs
    model = (data or {}).get("metaData", {}).get("mosaicProviderJobCardsModel", {})
    out = []
    for r in model.get("results") or []:
        if not isinstance(r, dict) or not r.get("jobkey"):
            continue
        snippet = r.get("salarySnippet") or {}
        salary = snippet.get("text") or snippet.get("salaryText") or ""
        if not salary and snippet.get("salaryTextFormatted") not in (False, None, ""):
            salary = str(snippet["salaryTextFormatted"])
        skills = (r.get("jobSeekerMatchSummaryModel") or {}).get("sortedMatchingEntityDisplayText") or []
        types = r.get("jobTypes") or []
        jtype = ", ".join(x.get("label", x) if isinstance(x, dict) else str(x) for x in types)
        if not jtype:
            attrs = r.get("taxoAttributes") or []
            jtype = ", ".join(a.get("value", "") for a in attrs if isinstance(a, dict) and a.get("key") == "CF3CP")
        out.append(jobs._job("indeed_json", r.get("displayTitle") or r.get("normTitle"), r.get("company"),
                             r.get("formattedLocation") or r.get("jobLocationCity"),
                             f"https://{host}/viewjob?jk={r['jobkey']}", r.get("formattedRelativeTime", ""),
                             r.get("remoteLocation"), salary=salary, jtype=jtype, skills=skills))
    return out


async def indeed_json_jobs(query: str, location: str = "", limit: int = 25, posted_within: int = 0,
                           sort: str = "date", page: int = 1) -> list:
    import jobs
    host = os.environ.get("INDEED_DOMAIN", "in.indeed.com")
    url = f"https://{host}/jobs?q={quote(query)}&l={quote(location)}"
    if posted_within:
        url += f"&fromage={int(posted_within)}"
    if sort == "date":
        url += "&sort=date"
    if page > 1:
        url += f"&start={(page - 1) * 10}"
    text = await jobs._render_rows(url, _INDEED_MOSAIC_JS, 5, 1)  # passes a Cloudflare check once, then reads again
    data = json.loads(text or "null")
    if not data:  # a results page always carries the data, even with no jobs: this was the bot check, still standing
        raise RuntimeError(f"{host} showed a bot check (Cloudflare) that didn't clear; it often blocks datacenter "
                           "addresses. Try again later or use the other boards.")
    return parse_indeed_json(data, host)[:limit]


# JSON-LD is schema.org JobPosting, not a CSS/DOM reader. It also works for Naukri and Glassdoor details.
_JOB_SCHEMA_JS = """() => {
 for (const s of document.querySelectorAll('script[type="application/ld+json"]')) {
  try {const d=JSON.parse(s.textContent); const a=Array.isArray(d)?d:(d['@graph']||[d]);
   const j=a.find(x=>x && x['@type']==='JobPosting'); if(j)return JSON.stringify(j);} catch(e) {}
 } return '';
}"""


def _ld_text(value) -> str:
    """Schema.org values can be text, {name: text}, or lists of either."""
    if isinstance(value, list):
        return ", ".join(dict.fromkeys(x for item in value if (x := _ld_text(item))))
    if isinstance(value, dict):
        return _ld_text(value.get("name") or value.get("@value") or "")
    return str(value) if value is not None else ""


def parse_schema_detail(raw: dict, url: str) -> dict:
    loc = raw.get("jobLocation") or {}
    if isinstance(loc, list):
        loc = loc[0] if loc else {}
    address = loc.get("address") or {} if isinstance(loc, dict) else {}
    if isinstance(address, list):
        address = address[0] if address else {}
    location = ", ".join(x for k in ("addressLocality", "addressRegion", "addressCountry")
                         if (x := _ld_text(address.get(k)))) if isinstance(address, dict) else ""
    org = raw.get("hiringOrganization") or {}
    salary = raw.get("baseSalary") or {}
    value = salary.get("value") or {} if isinstance(salary, dict) else {}
    facts = []
    if raw.get("datePosted"):
        facts.append("posted " + raw["datePosted"])
    if raw.get("employmentType"):
        facts.append(_ld_text(raw["employmentType"]))
    if isinstance(value, dict) and (value.get("minValue") or value.get("value")):
        lo, hi = value.get("minValue"), value.get("maxValue")
        amount = f"{lo}–{hi}" if lo and hi else str(value.get("value") or lo)
        facts.append("salary " + " ".join(str(x) for x in (salary.get("currency"), amount,
                                                           value.get("unitText")) if x))
    return {"title": raw.get("title", ""), "company": org.get("name", "") if isinstance(org, dict) else str(org),
            "location": location or raw.get("jobLocationType", ""), "facts": facts, "skills": [],
            "desc": _html_text(raw.get("description", "")), "apply_url": "", "url": url}


async def _schema_chrome(url: str, clean: bool = False) -> dict:
    import jobs
    if clean:
        async with jobs._chrome_lock:
            text = await chrome.render_clean(url, _JOB_SCHEMA_JS, settle=5)
    else:
        async with jobs._chrome_lock:
            _, _, text = await chrome.render(url, timeout=45, retry_hint="call jobs_search again", settle=5,
                                             js=_JOB_SCHEMA_JS)
    if not text:
        raise RuntimeError("The job page exposed no schema.org JobPosting; it may have expired or hit a bot wall.")
    return parse_schema_detail(json.loads(text), url)


async def indeed_json_detail(url: str) -> dict | None:
    if not re.match(r"https?://(?:[\w-]+\.)?indeed\.com/(?:viewjob|job/|rc/clk)", url or ""):
        return None
    return await _schema_chrome(url)


# ---------------------------------------------------------------- Naukri: capture the browser's own API response

def _naukri_url(query: str, location: str, posted_within: int, sort: str, page: int) -> str:
    url = "https://www.naukri.com/" + (_slug(query) or "jobs") + "-jobs"
    if location:
        url += "-in-" + _slug(location)
    if page > 1:
        url += f"-{page}"
    params = []
    if posted_within:
        params.append(f"jobAge={int(posted_within)}")
    if sort == "date":
        params.append("sort=f")
    return url + (("?" + "&".join(params)) if params else "")


async def _naukri_response(url: str) -> dict:
    """Read /jobapi/v3/search in a disposable signed-out context. A hand-made fetch receives HTTP 406 reCAPTCHA."""
    await chrome.pace(urlparse(url).hostname or "")
    async with chrome._tab_slots, chrome.browser() as b:
        bcdp = await b.new_browser_cdp_session()
        context_id = ""
        page = None
        loop = asyncio.get_running_loop()
        found = loop.create_future()

        async def capture(response):
            if "/jobapi/v3/search" not in response.url or found.done():
                return
            try:
                data = await response.json()
            except Exception as e:
                if not found.done():
                    found.set_exception(e)
                return
            if not found.done():
                found.set_result(data)

        try:
            page, context_id = await chrome.open_isolated(b, bcdp)
            page.on("response", lambda response: asyncio.create_task(capture(response)))
            await chrome.goto(page, url, 45)
            return await asyncio.wait_for(found, 20)
        finally:
            if page:
                with contextlib.suppress(Exception):
                    await page.close()
            if context_id:
                with contextlib.suppress(Exception):
                    await bcdp.send("Target.disposeBrowserContext", {"browserContextId": context_id})
            with contextlib.suppress(Exception):
                await bcdp.detach()


def parse_naukri_json(data: dict) -> list:
    import jobs
    out = []
    for r in (data or {}).get("jobDetails") or []:
        if not isinstance(r, dict) or not r.get("jobId"):
            continue
        placeholders = {p.get("type"): p.get("label", "") for p in r.get("placeholders") or []
                        if isinstance(p, dict)}
        path = r.get("jdURL") or ""
        url = "https://www.naukri.com" + path if path.startswith("/") else path
        out.append(jobs._job("naukri_json", r.get("title"), r.get("companyName"),
                             placeholders.get("location", ""), url, r.get("footerPlaceholderLabel", ""),
                             salary=placeholders.get("salary", ""),
                             exp=r.get("experienceText") or placeholders.get("experience", ""),
                             skills=(r.get("tagsAndSkills") or "").split(",")))
    return out


async def naukri_json_jobs(query: str, location: str = "", limit: int = 25, posted_within: int = 0,
                           sort: str = "date", page: int = 1) -> list:
    import jobs
    url = _naukri_url(query, location, posted_within, sort, max(1, page))
    async with jobs._chrome_lock:
        data = await _naukri_response(url)
    return parse_naukri_json(data)[:limit]


async def naukri_json_detail(url: str) -> dict | None:
    if not re.match(r"https?://(?:www\.)?naukri\.com/job-listings-", url or ""):
        return None
    return await _schema_chrome(url, clean=True)


# ---------------------------------------------------------------- Glassdoor streamed Next.js props

def _glassdoor_props(html_text: str) -> dict:
    classic = _next_data(html_text)
    if classic:
        return classic
    # Current pages stream React Server Components as self.__next_f.push([1, JSON-string]).
    for m in re.finditer(r'self\.__next_f\.push\((\[.*?\])\)</script>', html_text or "", re.S):
        try:
            pushed = json.loads(m[1])
            chunk = pushed[1]
            if isinstance(chunk, str) and '"pageProps"' in chunk:
                tree = json.loads(chunk.split(":", 1)[1])
                if isinstance(tree, list) and len(tree) > 3 and isinstance(tree[3], dict):
                    return tree[3].get("pageProps") or {}
        except (ValueError, IndexError, KeyError, TypeError):
            continue
    return {}


def _glassdoor_pay(header: dict) -> str:
    pay = header.get("payPeriodAdjustedPay") or {}
    if not pay:
        return ""
    currency = {"INR": "₹", "USD": "$", "GBP": "£"}.get(header.get("payCurrency"), header.get("payCurrency", ""))
    period = {"ANNUAL": "/yr", "MONTHLY": "/mo", "HOURLY": "/hr"}.get(header.get("payPeriod"), "")
    lo, mid, hi = pay.get("p10"), pay.get("p50"), pay.get("p90")
    values = f"{lo:,}–{hi:,}" if lo is not None and hi is not None else (f"{mid:,}" if mid is not None else "")
    return (currency + values + period + (" est." if header.get("salarySource") == "ESTIMATED" else "")) if values else ""


def parse_glassdoor_json(props: dict) -> list:
    import jobs
    root = (((props or {}).get("jobSearchPage") or {}).get("searchResultsData") or {}).get("searchResultsData") or {}
    listings = (root.get("jobListings") or {}).get("jobListings") or []
    out = []
    for item in listings:
        view = item.get("jobview") or {}
        header, job = view.get("header") or {}, view.get("job") or {}
        employer = header.get("employer") or {}
        listing_id = job.get("listingId") or header.get("listingId")
        url = header.get("seoJobLink") or ""
        if not url and listing_id:
            url = f"https://www.glassdoor.co.in/job-listing/job.htm?jl={listing_id}"
        age = header.get("ageInDays")
        posted = "Today" if age == 0 else (f"{age} day{'s' if age != 1 else ''} ago" if isinstance(age, int) else "")
        row = jobs._job("glassdoor_json", job.get("jobTitleText") or header.get("jobTitleText"),
                        employer.get("shortName") or employer.get("name") or header.get("employerNameFromSearch"),
                        header.get("locationName", ""), url, posted, salary=_glassdoor_pay(header))
        rating = (employer.get("ratings") or {}).get("overallRating")
        row["rating"] = str(rating or "")
        out.append(row)
    return out


async def glassdoor_json_jobs(query: str, location: str = "", limit: int = 25, posted_within: int = 0,
                              sort: str = "date", page: int = 1) -> list:
    import jobs_india2
    url = jobs_india2._glassdoor_url(query, location, posted_within, sort, max(1, page))
    props = _glassdoor_props((await http(url, timeout=30)).text)
    return parse_glassdoor_json(props)[:limit]


async def glassdoor_json_detail(url: str) -> dict | None:
    if not re.match(r"https?://(?:www\.)?glassdoor\.(?:com|co\.in)/(?:job-listing|partner/jobListing)", url or ""):
        return None
    return await _schema_chrome(url)


# ---------------------------------------------------------------- Salary percentiles from embedded Next.js data

def parse_levelsfyi_salary(props: dict) -> dict:
    percentiles = (props or {}).get("percentiles") or {}
    if not percentiles:
        return {}
    return {"source": "levelsfyi", "company": ((props.get("company") or {}).get("name") or ""),
            "role": props.get("jobFamily", ""), "location": percentiles.get("locationName", ""),
            "currency": props.get("locationCurrency", ""), "period": "year", "as_of": props.get("dataDate", ""),
            "count": percentiles.get("count", 0),
            "median": ((props.get("median") or {}).get("totalCompensation") or percentiles.get("tc", {}).get("p50")),
            "percentiles": {key: percentiles.get(key) for key in ("base_salary", "tc", "bonus", "stock_grant")
                            if percentiles.get(key)}}


async def levelsfyi_salary(company: str, role: str) -> dict:
    """Annual total-compensation/base/bonus/equity percentiles for a company job family."""
    url = f"https://www.levels.fyi/companies/{quote(_slug(company))}/salaries/{quote(_slug(role))}"
    result = parse_levelsfyi_salary(_next_data((await http(url, timeout=30)).text))
    if not result:  # an AWS bot check (202, a 2 KB page) on some networks: the fetch pipeline escalates to a browser
        page = await fetch.fetch(url, 30, interactive=False, deadline=60)
        result = parse_levelsfyi_salary(_next_data(page.body.decode("utf-8", "ignore")))
    if not result:
        raise ValueError(f"levels.fyi has no embedded salary data for {company} / {role}")
    return result


def parse_ambitionbox_salary(props: dict) -> dict:
    data = (((props or {}).get("salaryData") or {}).get("data") or {})
    summary = data.get("summaryData") or {}
    raw = summary.get("percentiles") or {}
    if not raw:
        return {}
    profile = data.get("profileInfo") or {}
    percentiles = {f"p{int(float(key))}": float(value) for key, value in raw.items()}
    return {"source": "ambitionbox", "company": profile.get("companyShortName") or props.get("companyName", ""),
            "role": profile.get("profileName") or props.get("designation", ""),
            "location": profile.get("locationName") or props.get("location") or "India", "currency": "INR",
            "period": "year", "as_of": summary.get("lastUpdated", ""),
            "count": int(summary.get("totalSalaryDataPoints") or 0), "median": percentiles.get("p50"),
            "average": float(summary["totalSalaryAverage"]) if summary.get("totalSalaryAverage") else None,
            "percentiles": percentiles,
            "experience_years": {"min": summary.get("minExp"), "max": summary.get("maxExp")}}


async def ambitionbox_salary(company: str, role: str) -> dict:
    """Annual India CTC percentiles, sample size and experience range from AmbitionBox's embedded JSON."""
    url = f"https://www.ambitionbox.com/salaries/{quote(_slug(company))}-salaries/{quote(_slug(role))}"
    result = parse_ambitionbox_salary(_next_data((await http(url, timeout=30)).text))
    if not result:  # a bot check on some networks: the fetch pipeline escalates to a browser
        page = await fetch.fetch(url, 30, interactive=False, deadline=60)
        result = parse_ambitionbox_salary(_next_data(page.body.decode("utf-8", "ignore")))
    if not result:
        raise ValueError(f"AmbitionBox has no embedded salary data for {company} / {role}")
    return result


SOURCES = {"linkedin_guest": linkedin_guest_jobs, "indeed_json": indeed_json_jobs,
           "naukri_json": naukri_json_jobs, "glassdoor_json": glassdoor_json_jobs}
DETAIL = {"linkedin.com": linkedin_guest_detail, "indeed.com": indeed_json_detail,
          "naukri.com": naukri_json_detail, "glassdoor.co.in": glassdoor_json_detail,
          "glassdoor.com": glassdoor_json_detail}
