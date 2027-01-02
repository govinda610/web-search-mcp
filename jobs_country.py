"""Country job boards (Switzerland, UK, Singapore, Australia, US, UAE, France), each read the way the site
serves it to any logged-out visitor:
 - jobup.ch (jobup): keyless public JSON API, https://www.jobup.ch/api/v1/public/search?query=..&location=..
   (job_id, slug, age, place, publication_date, _links.detail_en). A detail reader opens the English job page's
   schema.org JobPosting.
 - reed.co.uk (reed): __NEXT_DATA__ of https://www.reed.co.uk/jobs/<slug>-jobs[-in-<place>] — title, employer,
   location, salary range and display date on every row. Detail reader: the job page's own __NEXT_DATA__.
 - sg.jobstreet.com (jobstreet) and seek.com.au (seek): window.SEEK_REDUX_DATA in the server-state script of
   https://<host>/<slug>-jobs[?where=<place>|?location=<place>] (results.results.jobs[]: title, companyName,
   listingDate, locations, salaryLabel, teaser); one parser for both. Both answer plain HTTP through the fetch
   ladder (seek walls bare requests sometimes). Job URL /job/<id>. Detail reader: the job page's own
   SEEK_REDUX_DATA. An -in-<place> URL-path suffix makes both fall back to an unfiltered list — use the
   query parameter.
 - dice.com (dice): plain HTTP; the result rows sit in the React Server Components stream
   (self.__next_f.push([1,"..."]) chunks) — chunks are joined and job objects brace-matched out
   (detailsPageUrl, companyName, postedDate, salary, employmentType, jobLocation). Detail reader: the same
   stream on the job's page.
 - bayt.com (bayt, UAE): last resort, HTML cards (li[data-js-job] with a[data-js-aid=jobID], a company link,
   a location list, a date span) — no structured data anywhere on the page; sorted by date with
   ?options[sort][]=d. Detail reader: the job page's <h1>, the header line and the description block, still HTML.
 - hellowork.com (hellowork, France): last resort, HTML cards of
   https://www.hellowork.com/fr-fr/emploi/recherche.html?k=..&l=.. — stable data-cy markers
   (offerTitle, localisationCard, contractCard), href /fr-fr/emplois/<id>.html, "il y a N jours" dates.
 - mycareersfuture.gov.sg (Singapore) and naukrigulf.com (the Gulf): the JSON APIs their own pages use, list and detail.
 - gulftalent.com (the Gulf): one HTML table per job title. Detail reader: the page's schema.org JobPosting.
Rejected while probing: stepstone.de and totaljobs.com (browser-rendered HTML cards with hashed element
classes, nothing structured — dropped as messy); cv-library.co.uk (same, and no job-card markers at all);
arbeitsagentur.de (the keyless OAuth token endpoint api-con.arbeitsagentur.de currently serves a
"Wartungsarbeiten" maintenance page, so its published client credentials can't get a token — retry when the
service is back); welcometothejungle.com (the results page is a React Server Components shell with no job
data server-side, and its search API needs a key); dubizzle (login-walled); usajobs (needs a free API key,
USAJOBS_KEY unset); ziprecruiter (bot wall); Daijob (AWS WAF challenge); GaijinPot Jobs (per-request JS
challenge, bm-verify); Japan Dev (fully client-side, no embedded job data); InfoJobs Italia (InfoJobs left
Italy — infojobs.it is a farewell page); Job Bank Canada (jobsearch.aspx 404s even with browser headers);
Eluta (HTTP 403).
"""
from urllib.parse import urlencode, urljoin
import json
import re
import time

import fetch
from jobs_stable import check_wall
from net import http

_UA = "web-search-mcp/1.0 (+https://github.com/govinda610/web-search-mcp)"


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")


async def _get(url: str, site: str) -> str:
    """Plain HTTP GET returning the body text; a failure becomes one sentence naming the fallback."""
    try:
        return (await http(url, timeout=25, headers={"User-Agent": _UA})).text
    except Exception as e:  # noqa: BLE001 - the caller sees one readable line
        raise RuntimeError(f"{site} did not answer ({str(e)[:120]}).") from e


