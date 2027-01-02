"""From a job on an aggregator to the company's own posting, and the company's own boards.

A LinkedIn, Naukri or Indeed row is a copy; the company's applicant system (Workday, Greenhouse, Lever, Ashby,
SmartRecruiters, Workable, Recruitee) holds the original, usually with the complete description, the requisition
number and the real apply form. This module:

* reads one posting in full from the ATS's own public API (`ats_detail`), whatever page the user came from;
* lists a company's whole board from its name or any careers/board URL (`board_jobs`), Workday included;
* finds the company's posting for an aggregator job (`company_posting`): a link in the description, the same title on
  the company's public board, then a web search.

Read-only throughout: nothing here presses a button, fills or submits a form (the aggregators' own Apply buttons record
an application click on the user's account, so those belong to the browser tool and its approval gate).
"""
import html as htmllib
import re
from urllib.parse import quote, unquote, urlparse

import jobs_bigtech
from curl_cffi.requests import AsyncSession

from net import http

_NOISE_WORDS = {"ai", "inc", "labs", "lab", "technologies", "technology", "private", "pvt", "limited", "ltd", "llc", "corp",
                "corporation", "company", "co", "group"}
_ATS_HOSTS = ("greenhouse.io", "lever.co", "ashbyhq.com", "myworkdayjobs.com", "smartrecruiters.com", "workable.com",
              "recruitee.com", "icims.com", "taleo.net", "successfactors", "jobvite.com", "breezy.hr", "bamboohr.com")
_AGGREGATORS = ("linkedin.com", "naukri.com", "indeed.com", "glassdoor", "foundit.in", "shine.com", "hirist.", "cutshort.io",
                "instahyre.com", "iimjobs.com", "apna.co", "wellfound.com", "ziprecruiter", "monster", "simplyhired")


def html_text(raw: str) -> str:
    """Readable text from the HTML an ATS API returns (lists as '- ', paragraphs as lines)."""
    raw = htmllib.unescape(raw) if "&lt;" in raw[:2000] else raw  # Greenhouse sends its HTML entity-escaped
    raw = re.sub(r"(?is)<(script|style).*?</\1>", "", raw)
    raw = re.sub(r"(?i)<li[^>]*>", "\n- ", raw)
    raw = re.sub(r"(?i)</(p|div|h[1-6]|ul|ol|tr)>|<br\s*/?>", "\n", raw)
    text = htmllib.unescape(re.sub(r"<[^>]+>", "", raw)).replace("\xa0", " ")
    return re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t]+\n", "\n", re.sub(r"[ \t]{2,}", " ", text))).strip()


def parse_job_url(url: str) -> dict | None:
    """Which ATS a job URL belongs to, with the ids its API needs: {"ats", "slug", "id", ...}, else None."""
    u = url.split("#")[0]
    m = re.search(r"(?:job-boards|boards)(?:\.eu)?\.greenhouse\.io/([\w-]+)/jobs/(\d+)", u)
    if m:
        return {"ats": "greenhouse", "slug": m[1], "id": m[2]}
    m = re.search(r"jobs\.(?:eu\.)?lever\.co/([\w.-]+)/([0-9a-f-]{36})", u)
    if m:
        return {"ats": "lever", "slug": m[1], "id": m[2]}
    m = re.search(r"jobs\.ashbyhq\.com/([\w.%-]+)/([0-9a-f-]{36})", u)
    if m:
        return {"ats": "ashby", "slug": unquote(m[1]), "id": m[2]}
    m = re.search(r"jobs\.smartrecruiters\.com/([\w-]+)/(\d+)", u)
    if m:
        return {"ats": "smartrecruiters", "slug": m[1], "id": m[2]}
    m = re.search(r"apply\.workable\.com/([\w-]+)/j/([0-9A-F]+)", u, re.I)
    if m:
        return {"ats": "workable", "slug": m[1], "id": m[2]}
    m = re.search(r"([\w-]+)\.recruitee\.com/o/([\w-]+)", u)
    if m:
        return {"ats": "recruitee", "slug": m[1], "id": m[2]}
    m = re.search(r"(https://[\w.-]+\.oraclecloud\.com)/hcmUI/CandidateExperience/[a-z]{2}/sites/([\w-]+)/(?:job|requisitions/preview)/(\d+)", u)
    if m:
        return {"ats": "oracle", "slug": f"{m[1]}|{m[2]}", "id": m[3]}
    m = re.search(r"([\w-]+)\.(wd\d+)\.myworkdayjobs\.com/(?:[a-z]{2}-[A-Za-z]{2}/)?([\w-]+)(/job/[^?#]+)", u)
    if m:
        return {"ats": "workday", "slug": f"{m[1]}/{m[2]}/{m[3]}", "id": m[4]}
    return None