async def _page(url: str, site: str) -> str:
    """The page through the fetch ladder (plain HTTP first, a stealth browser if the site walls plain clients)."""
    p = await fetch.fetch(url, 20, interactive=False, deadline=55)
    body = p.body.decode("utf-8", "replace")
    if not body:
        raise RuntimeError(f"{site} returned an empty page for {url}")
    check_wall(body)
    return body




# ---------------------------------------------------------------- jobup.ch (Switzerland, keyless JSON API)

def _detail(url: str, title, company, location, facts, skills, desc, apply_url="") -> dict | None:
    """One job page as jobs.job_detail's reader dict (cleaned text). None when the page has no title."""
    import jobs
    if not title:
        return None
    return {"url": url, "title": jobs._clean(title, 160), "company": jobs._clean(company, 80),
            "location": jobs._clean(location, 120), "facts": [jobs._clean(f, 60) for f in facts if f][:8],
            "skills": [jobs._clean(s, 30) for s in (skills or [])][:20], "desc": jobs._clean(desc, 15000),
            "apply_url": apply_url or ""}


async def jobup_jobs(query: str, location: str = "", limit: int = 25, posted_within: int = 0, sort: str = "date",
                     page: int = 1) -> list:
    """jobup.ch through its public search API (default order is newest first; 20 a page). posted_within days
    narrows nothing at the site (its filter is a facet id), so rows are dated and filtered by the caller."""
    url = (f"https://www.jobup.ch/api/v1/public/search?query={query.replace(' ', '%20')}"
           + (f"&location={location.replace(' ', '%20')}" if location else "")
           + f"&limit={min(limit, 50)}&page={max(1, page)}")
    r = await http(url, timeout=20)
    docs = r.json().get("documents", [])
    return [_up_job(d) for d in docs][:limit]


def _up_job(d: dict) -> dict:
    import jobs
    href = ((d.get("_links") or {}).get("detail_en") or {}).get("href", "")
    return jobs._job("jobup", d.get("title"), d.get("company_name") or "", d.get("place") or "", href,
                     (d.get("publication_date") or "")[:10])


async def jobup_detail(url: str) -> dict | None:
    """A jobup.ch job page (/en/jobs/detail/<id>/) as its schema.org JobPosting; None for any other URL."""
    import jobs_structured
    if not re.search(r"jobup\.ch/[a-z]{2}/(?:jobs|emplois)/detail/", url):
        return None
    page = await _page(url, "jobup.ch")
    return jobs_structured.jobposting(page)


# ---------------------------------------------------------------- reed.co.uk (UK, __NEXT_DATA__)

def _reed_rows(data: dict) -> list:
    return ((data.get("props", {}).get("pageProps", {}) or {}).get("searchResults", {}) or {}).get("jobs", []) or []


def _next_data(html_text: str) -> dict:
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html_text, re.S)
    try:
        return json.loads(m[1]) if m else {}
    except ValueError:
        return {}


async def reed_jobs(query: str, location: str = "", limit: int = 25, posted_within: int = 0, sort: str = "date",
                    page: int = 1) -> list:
    """reed.co.uk results page (25 jobs a page, its default order is newest first). posted_within days is not a
    Reed URL parameter, so rows keep their display dates and the caller filters."""
    import jobs
    path = f"{_slug(query)}-jobs" + (f"-in-{_slug(location)}" if location else "")
    url = f"https://www.reed.co.uk/jobs/{path}" + (f"?pn={max(1, page)}" if page > 1 else "")
    rows = _reed_rows(_next_data(await _get(url, "reed.co.uk")))
    out = []
    for j in rows:
        jd = j.get("jobDetail", {})
        sal = jd.get("salaryFrom"), jd.get("salaryTo")
        salary = f"£{sal[0]:,} - £{sal[1]:,} a year" if sal[0] and sal[1] else ""
        out.append(jobs._job("reed", jd.get("jobTitle"), jd.get("ouName") or j.get("profileName") or "",
                             jd.get("displayLocationName", ""), "https://www.reed.co.uk" + j.get("url", ""),
                             jd.get("displayDate") or "", salary=salary))
    return out[:limit]


async def reed_detail(url: str) -> dict | None:
    """A reed.co.uk job page (/jobs/<title>/<id>): its schema.org JobPosting. None for any other URL."""
    import jobs_structured
    if not re.match(r"https?://(?:www\.)?reed\.co\.uk/jobs/[^/]+/\d+", url):
        return None
    return jobs_structured.jobposting(await _get(url, "reed.co.uk"))


# ---------------------------------------------------------------- jobstreet + seek (SEEK_REDUX_DATA)

def _seek_redux(html_text: str) -> dict:
    """window.SEEK_REDUX_DATA = {...};  of a Seek/Jobstreet page — the script tag ends at the next `; window.`."""
    i = html_text.find("window.SEEK_REDUX_DATA = ")
    if i < 0:
        return {}
    chunk = html_text[i + len("window.SEEK_REDUX_DATA = "):]
    m = re.search(r";\s*window\.", chunk)
    if m:
        chunk = chunk[:m.start()]
    chunk = re.sub(r"</script>\s*$", "", chunk).strip().rstrip(";")
    try:
        return json.loads(chunk)
    except ValueError:
        return {}


def _seek_host(site: str) -> str:
    return "www.seek.com.au" if site == "seek" else "sg.jobstreet.com"


_SEEK_CARD = re.compile(r'<a [^>]*id="job-title-(\d+)"[^>]*>(.*?)</a>', re.DOTALL)


def _seek_field(block: str, name: str) -> str:
    """Text of the element a Seek result card marks with data-automation=`name` (company, location, date, salary)."""
    import jobs
    m = re.search(rf'data-automation="{name}"[^>]*>(.*?)</(?:a|span|div|p)>', block, re.DOTALL)
    return jobs._clean(m[1], 200) if m else ""


def _seek_cards(html_text: str, site: str) -> list:
    """Seek's result cards in its rendered HTML (the page no longer embeds SEEK_REDUX_DATA): one job per title link,
    with the company, place, listing date and salary of the card that follows it."""
    import jobs
    hits = list(_SEEK_CARD.finditer(html_text))
    out = []
    for n, hit in enumerate(hits):
        block = html_text[hit.end(): hits[n + 1].start() if n + 1 < len(hits) else len(html_text)]
        out.append(jobs._job(site, jobs._clean(hit[2]), _seek_field(block, "jobCompany"),
                             _seek_field(block, "jobLocation") or _seek_field(block, "jobCardLocation"),
                             f"https://{_seek_host(site)}/job/{hit[1]}", _seek_field(block, "jobListingDate"),
                             salary=_seek_field(block, "jobSalary")))
    return out


def _seek_json_rows(redux: dict, site: str) -> list:
    import jobs
    out = []
    for j in redux:
        places = ", ".join(loc.get("label", "") for loc in j.get("locations", []) if isinstance(loc, dict))
        out.append(jobs._job(site, j.get("title"), j.get("companyName") or (j.get("advertiser") or {}).get("description", ""),
                             places, f"https://{_seek_host(site)}/job/{j.get('id')}",
                             j.get("listingDate", "")[:10] or j.get("listingDateDisplay", ""),
                             salary=j.get("salaryLabel", "")))
    return out


async def _seek_jobs(site: str, query: str, location: str, limit: int, posted_within: int, sort: str, page: int) -> list:
    url = f"https://{_seek_host(site)}/{_slug(query)}-jobs"
    params = []
    if location:
        params.append(f"where={location.replace(' ', '+')}" if site == "seek" else f"location={location.replace(' ', '+')}")
    if page > 1:
        params.append(f"page={max(1, page)}")
    if sort == "date":
        params.append("sortmode=ListedDate" if site == "seek" else "sortby=date")
    if params:
        url += "?" + "&".join(params)
    page_html = await _page(url, site)  # raises on a bot check
    redux = (_seek_redux(page_html).get("results", {}) or {}).get("results", {}) or {}
    if redux:  # Jobstreet: the results as JSON
        return _seek_json_rows(redux.get("jobs", []) or [], site)[:limit]
    rows = _seek_cards(page_html, site)  # Seek: the result cards in the HTML
    if not rows and "No matching search results" not in page_html:  # its own empty-results page is a real zero
        raise RuntimeError(f"{site} served a page with no result list (its layout may have changed)")
    return rows[:limit]