def _result(title="", company="", location="", facts=(), skills=(), desc="", apply_url="") -> dict:
    return {"title": title, "company": company, "location": location, "facts": [f for f in facts if f],
            "skills": list(skills), "desc": desc, "apply_url": apply_url}


async def _json(url: str):
    return (await http(url, timeout=25)).json()


async def _greenhouse(p: dict) -> dict:
    d = await _json(f"https://boards-api.greenhouse.io/v1/boards/{p['slug']}/jobs/{p['id']}?pay_transparency=true")
    pay = [f"{r.get('title', 'pay')}: {r.get('min_cents', 0) / 100:,.0f}-{r.get('max_cents', 0) / 100:,.0f} {r.get('currency_type', '')}"
           for r in d.get("pay_input_ranges") or []]
    depts = ", ".join(x.get("name", "") for x in d.get("departments") or [])
    return _result(d.get("title", ""), d.get("company_name") or p["slug"], (d.get("location") or {}).get("name", ""),
                   [f"updated {(d.get('updated_at') or '')[:10]}", f"team: {depts}" if depts else "", *pay,
                    f"requisition {d['requisition_id']}" if d.get("requisition_id") else ""],
                   desc=html_text(d.get("content", "")), apply_url=d.get("absolute_url", ""))


async def _lever(p: dict) -> dict:
    d = await _json(f"https://api.lever.co/v0/postings/{p['slug']}/{p['id']}")
    cats = d.get("categories") or {}
    parts = [d.get("descriptionPlain") or html_text(d.get("description", ""))]
    for sec in d.get("lists") or []:
        parts.append(f"{sec.get('text', '')}\n{html_text(sec.get('content', ''))}")
    parts.append(d.get("additionalPlain") or html_text(d.get("additional", "")))
    sal = d.get("salaryRange") or {}
    pay = f"{sal.get('min'):,}-{sal.get('max'):,} {sal.get('currency', '')} {sal.get('interval', '')}" if sal.get("min") else ""
    return _result(d.get("text", ""), p["slug"], cats.get("location", ""),
                   [cats.get("commitment", ""), cats.get("team", ""), (d.get("workplaceType") or "").lower(), pay],
                   desc="\n\n".join(x.strip() for x in parts if x and x.strip()), apply_url=d.get("applyUrl", ""))


async def _ashby(p: dict) -> dict:
    d = await _json(f"https://api.ashbyhq.com/posting-api/job-board/{quote(p['slug'])}?includeCompensation=true")
    j = next((x for x in d.get("jobs", []) if x.get("id") == p["id"]), None)
    if not j:
        raise LookupError("this posting is no longer on the company's board (closed or filled)")
    comp = (j.get("compensation") or {}).get("compensationTierSummary", "")
    return _result(j.get("title", ""), p["slug"], j.get("location", ""),
                   [j.get("employmentType", ""), j.get("department", ""), "remote" if j.get("isRemote") else "", comp,
                    f"published {(j.get('publishedAt') or '')[:10]}"],
                   desc=j.get("descriptionPlain") or html_text(j.get("descriptionHtml", "")), apply_url=j.get("applyUrl", ""))