async def jobstreet_jobs(query: str, location: str = "", limit: int = 25, posted_within: int = 0, sort: str = "date",
                         page: int = 1) -> list:
    """sg.jobstreet.com results (30 a page; sort "date" is its date order). posted_within days is not a URL
    parameter; rows carry their listing dates for the caller to filter."""
    return await _seek_jobs("jobstreet", query, location, limit, posted_within, sort, page)


async def seek_jobs(query: str, location: str = "", limit: int = 25, posted_within: int = 0, sort: str = "date",
                    page: int = 1) -> list:
    """seek.com.au results (about 30 a page; sort "date" is ?sortmode=ListedDate). posted_within days is not a
    URL parameter; rows carry their listing dates for the caller to filter."""
    return await _seek_jobs("seek", query, location, limit, posted_within, sort, page)


async def _seek_detail(site: str, url: str) -> dict | None:
    """A Seek/Jobstreet job page (/<host>/job/<id>): jobdetails.result.job of its SEEK_REDUX_DATA."""
    if f"{_seek_host(site)}/job/" not in url:
        return None
    page_html = await _page(url, site)
    result = (_seek_redux(page_html).get("jobdetails", {}) or {}).get("result", {}) or {}
    j = result.get("job", {}) if isinstance(result.get("job"), dict) else {}
    if not j.get("title"):
        return None
    adv = j.get("advertiser") if isinstance(j.get("advertiser"), dict) else {}
    loc = j.get("location") if isinstance(j.get("location"), dict) else {}
    sal = j.get("salary") if isinstance(j.get("salary"), dict) else {}
    wts = j.get("workTypes") if isinstance(j.get("workTypes"), dict) else {}
    return _detail(url, j.get("title"), adv.get("name"), loc.get("label", ""),
                   [sal.get("label") or "", wts.get("label") or ""], [], j.get("content") or "")


async def jobstreet_detail(url: str) -> dict | None:
    return await _seek_detail("jobstreet", url)


async def seek_detail(url: str) -> dict | None:
    return await _seek_detail("seek", url)


# ---------------------------------------------------------------- dice.com (US, RSC stream)

_RSC_CHUNK = re.compile(r'self\.__next_f\.push\(\[1,"((?:[^"\\]|\\.)*)"\]\)')


def _rsc_text(html_text: str) -> str:
    """The flight data of a Next.js App Router page: every self.__next_f.push([1,".."]) chunk, unescaped."""
    out = []
    for m in _RSC_CHUNK.finditer(html_text):
        try:
            out.append(json.loads(f'"{m.group(1)}"'))
        except ValueError:
            out.append(m.group(1).encode().decode("unicode_escape", "ignore"))
    return "".join(out)


def _brace_objects(text: str, marker: str, max_depth: int = 400) -> list:
    """Every {...} in an RSC stream that contains `marker`, brace-matched on the raw text (quoted braces are
    rare enough that a raw scan finds them all)."""
    out = []
    for start in (m.start() for m in re.finditer(r"\{", text)):
        depth = 0
        for i in range(start, min(start + 20000, len(text))):
            c = text[i]
            if c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    blob = text[start:i + 1]
                    if marker in blob:
                        try:
                            out.append(json.loads(blob))
                        except ValueError:
                            pass
                    break
            if i - start > max_depth * 20:
                break
    return out


def _dice_rows(html_text: str) -> list:
    text = _rsc_text(html_text)
    seen, rows = set(), []
    for obj in _brace_objects(text, "detailsPageUrl"):
        if isinstance(obj.get("detailsPageUrl"), str) and obj.get("title") and obj["detailsPageUrl"] not in seen:
            seen.add(obj["detailsPageUrl"])
            rows.append(obj)
    return rows


async def dice_jobs(query: str, location: str = "", limit: int = 25, posted_within: int = 0, sort: str = "date",
                    page: int = 1) -> list:
    """dice.com results from the page's RSC stream (20 a page, newest first; ?page=N works). posted_within days
    is not a URL parameter; rows carry postedDate for the caller to filter."""
    import jobs
    url = (f"https://www.dice.com/jobs?q={query.replace(' ', '%20')}"
           + (f"&location={location.replace(' ', '%20')}" if location else "")
           + f"&page={max(1, page)}")
    out = []
    for j in _dice_rows(await _get(url, "dice.com"))[:limit]:
        loc = j.get("jobLocation") or {}
        out.append(jobs._job("dice", j.get("title"), j.get("companyName"), loc.get("displayName", ""),
                             j.get("detailsPageUrl", ""), (j.get("postedDate") or "")[:10],
                             bool(j.get("isRemote")), salary=j.get("salary", ""), jtype=j.get("employmentType", "")))
    return out