async def _smartrecruiters(p: dict) -> dict:
    d = await _json(f"https://api.smartrecruiters.com/v1/companies/{p['slug']}/postings/{p['id']}")
    loc = d.get("location") or {}
    secs = (d.get("jobAd") or {}).get("sections") or {}
    desc = "\n\n".join(f"{s.get('title', '')}\n{html_text(s.get('text', ''))}" for s in secs.values() if s.get("text"))
    return _result(d.get("name", ""), (d.get("company") or {}).get("name", p["slug"]),
                   ", ".join(x for x in (loc.get("city"), loc.get("region"), loc.get("country")) if x),
                   [(d.get("typeOfEmployment") or {}).get("label", ""), (d.get("experienceLevel") or {}).get("label", ""),
                    (d.get("function") or {}).get("label", ""), f"released {(d.get('releasedDate') or '')[:10]}"],
                   desc=desc, apply_url=d.get("applyUrl", ""))


async def _workable(p: dict) -> dict:
    d = await _json(f"https://apply.workable.com/api/v2/accounts/{p['slug']}/jobs/{p['id']}")
    loc = d.get("location") or {}
    desc = "\n\n".join(html_text(d.get(k, "")) for k in ("description", "requirements", "benefits") if d.get(k))
    return _result(d.get("title", ""), p["slug"], ", ".join(x for x in (loc.get("city"), loc.get("region"), loc.get("country")) if x),
                   [d.get("type", ""), d.get("workplace", ""), d.get("department", [""])[0] if d.get("department") else "",
                    f"published {(d.get('published') or '')[:10]}"],
                   desc=desc, apply_url=d.get("url") or f"https://apply.workable.com/{p['slug']}/j/{p['id']}/")


async def _recruitee(p: dict) -> dict:
    d = await _json(f"https://{p['slug']}.recruitee.com/api/offers/")
    j = next((x for x in d.get("offers", []) if x.get("slug") == p["id"]), None)
    if not j:
        raise LookupError("this posting is no longer on the company's board (closed or filled)")
    return _result(j.get("title", ""), j.get("company_name") or p["slug"], j.get("location", ""),
                   [j.get("employment_type_code", ""), j.get("department", ""), f"published {(j.get('created_at') or '')[:10]}"],
                   desc=html_text((j.get("description") or "") + "\n" + (j.get("requirements") or "")), apply_url=j.get("careers_url", ""))


async def _workday(p: dict) -> dict:
    tenant, wd, site = p["slug"].split("/")
    base = f"https://{tenant}.{wd}.myworkdayjobs.com"
    d = (await _json(f"{base}/wday/cxs/{tenant}/{site}{p['id']}")).get("jobPostingInfo") or {}
    more = ", ".join(d.get("additionalLocations") or [])
    return _result(d.get("title", ""), tenant, d.get("location", "") + (f" (+ {more})" if more else ""),
                   [d.get("timeType", ""), d.get("remoteType", ""), d.get("postedOn", ""), f"requisition {d['jobReqId']}" if d.get("jobReqId") else "",
                    f"start {d['startDate']}" if d.get("startDate") else ""],
                   desc=html_text(d.get("jobDescription", "")), apply_url=d.get("externalUrl", ""))


async def _oracle(p: dict) -> dict:
    """Oracle Cloud HCM (Recruiting Cloud): the career site's own public REST API, the same one its pages call."""
    host, site = p["slug"].split("|")
    d = (await _json(f"{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails?expand=all&onlyData=true"
                     f'&finder=ById;Id="{p["id"]}",siteNumber={site}'))["items"][0]
    more = ", ".join(x.get("Name", "") for x in d.get("secondaryLocations") or [] if isinstance(x, dict))
    desc = "\n\n".join(html_text(d.get(k) or "") for k in ("ExternalDescriptionStr", "ExternalResponsibilitiesStr",
                                                              "ExternalQualificationsStr", "CorporateDescriptionStr") if d.get(k))
    return _result(d.get("Title", ""), host.split("//")[1].split(".")[0], d.get("PrimaryLocation", "") + (f" (+ {more})" if more else ""),
                   [d.get("JobSchedule", ""), d.get("WorkplaceType", ""), d.get("Category", ""), f"posted {str(d.get('ExternalPostedStartDate', ''))[:10]}",
                    f"requisition {d['RequisitionNumber']}" if d.get("RequisitionNumber") else ""],
                   desc=desc, apply_url=f"{host}/hcmUI/CandidateExperience/en/sites/{site}/job/{p['id']}")