async def dice_detail(url: str) -> dict | None:
    if "dice.com/job-detail/" not in url:
        return None
    rows = _dice_rows(await _get(url, "dice.com"))
    j = rows[0] if rows else {}
    if not j.get("title"):
        return None
    loc = j.get("jobLocation") or {}
    facts = [j.get("salary", ""), j.get("employmentType", ""), loc.get("displayName", "")]
    return _detail(url, j.get("title"), j.get("companyName"), loc.get("displayName", ""), facts, [],
                   j.get("summary", ""))


# ---------------------------------------------------------------- bayt.com (UAE, HTML cards — last resort)

async def bayt_jobs(query: str, location: str = "", limit: int = 25, posted_within: int = 0, sort: str = "date",
                    page: int = 1) -> list:
    """bayt.com UAE results. HTML card parsing only: the page carries no structured data at all (the docstring
    says so). Cards carry title, company, place, remote/remote-hybrid tag and an active-since date; sort "date"
    is ?options[sort][]=d; 25 jobs a page (?page=N)."""
    import jobs
    url = f"https://www.bayt.com/en/uae/jobs/{_slug(query)}-jobs/"
    params = []
    if sort == "date":
        params.append("options[sort][]=d")
    if page > 1:
        params.append(f"page={max(1, page)}")
    if params:
        url += "?" + "&".join(params)
    html_text = await _page(url, "bayt.com")
    out = []
    for card in re.finditer(r'<li data-js-job.*?(?=<li data-js-job|</section>)', html_text, re.S):
        blob = card.group(0)
        link = re.search(r'<a data-automation-is_aggregated[^>]*href="([^"]+)"[^>]*title="([^"]*)"', blob)
        if not link:
            continue
        company = re.search(r'job-company-location-wrapper">\s*<div><a[^>]*>([^<]+)</a>', blob) or \
            re.search(r'<a class="t-default"[^>]*href="/en/company/[^"]*"[^>]*>([^<]+)</a>', blob)
        place = re.search(r'jb-label-location.*?</dt>', blob, re.S)
        places = ", ".join(re.findall(r"<span>([^<]+)</span>", place.group(0))) if place else ""
        date = re.search(r'data-automation-jobActiveDate="(\d+)"', blob)
        posted = time.strftime("%Y-%m-%d", time.gmtime(int(date.group(1)))) if date else ""
        remote = bool(re.search(r'jb-label-remote[^>]*>\s*(Remote|Hybrid)', blob))
        out.append(jobs._job("bayt", link.group(2), company.group(1).strip() if company else "", places,
                             urljoin("https://www.bayt.com", link.group(1)), posted, remote))
    return out[:limit]


async def bayt_detail(url: str) -> dict | None:
    """A bayt.com job page (/en/uae/jobs/<slug>/): its schema.org JobPosting, else the title h1, header facts and description."""
    if not re.match(r"https?://(?:www\.)?bayt\.com/en/[a-z-]+/jobs/", url) or url.rstrip("/").endswith("-jobs"):
        return None
    html_text = await _page(url, "bayt.com")
    import jobs_structured
    if (d := jobs_structured.jobposting(html_text)) and len(d.get("desc", "")) > 300:  # its schema.org JobPosting: full text
        d["url"] = url
        return d
    title = re.search(r"<h1[^>]*>([^<]+)</h1>", html_text)
    if not title:
        return None
    company = re.search(r'data-js-aid="companyName"[^>]*>([^<]+)<', html_text) or \
        re.search(r'<h2[^>]*class="[^"]*t-underline[^"]*"[^>]*>([^<]+)</h2>', html_text) or \
        re.search(r'href="/en/company/[^"]*"[^>]*>([^<]+)</a>', html_text)
    facts = [ln.strip() for ln in re.findall(r'<dt class="p0 m0[^"]*">(.*?)</dt>', html_text, re.S)]
    desc = re.search(r'<div[^>]*data-js-core-description[^>]*>(.*?)</div>\s*</div>\s*</div>', html_text, re.S) or \
        re.search(r'<p class="[^"]*(?:t-wo-p|jb-description)[^"]*">(.*?)</p>', html_text, re.S)
    return _detail(url, title.group(1).strip(), company.group(1) if company else "", "", facts[:6], [],
                   desc.group(1) if desc else "")


# ---------------------------------------------------------------- hellowork.com (France, HTML cards — last resort)

async def hellowork_jobs(query: str, location: str = "", limit: int = 25, posted_within: int = 0, sort: str = "date",
                         page: int = 1) -> list:
    """hellowork.com (ex-Le Bon Job / regionsjob) results, France. HTML card parsing only (no structured data;
    said in the docstring): data-cy markers are stable. About 25 jobs a page (?page=N); dates are 'il y a N
    jours' wording; posted_within days is not a URL parameter."""
    import jobs
    url = (f"https://www.hellowork.com/fr-fr/emploi/recherche.html?k={query.replace(' ', '+')}"
           + (f"&l={location.replace(' ', '+')}" if location else "")
           + (f"&page={max(1, page)}" if page > 1 else ""))
    html_text = await _page(url, "hellowork.com")
    out = []
    for card in re.finditer(r'<li data-id-storage-target="item".*?(?=<li data-id-storage-target="item"|</ul>)',
                            html_text, re.S):
        blob = card.group(0)
        link = re.search(r'href="(/fr-fr/emplois/\d+\.html)"[^>]*title="([^"]*)"', blob)
        if not link:
            continue
        company = re.search(r'<span class="inline typo-s">([^<]+)</span>', blob)
        place = re.search(r'data-cy="localisationCard"\s*>\s*([^<]+)', blob)
        contract = re.search(r'data-cy="contractCard"\s*>\s*([^<]+)', blob)
        age = re.search(r'typo-s text-grey-500[^>]*>([^<]+jour[^<]*)<', blob)
        out.append(jobs._job("hellowork", link.group(2), company.group(1).strip() if company else "",
                             place.group(1).strip() if place else "", "https://www.hellowork.com" + link.group(1),
                             age.group(1).strip() if age else "", jtype=contract.group(1).strip() if contract else ""))
    return out[:limit]


async def hellowork_detail(url: str) -> dict | None:
    """A hellowork.com job page (/fr-fr/emplois/<id>.html): its schema.org JobPosting, in a script tag whose
    type attribute is HTML-escaped (application/ld&#x2B;json) — unescaped and parsed here."""
    import html as htmllib
    import json
    if not re.match(r"https?://(?:www\.)?hellowork\.com/fr-fr/emplois/\d+\.html", url):
        return None
    html_text = await _page(url, "hellowork.com")
    d = None
    for m in re.finditer(r'<script[^>]*ld(?:\+|&#x2B;)json[^>]*>(.*?)</script>', html_text, re.S | re.I):
        try:
            candidate = json.loads(htmllib.unescape(m.group(1)))
        except ValueError:
            continue
        if isinstance(candidate, dict) and candidate.get("@type") == "JobPosting":
            d = candidate
            break
    if not d:
        return None
    org = d.get("hiringOrganization") if isinstance(d.get("hiringOrganization"), dict) else {}
    place = d.get("jobLocation") if isinstance(d.get("jobLocation"), dict) else {}
    addr = place.get("address", place) if isinstance(place, dict) else {}
    loc = ", ".join(str(addr.get(k, "")) for k in ("addressLocality", "addressRegion", "addressCountry")
                    if addr.get(k))
    return _detail(url, d.get("title"), org.get("name"), loc,
                   [d.get("employmentType") or "", d.get("datePosted") or ""],
                   d.get("skills"), d.get("description"))


# ---------------------------------------------------------------- mycareersfuture.gov.sg (Singapore, keyless JSON API)