_READERS = {"oracle": _oracle, "greenhouse": _greenhouse, "lever": _lever, "ashby": _ashby, "smartrecruiters": _smartrecruiters,
            "workable": _workable, "recruitee": _recruitee, "workday": _workday}


async def keka_detail(url: str) -> dict | None:
    """One posting on a Keka career site (COMPANY.keka.com/careers/jobdetails/ID), an applicant system many Indian companies use.
    Keka answers 200 for a posting that is gone, with a page that has no title: closed."""
    slug = re.search(r"https?://([\w-]+)\.keka\.com/careers/jobdetails/", url)
    if not slug:
        return None
    page = (await http(url, timeout=25)).text
    title, body = re.search(r'<h1[^>]*\btitle="([^"]+)"', page), page.find('class="job-description-container')
    if not title or body < 0:
        raise LookupError("this posting is no longer on the company's board (closed or filled)")
    facts = {name: html_text(said) for name, said in re.findall(r'ki-(location|briefcase)[^>]*></span>\s*<span[^>]*>(.*?)</span>', page, re.S)}
    desc = re.split(r'<div class="social-links|<form\b', page[page.index(">", body) + 1:])[0]
    return _result(htmllib.unescape(title[1]), slug[1], facts.get("location", ""), [facts.get("briefcase", "")], desc=html_text(desc), apply_url=url)


async def _greenhouse_behind(url: str) -> dict | None:
    """A Greenhouse posting shown on the company's own site (mongodb.com/careers/job?gh_jid=8432658): its board is nearly always
    named like the site. None when it isn't there: the page itself is read then."""
    number, site = re.search(r"[?&]gh_jid=(\d+)", url), re.search(r"https?://(?:[\w-]+\.)*([\w-]+)\.\w+", url)
    if not (number and site):
        return None
    try:
        return await _greenhouse({"slug": site[1].lower().removesuffix("careers"), "id": number[1]})
    except Exception:  # noqa: BLE001 - another board name, or a posting that is gone: the page says which
        return None


async def ats_detail(url: str) -> dict | None:
    """One posting in full from its ATS's public API, or None when the URL isn't a posting on a known ATS.
    Raises with a plain reason when the posting has been closed."""
    p = parse_job_url(url)
    if not p:
        return await _greenhouse_behind(url)
    try:
        return await _READERS[p["ats"]](p)
    except LookupError:
        raise
    except Exception as e:  # noqa: BLE001 - an API 404 means the posting is gone; anything else is shown as is
        if "404" in str(e):
            raise LookupError("this posting is no longer on the company's board (closed or filled)") from e
        if "403" in str(e) and p["ats"] == "workday" and await _taken_down(p):
            raise LookupError("this posting is no longer on the company's board (closed or filled)") from e
        raise


async def _taken_down(p: dict) -> bool:
    """Workday refuses a posting that was taken down with its own error S22; a bot wall's 403 carries no such answer."""
    tenant, wd, site = p["slug"].split("/")
    try:
        async with AsyncSession(impersonate="chrome", timeout=20) as session:
            answer = await session.get(f"https://{tenant}.{wd}.myworkdayjobs.com/wday/cxs/{tenant}/{site}{p['id']}")
        return answer.json().get("errorCode") == "S22"
    except Exception:  # noqa: BLE001 - no clear answer: not taken down
        return False


# ---------------------------------------------------------------- a company's whole board

def _loose(name: str) -> str:
    """A company name with case, punctuation and legal or "AI" words dropped: "Sarvam", "sarvam ai" and "Sarvam AI Inc."
    all compare equal."""
    return "".join(w for w in re.findall(r"[a-z0-9]+", name.lower()) if w not in _NOISE_WORDS)


def _known_board(name: str) -> dict | None:
    """The board ws reads for this company, matched loosely: a big employer's own reader first, then the registry
    (jobs_companies.json and the boards found by search). None when ws knows no board for the name."""
    import jobs

    key = _loose(name)
    for alias, company in jobs_bigtech.ALIASES.items():
        if key and _loose(alias) == key:
            return {"company": company, "ats": "bigtech"}
    for company in jobs_bigtech.READERS:
        if key and _loose(company) == key:
            return {"company": company, "ats": "bigtech"}
    for company, entry in jobs._COMPANIES.items():
        if key and _loose(company) == key:
            return {"company": company, **entry}
    return None


def _matching(rows: list, query: str, location: str) -> list:
    """jobs._filter for one company's rows. "India" matches any Indian city, since boards name cities, not the country."""
    import jobs

    if location.strip().lower() == "india":
        rows = [r for r in rows if jobs_bigtech.INDIA_PLACES.search(r["location"])]
        location = ""
    return jobs._filter(rows, query, location)


async def board_jobs(company: str, query: str = "", location: str = "", limit: int = 20) -> list:
    """The jobs on one company's own board: `company` is a name (a big employer's own reader, the registry, else its
    careers page is read for a board link) or any careers/board URL (Workday `https://x.wd5.myworkdayjobs.com/Site`,
    Greenhouse, Lever, Ashby...). Workday and the big employers' own sites search on their server; the others are
    filtered by the query words. A query with commas is several searches in one: "machine learning, applied scientist"."""
    import jobs

    if re.match(r"https?://", company):
        parsed = jobs._parse_board(company)
        if not parsed:
            raise ValueError("that URL isn't a known applicant system (Workday, Greenhouse, Lever, Ashby, SmartRecruiters, "
                             "Workable, Recruitee). Open it with the browser tool, or give the company's name.")
        name = (urlparse(company).hostname or "").split(".")[0]
        entry = {"ats": parsed[0], "slug": parsed[1]}
    else:
        entry = _known_board(company) or await jobs.resolve_company(company)
        name = entry.get("company", company)
    if "," in query and entry["ats"] in ("bigtech", "workday", "oracle"):  # searched on their server: one search each
        found: dict = {}
        for part in filter(None, (p.strip() for p in query.split(","))):
            for row in await board_jobs(company, part, location, limit):
                found.setdefault(row["url"], row)
        return [*found.values()][:limit]
    if entry["ats"] == "bigtech":
        rows = await jobs_bigtech.READERS[name](query, location, max(limit, 25))
        return _matching(rows, query, location)[:limit]
    if entry["ats"] == "workday":
        tenant, wd, site = entry["slug"].split("/")
        rows = await jobs.workday(tenant, wd, site, name, query, limit=min(max(limit * 2, 20), 100))  # twenty a second
        return _matching(rows, "", location)[:limit] if location else rows[:limit]
    rows = await jobs._company_jobs(name, entry, query)
    return _matching(rows, query, location)[:limit]


# ---------------------------------------------------------------- aggregator -> company posting

_URL = re.compile(r"https?://[^\s)\]>\"'<]+")