async def mycareersfuture_jobs(query: str, location: str = "", limit: int = 25, posted_within: int = 0, sort: str = "date",
                               page: int = 1) -> list:
    """Singapore's state job portal: employers must advertise there before they may ask for a work pass for somebody from abroad.
    Nearly every row names its pay."""
    import jobs
    found = (await http(f"https://api.mycareersfuture.gov.sg/v2/search?limit={min(limit, 100)}&page={max(1, page) - 1}", timeout=20,
                        json_body={"search": query, **({"sortBy": ["new_posting_date"]} if sort == "date" else {})})).json()
    return [jobs._job("mycareersfuture", d.get("title"), _mcf_company(d), _mcf_place(d), d["metadata"]["jobDetailsUrl"], (d["metadata"].get("newPostingDate") or "")[:10],
                      salary=_mcf_pay(d), skills=[s["skill"] for s in d.get("skills") or []]) for d in found.get("results", [])]


def _mcf_company(d: dict) -> str:
    return ((d.get("hiringCompany") or d.get("postedCompany")) or {}).get("name") or ""


def _mcf_place(d: dict) -> str:
    near = ((d.get("address") or {}).get("districts") or [{}])[0].get("location") or ""
    return "Singapore" if near in ("", "Islandwide") else f"{near}, Singapore"


def _mcf_pay(d: dict) -> str:
    pay = d.get("salary") or {}
    if not pay.get("maximum"):
        return ""
    return f"SGD {pay.get('minimum') or 0:,}-{pay['maximum']:,} {((pay.get('type') or {}).get('salaryType') or 'Monthly').lower()}"


async def mycareersfuture_detail(url: str) -> dict | None:
    """A job page (/job/<category>/<slug>-<32 hex digits>), from the same API."""
    number = re.search(r"mycareersfuture\.gov\.sg/job/\S*?([0-9a-f]{32})(?:[?#/]|$)", url)
    if not number:
        return None
    d = (await http(f"https://api.mycareersfuture.gov.sg/v2/jobs/{number[1]}", timeout=20)).json()
    dates, years = d.get("metadata") or {}, d.get("minimumYearsExperience")
    return _detail(url, d.get("title"), _mcf_company(d), _mcf_place(d),
                   [_mcf_pay(d), f"{years}+ years" if years else "", *(kind["employmentType"] for kind in d.get("employmentTypes") or []), f"posted {dates.get('newPostingDate')}",
                    f"closes {dates.get('expiryDate')}", f"status: {(d.get('status') or {}).get('jobStatus')}"],
                   [s["skill"] for s in d.get("skills") or []], "\n".join(filter(None, [d.get("description"), d.get("otherRequirements")])))


# ---------------------------------------------------------------- naukrigulf.com (the Gulf, the site's own JSON API)

_GULF = {"appid": "205", "systemid": "2323", "Accept": "application/json"}  # what its own pages send


async def naukrigulf_jobs(query: str, location: str = "", limit: int = 25, posted_within: int = 0, sort: str = "date",
                          page: int = 1) -> list:
    """Naukri's site for the Gulf; no location: the UAE. Its own order is by relevance, so sort "date" orders the page it returns."""
    import jobs
    found = (await http("https://www.naukrigulf.com/spapi/jobapi/search?" + urlencode({"Keywords": query, "Location": location or "uae", "Limit": min(limit, 50), "Offset": (max(1, page) - 1) * min(limit, 50),
                                                                                       "pageNo": max(1, page)}), timeout=25, headers=_GULF)).json()
    rows = [row["Job"] for row in found.get("Jobs") or [] if row.get("Job")]
    if sort == "date":
        rows.sort(key=lambda d: int(d.get("LatestPostedDate") or 0), reverse=True)
    return [jobs._job("naukrigulf", d.get("Designation"), (d.get("Company") or {}).get("Name") or "", d.get("Location"), d.get("JdURL") or "", _day(d.get("LatestPostedDate")),
                      exp=_gulf_years(d.get("Experience") or {}), skills=(d.get("keywords") or "").split(",")) for d in rows]


def _day(seconds) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(int(seconds))) if seconds else ""


def _gulf_years(years: dict) -> str:
    low, high = (years.get(key) or years.get(f"{key}Experience") or "" for key in ("Min", "Max"))
    return f"{low}-{high} years" if low and high else ""


async def naukrigulf_detail(url: str) -> dict | None:
    """A job page (...-jid-<number>), from the same API."""
    number = re.search(r"naukrigulf\.com/\S*-jid-(\d+)", url)
    if not number:
        return None
    d = (await http(f"https://www.naukrigulf.com/spapi/jobs/{number[1]}", timeout=25, headers=_GULF)).json().get("Job") or {}
    pay, want = d.get("Compensation") or {}, d.get("DesiredCandidate") or {}
    money = f"{pay.get('jobMinCurrency') or ''} {pay['MinCtc']}-{pay.get('MaxCtc')}".strip() if pay.get("MinCtc") and pay.get("IsCtcHidden") != "true" else ""
    return _detail(url, d.get("Designation"), (d.get("Company") or {}).get("Name"), d.get("Location"),
                   [money, _gulf_years(want.get("Experience") or {}), d.get("employmentType"), d.get("locationType"), f"posted {_day(pay.get('LatestPostedDate'))}", "status: closed" if d.get("isExpired") else ""],
                   ((d.get("Other") or {}).get("Keywords") or "").split(","), "\n".join(filter(None, [d.get("Description"), want.get("Profile")])))


# ---------------------------------------------------------------- gulftalent.com (the Gulf, a plain table)

async def gulftalent_jobs(query: str, location: str = "", limit: int = 25, posted_within: int = 0, sort: str = "date",
                          page: int = 1) -> list:
    """gulftalent.com's page for a job title: one table with title, company, city and day, the whole Gulf unless a country is named. No pages."""
    import jobs
    place = _slug(location).replace("united-arab-emirates", "uae")
    country = place if place in ("uae", "saudi-arabia", "qatar", "oman", "bahrain", "kuwait") else ""
    if page > 1:
        return []
    text = await _page(f"https://www.gulftalent.com/{country + '/' if country else ''}jobs/title/{_slug(query)}", "gulftalent.com")
    out = []
    for row in re.findall(r"<tr\b.*?</tr>", text, re.S):
        link = re.search(r'href="(/[a-z-]+/jobs/[a-z0-9-]+-\d{5,})"\s*>(.*?)</a>(.*?)</td>', row, re.S)
        if not link:
            continue
        place, day = re.search(r'<span title="([^"]+)"', row), re.search(r">\s*(\d{1,2} [A-Z][a-z]{2})\s*<", row)
        out.append(jobs._job("gulftalent", link[2], re.sub(r"<[^>]+>", " ", link[3]), place[1] if place else "", "https://www.gulftalent.com" + link[1], _this_year(day[1]) if day else ""))
    return out[:limit]


def _this_year(day: str) -> str:
    """"26 Dec" as a date: the last one that isn't in the future."""
    now = time.gmtime()
    for year in (now.tm_year, now.tm_year - 1):
        date = time.strptime(f"{day} {year}", "%d %b %Y")
        if date <= now:
            return time.strftime("%Y-%m-%d", date)
    return ""


async def gulftalent_detail(url: str) -> dict | None:
    """A gulftalent.com job page as its schema.org JobPosting."""
    import jobs_structured
    if not re.search(r"gulftalent\.com/[a-z-]+/jobs/[a-z0-9-]+-\d{5,}", url):
        return None
    return jobs_structured.jobposting(await _page(url, "gulftalent.com"))


SOURCES = {"jobup": jobup_jobs, "reed": reed_jobs, "jobstreet": jobstreet_jobs, "seek": seek_jobs,
           "dice": dice_jobs, "bayt": bayt_jobs, "hellowork": hellowork_jobs,
           "mycareersfuture": mycareersfuture_jobs, "naukrigulf": naukrigulf_jobs, "gulftalent": gulftalent_jobs}

DETAIL = {"jobup.ch": jobup_detail, "reed.co.uk": reed_detail, "sg.jobstreet.com": jobstreet_detail,
          "seek.com.au": seek_detail, "dice.com": dice_detail, "bayt.com": bayt_detail,
          "hellowork.com": hellowork_detail,
          "mycareersfuture.gov.sg": mycareersfuture_detail, "naukrigulf.com": naukrigulf_detail, "gulftalent.com": gulftalent_detail}

COUNTRY = {"ch": ["jobup"], "uk": ["reed"], "sg": ["jobstreet", "mycareersfuture"], "au": ["seek"], "us": ["dice"],
           "ae": ["bayt", "naukrigulf", "gulftalent"], "fr": ["hellowork"]}