def is_company_host(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return bool(host) and not any(a in host for a in _AGGREGATORS)


def _tokens(text: str) -> set:
    stop = {"the", "and", "of", "for", "with", "sr", "senior", "jobs", "job", "careers", "career"}
    return {w for w in re.findall(r"[a-z0-9+#]+", text.lower()) if len(w) > 1 and w not in stop}


def _similar(a: str, b: str) -> float:
    ta, tb = _tokens(a), _tokens(b)
    return len(ta & tb) / max(len(ta | tb), 1)


_INDIA = {"bengaluru", "pune", "mumbai", "hyderabad", "chennai", "gurugram", "noida", "delhi", "kolkata", "ahmedabad", "kochi", "jaipur", "indore", "coimbatore", "thiruvananthapuram"}
_SAME_PLACE = {"bangalore": "bengaluru", "gurgaon": "gurugram", "bombay": "mumbai", "ind": "india", "usa": "us", "uk": "kingdom"}
_NO_CITY = {"india", "us", "united", "states", "kingdom", "karnataka", "maharashtra", "telangana", "tamil", "nadu", "haryana", "uttar", "pradesh", "greater", "area", "region", "metropolitan", "division", "city",
            "office", "new", "san", "remote", "hybrid", "onsite", "on", "site", "in", "ka", "mh", "ts", "tg", "tn", "hr", "up", "ca", "ny", "wa", "tx", "ma", "apac", "emea"}
_LEVEL = {"intern": "intern", "internship": "intern", "graduate": "junior", "junior": "junior", "jr": "junior", "associate": "associate", "senior": "senior", "sr": "senior", "staff": "staff", "principal": "principal",
          "lead": "lead", "manager": "manager", "director": "director", "head": "head", "vp": "vp", "ii": "2", "2": "2", "iii": "3", "3": "3", "iv": "4", "4": "4"}


def _place(text: str) -> set:
    words = {_SAME_PLACE.get(w, w) for w in re.findall(r"[a-z]{2,}", text.lower())}
    return words | ({"india"} if words & _INDIA else set())


def elsewhere(one: str, other: str) -> bool:
    """Whether two places can't be the same job: another country, or another city of the same one. What isn't clear ("2 Locations", "Remote", nothing) is not elsewhere."""
    a, b = _place(one), _place(other)
    if not a or not b or any(re.search(r"\d+ locations|multiple|various|anywhere|worldwide", text, re.I) for text in (one, other)):
        return False
    if not a & b:
        return not ({"remote"} & (a | b))
    cities = a - _NO_CITY, b - _NO_CITY
    return bool(cities[0] and cities[1]) and not cities[0] & cities[1]


def same_level(one: str, other: str) -> bool:
    return {_LEVEL[w] for w in re.findall(r"[a-z0-9]+", one.lower()) if w in _LEVEL} == {_LEVEL[w] for w in re.findall(r"[a-z0-9]+", other.lower()) if w in _LEVEL}


def link_in_text(desc: str) -> str:
    """An applicant-system link written into the description itself ("Apply at https://...")."""
    for u in _URL.findall(desc or ""):
        u = u.rstrip(".,;")
        if parse_job_url(u) and is_company_host(u):
            return u
    return ""


async def match_on_board(title: str, company: str, location: str = "") -> str:
    """The company's own posting for this title, found on its public board by title and place ("" when none is close: no link is better than another job's)."""
    try:
        rows = await board_jobs(company, title, "", 60)
    except Exception:  # noqa: BLE001 - no public board for this company: nothing to match
        return ""
    best, score = None, 0.0
    for r in rows:
        sim = _similar(title, r["title"])
        if sim < 0.6 or not same_level(title, r["title"]) or elsewhere(location, r["location"] or ""):
            continue
        sim += 0.15 if location and _tokens(location) & _tokens(r["location"] or "") else 0  # of two alike, the one in the same place
        if sim > score:
            best, score = r, sim
    return best["url"] if best else ""


async def match_by_search(title: str, company: str) -> str:
    """The company's own posting found by a web search for its title and name, kept only when the result is on an
    applicant system or the company's own domain and its title matches ("" otherwise)."""
    import websearch

    items, _ = await websearch._search(f'"{title}" {company} careers apply', 8, "fallback", None,
                                       ["linkedin.com", "indeed.com", "naukri.com", "glassdoor.com", "glassdoor.co.in"], "any", {})
    co = re.sub(r"[^a-z0-9]", "", company.lower())[:8]
    for it in items:
        url = it.get("url", "")
        on_ats = bool(parse_job_url(url))
        own = bool(co) and co in re.sub(r"[^a-z0-9]", "", (urlparse(url).hostname or "").lower())
        if (on_ats or own) and is_company_host(url) and _similar(title, it.get("title", "")) >= 0.5 and same_level(title, it.get("title", "")):
            return url
    return ""


async def company_posting(title: str, company: str, location: str = "", desc: str = "") -> tuple[str, str]:
    """(url, how) of the company's own posting for an aggregator job, or ("", why). Read-only: a link written in the
    description, the same title on the company's public board, then a web search. Pressing the aggregator's own
    "Apply" buttons is left to the browser tool (it asks the user): on LinkedIn that records an application click."""
    if (u := link_in_text(desc)):
        return u, "a link in the description"
    if title and company:
        if (u := await match_on_board(title, company, location)):
            return u, "the same title on the company's own board"
        if (u := await match_by_search(title, company)):
            return u, "a web search for the title and company"
    return "", f"no matching job on a public board or in search results for {company or 'the company'}"
