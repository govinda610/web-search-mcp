"""Job search for an India-based ML/AI engineer: keyless public ATS boards (Greenhouse, Lever,
Ashby, SmartRecruiters, Workable, Recruitee, Workday) over a shipped company registry, HN "Who is
hiring", remote boards (Remotive, Himalayas, RemoteOK, Arbeitnow), and the logged-in agent Chrome
for LinkedIn and Naukri (read-only, human-paced).

Each source is one small async function: (query, location, limit) -> list of job dicts
{source, title, company, location, remote, date, url}. Requests go through net.http (1 req/s/host,
Tor fallback). Chrome sources are opt-in via `sources`; a login wall raises chrome.LoginRequired.
"""
import asyncio
import calendar
import contextlib
import html as htmllib
import json
import os
import re
import time
from datetime import date
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

import chrome
import fetch
import jobs_bigtech
import jobs_company
import jobs_country
import jobs_freehire
import jobs_freelance
import solver
import jobs_global
import jobs_india
import jobs_india2
import jobs_india3
import jobs_india4
import jobs_interviews
import jobs_nontech
import jobs_remote
import jobs_stable
import jobs_work
import jobs_structured
import store
from net import http

_UA = "web-search-mcp/1.0 (+https://github.com/govinda610/web-search-mcp)"
_COMPANIES: dict = {**json.loads((Path(__file__).parent / "jobs_companies.json").read_text()),
                    **store.load_json(store.STATE / "jobs-companies-found.json")}
_chrome_lock = asyncio.Lock()  # simultaneous CDP targets can abort one another's navigation


def _spend_page(site: str, env: str, default: int) -> None:
    """Count one page view of a site that restricts accounts for heavy automated use (LinkedIn), against a daily budget
    (`env` overrides it; 0 = no limit). Raises when the day's budget is used, saying what to do instead."""
    limit = int(os.environ.get(env, default))
    if not limit:
        return
    path, today = store.STATE / f"{site}-pages.json", date.today().isoformat()
    used = store.load_json(path).get(today, 0)
    if used >= limit:
        raise RuntimeError(f"today's {site} page budget is used up ({used} of {limit} pages, so the account isn't flagged "
                           f"for automated use). Use naukri and indeed for the rest of today, or raise {env}.")
    store.save_json(path, {today: used + 1})


# ---------------------------------------------------------------- helpers

def _clean(text: str, limit: int = 400) -> str:
    return re.sub(r"\s+", " ", htmllib.unescape(re.sub(r"<[^>]+>", " ", text or ""))).strip()[:limit]


_ABBREV = {"ml": "machine learning", "ai": "artificial intelligence", "llm": "large language model",
           "nlp": "natural language processing", "genai": "generative ai", "dl": "deep learning",
           "cv": "computer vision", "swe": "software engineer", "bangalore": "bengaluru",
           "bombay": "mumbai", "calcutta": "kolkata", "madras": "chennai", "gurgaon": "gurugram"}


def _norm(text: str) -> str:
    t = (text or "").lower()
    for a, b in _ABBREV.items():
        t = re.sub(rf"\b{a}\b", b, t)
    return t


def _words(text: str) -> set:
    return set(re.findall(r"[a-z0-9]+", _norm(text)))


_GENERIC = {"engineer", "engineering", "developer", "senior", "sr", "junior", "jr", "lead", "staff", "principal", "manager",
            "head", "associate", "intern", "remote", "job", "jobs", "role", "the", "and", "of", "in", "for", "i", "ii", "iii"}
_SHORT = {"ds": {"data", "science", "scientist"}, "swe": {"software"}, "sde": {"software"}}
_AI = {"machine", "learning", "ml", "ai", "artificial", "intelligence", "llm", "llms", "genai", "generative", "deep", "nlp",
       "mlops", "vision", "agentic"}  # one family: an "AI Engineer" answers a "machine learning engineer" search


def _on_topic(rows: list, query: str) -> list:
    """Rows whose title names the role. For boards whose own search is loose (Remotive and Himalayas answer "machine
    learning engineer" with office assistants and marketing directors): the title must hold one of the query's specific
    words ("machine", "learning"), not just "engineer"; ML, AI, LLM and GenAI titles count as one family. Not used on
    LinkedIn, Naukri or Indeed, whose own search rightly returns related roles."""
    words = _words(query)
    specific = (words - _GENERIC) or words
    if not specific:
        return rows
    kept = []
    for r in rows:
        title = _words(r["title"])
        title |= {w for short, full in _SHORT.items() if short in title for w in full}
        if specific & title or (specific & _AI and title & _AI):
            kept.append(r)
    return kept


def _remote(location: str, text: str = "") -> bool:
    return bool(re.search(r"\bremote\b|\bwork from home\b|\bwfh\b", _norm(location + " " + text)))


def _job(source, title, company, location, url, date="", remote=False, **extra) -> dict:
    """One job. extra (salary, exp, skills, jtype) comes from the boards that show them on the result card."""
    job = {"source": source, "title": _clean(title, 160), "company": _clean(company, 80),
           "location": _clean(location, 120), "remote": bool(remote) or _remote(location),
           "date": date or "", "url": url}
    for key, limit in (("salary", 60), ("exp", 30), ("jtype", 40)):
        job[key] = _clean(extra.get(key) or "", limit)
    job["skills"] = [_clean(s, 30) for s in (extra.get("skills") or [])][:8]
    return job


def _line(j: dict) -> str:
    parts = [j["title"], j["company"], j["location"] or ("Remote" if j["remote"] else "")]
    if j["remote"]:
        parts.append("remote")
    parts += [j.get("salary", ""), j.get("exp", ""), j.get("jtype", "")]
    if j["date"]:
        parts.append(j["date"])
    if j.get("skills"):
        parts.append("skills: " + ", ".join(j["skills"][:6]))
    parts.append(j["url"])
    return " · ".join(p for p in parts if p)


_UNITS = {"second": 1 / 3600, "sec": 1 / 3600, "minute": 1 / 60, "min": 1 / 60, "hour": 1, "hr": 1, "day": 24,
          "week": 168, "month": 720, "year": 8760}


def age_hours(text: str, now: float | None = None) -> float | None:
    """How old a posting is, in hours, from the words a board shows ("8 minutes ago", "Just now", "Few hours ago",
    "Posted 3 days ago", "30+ days ago", "Today") or an ISO date; None when it says nothing about age."""
    t = (text or "").strip().lower()
    if not t:
        return None
    if re.search(r"\bjust (now|posted)\b|\bmoments? ago\b|\bnow\b$", t):
        return 0.0
    if re.search(r"\bfew (hours?|minutes?)\b", t):
        return 3.0
    if re.search(r"\btoday\b|\bposted today\b", t):
        return 12.0
    if re.search(r"\byesterday\b", t):
        return 36.0
    m = re.search(r"(\d+)\+?\s*(second|sec|minute|min|hour|hr|day|week|month|year)s?\b", t)
    if m:
        return float(m[1]) * _UNITS[m[2]]
    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})(?:[t ].*)?", t)
    if m:
        try:
            posted = calendar.timegm((int(m[1]), int(m[2]), int(m[3]), 0, 0, 0))
        except (ValueError, OverflowError):
            return None
        return max(0.0, ((now or time.time()) - posted) / 3600)
    return None


def _fresh(jobs: list, days: int) -> list:
    """Jobs no older than `days` days; a job whose age is unknown is kept (the board filtered it already)."""
    if not days:
        return jobs
    return [j for j in jobs if (a := age_hours(j["date"])) is None or a <= days * 24 + 12]


def _score(j: dict, words: set) -> int:
    tw = _words(j["title"])
    return len(words & tw) + (2 if words and words <= tw else 0)


def _filter(jobs: list, query: str, location: str) -> list:
    words, loc = _words(query), _words(location)
    out = []
    for j in jobs:
        if words and not (words & _words(j["title"] + " " + j["company"])):
            continue
        if loc and not (loc & _words(j["location"])) and not j["remote"]:
            continue
        out.append(j)
    out.sort(key=lambda j: j["date"], reverse=True)
    out.sort(key=lambda j: _score(j, words), reverse=True)
    seen, dedup = set(), []
    for j in out:
        if j["url"] and j["url"] in seen:
            continue
        seen.add(j["url"])
        dedup.append(j)
    return dedup


# ---------------------------------------------------------------- public ATS APIs

async def greenhouse(board: str, company: str = "") -> list:
    d = (await http(f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs")).json()
    return [_job("greenhouse", j.get("title"), company or board, (j.get("location") or {}).get("name", ""),
                 j.get("absolute_url", ""), (j.get("updated_at") or "")[:10]) for j in d.get("jobs", [])]


async def lever(slug: str, company: str = "") -> list:
    d = (await http(f"https://api.lever.co/v0/postings/{slug}?mode=json")).json()
    out = []
    for j in d if isinstance(d, list) else []:
        cats = j.get("categories") or {}
        date = time.strftime("%Y-%m-%d", time.gmtime(j["createdAt"] / 1000)) if j.get("createdAt") else ""
        out.append(_job("lever", j.get("text"), company or slug, cats.get("location", ""),
                        j.get("hostedUrl", ""), date, j.get("workplaceType", "").lower() == "remote"))
    return out


async def ashby(board: str, company: str = "") -> list:
    d = (await http(f"https://api.ashbyhq.com/posting-api/job-board/{board}")).json()
    return [_job("ashby", j.get("title"), company or board, j.get("location", ""),
                 j.get("jobUrl") or f"https://jobs.ashbyhq.com/{board}/{j.get('id')}",
                 (j.get("publishedAt") or "")[:10], j.get("isRemote")) for j in d.get("jobs", [])]


async def smartrecruiters(slug: str, company: str = "") -> list:
    d = (await http(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit=100")).json()
    if not d.get("totalFound"):  # unknown company returns HTTP 200 with totalFound 0
        return []
    out = []
    for j in d.get("content", []):
        loc = j.get("location") or {}
        locstr = ", ".join(x for x in (loc.get("city"), loc.get("country")) if x)
        cname = (j.get("company") or {}).get("name") or company or slug
        url = j.get("applyUrl") or f"https://jobs.smartrecruiters.com/{slug}/{j.get('id')}"
        out.append(_job("smartrecruiters", j.get("name"), cname, locstr, url,
                        (j.get("releasedDate") or "")[:10], loc.get("remote")))
    return out


async def workable(slug: str, company: str = "") -> list:
    d = (await http(f"https://apply.workable.com/api/v1/widget/accounts/{slug}")).json()
    out = []
    for j in d.get("jobs", []):
        locstr = ", ".join(x for x in (j.get("city"), j.get("state"), j.get("country")) if x)
        out.append(_job("workable", j.get("title"), company or d.get("name") or slug, locstr,
                        f"https://apply.workable.com/{slug}/j/{j['shortcode']}/" if j.get("shortcode")
                        else j.get("url") or j.get("shortlink", ""), (j.get("published_on") or "")[:10],
                        j.get("telecommuting")))
    return out


async def recruitee(slug: str, company: str = "") -> list:
    d = (await http(f"https://{slug}.recruitee.com/api/offers/")).json()
    return [_job("recruitee", j.get("title"), company or slug, j.get("location", ""),
                 j.get("careers_url", ""), (j.get("created_at") or "")[:10]) for j in d.get("offers", [])]


async def workday(tenant: str, wd: str, site: str, company: str = "", query: str = "", limit: int = 20) -> list:
    """A Workday career site's postings matching query (searched by Workday), 20 per request."""
    base = f"https://{tenant}.{wd}.myworkdayjobs.com"
    out: list = []
    for offset in range(0, max(limit, 1), 20):
        try:
            d = (await http(f"{base}/wday/cxs/{tenant}/{site}/jobs",
                            json_body={"appliedFacets": {}, "limit": 20, "offset": offset, "searchText": query})).json()
        except RuntimeError as e:
            if re.search(r"HTTP (4\d\d)", str(e)):
                raise ValueError(f"{base}/{site} isn't a Workday career site (the site name is the first part of a job's URL "
                                 f"after the host: open the company's careers page, click a job, and copy that URL)") from e
            raise
        out += [_job("workday", j.get("title"), company or tenant, j.get("locationsText", ""),
                     f"{base}/{site}{j.get('externalPath', '')}", j.get("postedOn", "")) for j in d.get("jobPostings", [])]
        if len(d.get("jobPostings", [])) < 20 or len(out) >= limit:
            break
        await asyncio.sleep(1)
    return out[:limit]


async def _company_jobs(name: str, entry: dict, query: str) -> list:
    ats, slug = entry["ats"], entry["slug"]
    if ats == "greenhouse":
        return await greenhouse(slug, name)
    if ats == "lever":
        return await lever(slug, name)
    if ats == "ashby":
        return await ashby(slug, name)
    if ats == "smartrecruiters":
        return await smartrecruiters(slug, name)
    if ats == "workable":
        return await workable(slug, name)
    if ats == "recruitee":
        return await recruitee(slug, name)
    if ats == "workday":
        tenant, wd, site = slug.split("/")
        return await workday(tenant, wd, site, name, query)
    if ats == "oracle":
        host, site = slug.split("|")
        return await oracle_hcm(host, site, name, query)
    return []


async def oracle_hcm(host: str, site: str, company: str = "", query: str = "", limit: int = 25) -> list:
    """An Oracle Cloud HCM career site's postings matching query, newest first (its public REST API)."""
    kw = f',keyword="{quote(query)}"' if query else ""
    d = (await http(f"{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitions?onlyData=true&expand=requisitionList"
                    f"&finder=findReqs;siteNumber={site}{kw},limit={min(limit, 50)},sortBy=POSTING_DATES_DESC")).json()
    rows = (d.get("items") or [{}])[0].get("requisitionList") or []
    return [_job("oracle", r.get("Title"), company or host.split("//")[1].split(".")[0], r.get("PrimaryLocation", ""),
                 f"{host}/hcmUI/CandidateExperience/en/sites/{site}/job/{r.get('Id')}", r.get("PostedDate", ""),
                 r.get("WorkplaceTypeCode") == "ORA_REMOTE") for r in rows]


async def ats_search(query: str, location: str = "", limit: int = 20) -> list:
    """Every registry company's public board, filtered by the query words and location."""
    async def one(name, entry):
        try:
            return await _company_jobs(name, entry, query)
        except Exception:  # noqa: BLE001 - one bad board shouldn't sink the rest
            return []
    runs = await asyncio.gather(*(one(n, e) for n, e in _COMPANIES.items()))
    return _filter([j for run in runs for j in run], query, location)[:limit]


# ---------------------------------------------------------------- HN "Who is hiring"

async def hn_hiring(query: str = "", location: str = "", limit: int = 30, month: str = "") -> list:
    """The monthly 'Ask HN: Who is hiring?' thread's top-level comments, parsed Company | Role | Location.
    month=YYYY-MM picks a specific thread; default is the latest."""
    r = (await http("https://hn.algolia.com/api/v1/search_by_date?query=%22Who%20is%20hiring%22"
                    "&tags=story&hitsPerPage=20")).json()
    threads = [h for h in r.get("hits", []) if h.get("author") == "whoishiring"
               and "who is hiring" in (h.get("title") or "").lower()]
    if month:
        y, m = month.split("-")
        label = f"{calendar.month_name[int(m)]} {y}".lower()
        threads = [h for h in threads if label in (h.get("title") or "").lower()]
    if not threads:
        return []
    thread = threads[0]
    item = (await http(f"https://hn.algolia.com/api/v1/items/{thread['objectID']}")).json()
    words, date = _words(query), (thread.get("created_at") or "")[:10]
    out = []
    for c in item.get("children", []):
        raw = c.get("text") or ""
        if not raw:
            continue
        body = _clean(raw, 2000)
        if words and not (words & _words(body)):
            continue
        first = re.split(r"<p>|<br\s*/?>|\n", raw)[0]
        parts = [_clean(p, 120) for p in first.split("|")]
        company = parts[0] if parts else ""
        role = parts[1] if len(parts) > 1 else ""
        loc = parts[2] if len(parts) > 2 else ""
        out.append(_job("hn", role or company, company, loc,
                        f"https://news.ycombinator.com/item?id={c['id']}", date, _remote(loc, body)))
        if len(out) >= limit:
            break
    return out


# ---------------------------------------------------------------- remote boards

async def remotive(query: str, location: str = "", limit: int = 20) -> list:
    d = (await http(f"https://remotive.com/api/remote-jobs?search={quote(query)}&limit={limit}")).json()
    return _on_topic([_job("remotive", j.get("title"), j.get("company_name"), j.get("candidate_required_location", ""),
                           j.get("url", ""), (j.get("publication_date") or "")[:10], True) for j in d.get("jobs", [])], query)


async def himalayas(query: str, location: str = "", limit: int = 20) -> list:
    d = (await http(f"https://himalayas.app/jobs/api/search?query={quote(query)}&limit={limit}")).json()
    out = []
    for j in d.get("jobs", []):
        url = j.get("applicationLink") or j.get("guid") or f"https://himalayas.app/companies/{j.get('companySlug')}/jobs"
        date = time.strftime("%Y-%m-%d", time.gmtime(j["pubDate"])) if j.get("pubDate") else ""
        loc = ", ".join(j.get("locationRestrictions") or []) or "Worldwide"
        out.append(_job("himalayas", j.get("title"), j.get("companyName"), loc, url, date, True))
    return _on_topic(out, query)


async def remoteok(query: str, location: str = "", limit: int = 20) -> list:
    """RemoteOK's feed (about 100 newest jobs, whole). Rows are matched on the title like the other remote boards, so
    "machine learning" finds "AI Engineer" too (the AI family of _on_topic)."""
    d = (await http("https://remoteok.com/api")).json()
    rows = [_job("remoteok", j.get("position"), j.get("company"), j.get("location", ""), j.get("url", ""),
                 (j.get("date") or "")[:10], True)
            for j in (d[1:] if isinstance(d, list) else [])]  # first element is the legal notice
    return _on_topic(rows, query)[:limit]


async def arbeitnow(query: str, location: str = "", limit: int = 20) -> list:
    d = (await http("https://www.arbeitnow.com/api/job-board-api")).json()
    words, out = (_words(query) - _GENERIC) or _words(query), []  # the role's specific words, not just "engineer"
    for j in d.get("data", []):
        title = j.get("title", "")
        tags = " ".join(j.get("tags", []) if isinstance(j.get("tags"), list) else [])
        if words and not (words & _words(title + " " + tags)):
            continue
        date = time.strftime("%Y-%m-%d", time.gmtime(j["created_at"])) if j.get("created_at") else ""
        out.append(_job("arbeitnow", title, j.get("company_name"), j.get("location", ""),
                        j.get("url", ""), date, j.get("remote")))
        if len(out) >= limit:
            break
    return out


# ---------------------------------------------------------------- logged-in Chrome boards

_LINKEDIN_JS = """() => {
  const cards=[...document.querySelectorAll('div[role="button"][componentkey^="job-card-component-ref-"]')];
  const seen=new Set(); const out=[];
  for(const c of cards){
    const id=(c.getAttribute('componentkey').match(/ref-(\\d+)/)||[])[1];
    if(!id||seen.has(id))continue; seen.add(id);
    const lines=(c.innerText||'').split('\\n').map(s=>s.trim()).filter(Boolean);
    if(lines.length<3)continue;
    let t0=lines[0].replace(/\\s*\\(Verified job\\)$/,'').replace(/^Selected,\\s*/,'').trim();
    let title,company,location,rest;
    if(lines[1]===t0){title=lines[1];company=lines[2];location=lines[3]||'';rest=lines.slice(4);}
    else if(lines[0].startsWith('Applied ')&&!lines[1].startsWith('Applied ')){title=lines[1];company=lines[2];location=lines[3]||'';rest=lines.slice(4);}
    else{title=t0;company=lines[1];location=lines[2]||'';rest=lines.slice(3);}
    let posted='';
    for(const ln of rest){const m=ln.match(/Posted (.+)/);if(m){posted=m[1];break;}
      if(/^(Viewed|Saved|Actively reviewing applicants)$/.test(ln))continue;
      if(/\\bago\\b/.test(ln)){posted=ln;break;}}
    out.push({title,company,location,posted,remote:/remote/i.test(location),url:'https://www.linkedin.com/jobs/view/'+id+'/'});
  }
  return JSON.stringify(out);
}"""

_NAUKRI_JS = """() => {
  const cards=[...document.querySelectorAll('div.srp-jobtuple-wrapper')];
  return JSON.stringify(cards.map(c=>{
    const g=s=>{const e=c.querySelector(s);return e?e.innerText.trim():''};
    const t=c.querySelector('a.title');
    return {title:g('a.title'), company:g('a.comp-name'), location:g('.locWdth'), exp:g('.expwdth'),
            salary:g('.sal-wrap, .sal'), posted:g('.job-post-day'), url:t?t.href:'',
            skills:[...c.querySelectorAll('.tags-gt li, ul.tags li')].map(e=>e.innerText.trim()).filter(Boolean)};
  }));
}"""

# Indeed: the title is in h3 a span[title] (not h2), the id in the link's jk=, salary and type in the attribute list.
_INDEED_JS = """() => {
  const seen = new Set(), out = [];
  for (const c of document.querySelectorAll('div.job_seen_beacon, [data-jk]')) {
    const a = c.querySelector('a[href*="jk="], a[data-jk]');
    const jk = c.getAttribute('data-jk') || a?.getAttribute('data-jk') || ((a?.href || '').match(/[?&]jk=([0-9a-f]+)/) || [])[1];
    if (!jk || seen.has(jk)) continue; seen.add(jk);
    const q = s => c.querySelector(s)?.innerText?.trim() || '';
    const title = c.querySelector('h3 a span[title], h2 a span[title], a[aria-label^="full details of"] span')?.innerText?.trim()
      || (c.querySelector('a[aria-label^="full details of"]')?.getAttribute('aria-label') || '').replace(/^full details of\\s*/i, '') || q('h3, h2');
    const attrs = [...c.querySelectorAll('[data-testid="attribute_snippet_testid"], .metadataContainer li')].map(e => e.innerText.trim()).filter(Boolean);
    const posted = (c.innerText.match(/(Just posted|Posted (?:today|\\d+\\+? days? ago|yesterday)|Active \\d+ days? ago|Today|\\d+ days? ago)/i) || [])[0] || '';
    out.push({jk, title, company: q('[data-testid="company-name"]'), location: q('[data-testid="text-location"]'), attrs, posted});
  }
  return JSON.stringify(out);
}"""

_SALARY = re.compile(r"[₹$€£]\s?[\d,.]+(?:\s?[-–to]+\s?[₹$€£]?\s?[\d,.]+)?\s*(?:[KkLl]|lakhs?|lacs?|crores?)?[^|]{0,22}"
                     r"(?:a|an|per)\s+(?:year|month|week|day|hour)|[\d.]+\s?-\s?[\d.]+\s?(?:lacs?|lakhs?)\s?p\.?a", re.IGNORECASE)
_JOB_TYPES = ("full-time", "part-time", "permanent", "contract", "internship", "temporary", "freelance", "fresher")


def _days_to_fromage(days: int) -> int:
    """Indeed only offers 1, 3, 7 and 14 days (and 30 via no filter): the smallest allowed window that covers days."""
    return next((d for d in (1, 3, 7, 14) if days <= d), 14)


async def _render_rows(url: str, js: str, settle: float, scrolls: int = 0) -> str:
    """The JSON rows `js` returns from a board's results page, read in the agent Chrome. No rows can mean a bot check in front
    of the page (Indeed's Cloudflare "Verify you are human" box): it is passed once in the Chrome (solver.solve clicks it; the
    clearance cookie stays in the Chrome profile), then the page is read again."""
    async def read() -> str:
        async with _chrome_lock:
            _, _, text = await chrome.render(url, timeout=45, retry_hint="call jobs_search again", settle=settle,
                                             scrolls=scrolls, js=js)
        return text
    text = await read()
    if json.loads(text):
        return text
    if await solver.solve(url):
        return await read()
    return text


async def linkedin_jobs(query: str, location: str = "", limit: int = 25, posted_within: int = 0, sort: str = "date",
                        page: int = 1) -> list:
    """LinkedIn Jobs search through the logged-in agent Chrome (read-only, paced). posted_within days uses
    LinkedIn's own time filter; sort "date" lists the newest first; 25 jobs a page."""
    url = f"https://www.linkedin.com/jobs/search/?keywords={quote(query)}"
    if location:
        url += f"&location={quote(location)}"
    if posted_within:
        url += f"&f_TPR=r{int(posted_within) * 86400}"
    if sort == "date":
        url += "&sortBy=DD"
    if page > 1:
        url += f"&start={(page - 1) * 25}"
    _spend_page("linkedin", "LINKEDIN_DAILY_PAGES", 120)
    text = await _render_rows(url, _LINKEDIN_JS, settle=6, scrolls=2)
    window = f"within {posted_within} day{'s' if posted_within > 1 else ''}" if posted_within else ""
    return [_job("linkedin", r.get("title"), r.get("company"), r.get("location", ""),
                 r.get("url", ""), r.get("posted") or window, r.get("remote")) for r in json.loads(text)][:limit]


async def naukri_jobs(query: str, location: str = "", limit: int = 25, posted_within: int = 0, sort: str = "date",
                      page: int = 1) -> list:
    """Naukri search through the agent Chrome (read-only, paced): experience, salary and skills on every row.
    posted_within days is Naukri's jobAge filter; sort "date" is its freshness order (sort=f); 20 jobs a page."""
    slug = re.sub(r"[^a-z0-9]+", "-", query.lower()).strip("-")
    url = f"https://www.naukri.com/{slug}-jobs"
    if location:
        url += "-in-" + re.sub(r"[^a-z0-9]+", "-", location.lower()).strip("-")
    if page > 1:
        url += f"-{page}"
    params = [p for p in (f"jobAge={int(posted_within)}" if posted_within else "", "sort=f" if sort == "date" else "") if p]
    if params:
        url += "?" + "&".join(params)
    text = await _render_rows(url, _NAUKRI_JS, settle=5, scrolls=1)
    if not json.loads(text):  # signed in, Naukri may show its premium layout, which ignores the search words: read it signed out
        async with _chrome_lock:
            text = await chrome.render_clean(url, _NAUKRI_JS, settle=5, scrolls=1)
    return [_job("naukri", r.get("title"), r.get("company"), r.get("location", ""), r.get("url", ""),
                 r.get("posted", "") or (f"within {posted_within} day{'s' if posted_within > 1 else ''}" if posted_within else ""),
                 salary=r.get("salary"), exp=r.get("exp"), skills=r.get("skills"))
            for r in json.loads(text)][:limit]


async def indeed_jobs(query: str, location: str = "", limit: int = 25, posted_within: int = 0, sort: str = "date",
                      page: int = 1) -> list:
    """Indeed search through the agent Chrome (read-only, paced). INDEED_DOMAIN picks the country site (default
    in.indeed.com). posted_within days is Indeed's fromage filter (1, 3, 7 or 14); a result card has no date of its
    own, so the rows say which window they were filtered to. 10-15 jobs a page."""
    host = os.environ.get("INDEED_DOMAIN", "in.indeed.com")
    url = f"https://{host}/jobs?q={quote(query)}"
    if location:
        url += f"&l={quote(location)}"
    window = _days_to_fromage(int(posted_within)) if posted_within else 0
    if window:
        url += f"&fromage={window}"
    if sort == "date":
        url += "&sort=date"
    if page > 1:
        url += f"&start={(page - 1) * 10}"
    text = await _render_rows(url, _INDEED_JS, settle=4, scrolls=1)
    out = []
    for r in json.loads(text):
        attrs = r.get("attrs") or []
        salary = next((a for a in attrs if _SALARY.search(a)), "")
        jtype = ", ".join(a for a in attrs if a != salary and a.lower() in _JOB_TYPES or "work" in a.lower() and len(a) < 40)
        posted = r.get("posted") or (f"within {window} day{'s' if window > 1 else ''}" if window else "")
        out.append(_job("indeed", r.get("title"), r.get("company"), r.get("location", ""),
                        f"https://{host}/viewjob?jk={r['jk']}", posted, salary=salary, jtype=jtype))
    return out[:limit]


# ---------------------------------------------------------------- one job in full

_NAUKRI_DETAIL_JS = """() => {
  const q = s => document.querySelector(s)?.innerText?.trim().replace(/[ \\t]+/g, ' ') || '';
  return JSON.stringify({
    title: q('h1'), company: q('[class*="jd-header-comp-name"]').replace(/\\s*[\\d.]+K?\\s*Reviews?$/i, ''),
    facts: q('[class*="exp-salary-container"]'), location: q('[class*="jhc__location"]'), stats: q('[class*="jhc__stat"]'),
    skills: [...new Set([...document.querySelectorAll('[class*="key-skill"] a, [class*="key-skill"] span')].map(e => e.innerText.trim()).filter(Boolean))],
    details: [...document.querySelectorAll('[class*="other-details"] > div')].map(e => e.innerText.trim().replace(/\\n+/g, ': ')).filter(Boolean),
    desc: q('[class*="dang-inner-html"], [class*="JDC__dang"]')});
}"""
_PAGE_TEXT_JS = "() => JSON.stringify({text: document.body ? document.body.innerText : ''})"
_INDEED_DETAIL_JS = """() => {
  const q = s => document.querySelector(s)?.innerText?.trim() || '';
  return JSON.stringify({title: q('[data-testid="vj-job-title"]'), company: q('[data-testid="vj-company-name"]'),
    header: q('[data-testid="desktop-job-header"]').split('\\n').map(s => s.trim()).filter(Boolean),
    summary: q('[data-testid="structured-job-summary"]'),
    desc: q('[data-testid="viewjob-job-content"]') || q('#jobDescriptionText') || q('main')});
}"""
_INDEED_NOISE = re.compile(r"^(apply( now| on company site)?|easily apply|save|share|report job|·|\(part of .*\)|"
                           r"posted.*|\+?\d+ (days?|hours?) ago|new|urgently hiring|\d(\.\d)?|[\d.,]+k? reviews?|"
                           r"pay information not provided)$", re.I)


def _detail_text(d: dict, max_chars: int, start: int = 0) -> str:
    """A job as a few fact lines, then its description (window `start`..`start`+max_chars)."""
    head = " · ".join(p for p in (d.get("title"), d.get("company"), d.get("location")) if p)
    facts = " · ".join(p for p in d.get("facts", []) if p)
    desc = d.get("desc", "")
    chunk = desc[start:start + max_chars]
    out = [head or d.get("url", ""), facts] if facts else [head or d.get("url", "")]
    if d.get("skills"):
        out.append("skills: " + ", ".join(d["skills"][:25]))
    out.append(f"url: {d.get('url', '')}" + (f"\napply: {d['apply_url']}" if d.get("apply_url") else "") + "\n")
    out.append(chunk or "(no description found on the page)")
    if start + max_chars < len(desc):
        out.append(f"\n[showing {start}-{start + len(chunk)} of {len(desc)}; call again with start={start + len(chunk)}]")
    return "\n".join(out)


def parse_linkedin_detail(text: str) -> dict:
    """A LinkedIn job page's innerText: its class names are hashed, but its text layout is stable: company, title,
    "place · posted · N people clicked apply", workplace and job type, "About the job", the description."""
    lines = [ln.strip() for ln in text.splitlines()]
    nonblank = [i for i, ln in enumerate(lines) if ln]
    meta = next((i for i in nonblank if "·" in lines[i] and re.search(r"\bago\b|clicked apply|applicants?|reposted|posted", lines[i], re.I)), None)
    out: dict = {"facts": [], "skills": []}
    if meta is not None:
        above = [i for i in nonblank if i < meta]
        out["title"] = lines[above[-1]] if above else ""
        out["company"] = lines[above[-2]] if len(above) > 1 else ""
        place, *rest = [p.strip() for p in lines[meta].split("·")]
        out["location"] = place
        out["facts"] += rest
        for i in [i for i in nonblank if i > meta][:8]:
            if lines[i] in ("On-site", "Remote", "Hybrid", "Full-time", "Part-time", "Contract", "Internship", "Temporary"):
                out["facts"].append(lines[i])
            if lines[i] == "Apply":
                break
    start = next((i for i in nonblank if lines[i].lower() == "about the job"), None)
    if start is not None:
        # LinkedIn's own dividers end the description; "About the company" is not one (employers write that heading
        # inside the description too). A cut that leaves almost nothing means a divider was misread: keep the rest.
        stop = next((i for i in nonblank if i > start and re.match(
            r"(show less|set alert for similar jobs|meet the hiring team|similar jobs|people also viewed|more jobs|"
            r"job search faster with premium)\b", lines[i], re.I)), len(lines))
        desc = "\n".join(lines[start + 1:stop]).strip()
        out["desc"] = desc if len(desc) >= 150 else "\n".join(lines[start + 1:]).strip()[:15000]
    else:
        out["desc"] = ""
    return out


def results_page(url: str) -> tuple | None:
    """(board, query, location) when url is a LinkedIn, Naukri or Indeed search-results page rather than one job."""
    p = urlparse(url)
    host, q = p.netloc.lower(), parse_qs(p.query)
    if "linkedin.com" in host and p.path.startswith("/jobs/search"):
        return "linkedin", (q.get("keywords") or [""])[0], (q.get("location") or [""])[0]
    if "indeed." in host and p.path.rstrip("/") == "/jobs" and q.get("q"):
        return "indeed", q["q"][0], (q.get("l") or [""])[0]
    m = re.fullmatch(r"/([a-z0-9-]+?)-jobs(?:-in-([a-z0-9-]+))?/?", p.path) if "naukri.com" in host else None
    if m and not p.path.startswith("/job-listings"):
        return "naukri", m.group(1).replace("-", " "), (m.group(2) or "").replace("-", " ")
    return None


async def job_detail(url: str, max_chars: int = 6000, start: int = 0, follow: bool = False) -> str:
    """One job in full from its URL: title, company, place, salary, experience, posted, applicants, skills and the
    whole description. LinkedIn, Naukri and Indeed pages are read in the logged-in agent Chrome with a reader built for
    each; a posting on a company's applicant system (Workday, Greenhouse, Lever, Ashby, SmartRecruiters, Workable,
    Recruitee) comes from that system's own API, complete; any other URL goes through the normal page reader. follow=True
    on an aggregator job also finds the company's own posting and reads that too."""
    host = (re.match(r"https?://([^/]+)", url) or [None, ""])[1].lower().removeprefix("www.")
    if listing := results_page(url):  # a board's search results, not one job: list them (the page itself is a JS shell)
        board, query, location = listing
        return f"(a {board} results page: its jobs, newest first; open one with jobs_search(url=<its link>))\n" + \
            await search(query, location, [board], 15)
    asked, url = url, await jobs_freehire.posting_behind(url)
    if url != asked:
        host = (re.match(r"https?://([^/]+)", url) or [None, ""])[1].lower().removeprefix("www.")
    if (d := await jobs_company.ats_detail(url)) is not None:
        d["url"] = url
        return _detail_text(d, max_chars, start)
    if any(host.endswith(h) for h in _DETAIL_HOSTS):
        d = await _DETAIL_HOSTS[next(h for h in _DETAIL_HOSTS if host.endswith(h))](url)
        if d:
            d["url"] = url
            text = _detail_text(d, max_chars, start)
            return text + await _follow_note(url, d, max_chars) if follow else text
    if host.endswith("linkedin.com") and "/jobs/view/" in url:  # the public page first: the person's account is for what needs it
        with contextlib.suppress(RuntimeError, OSError):
            d = await jobs_stable.linkedin_guest_detail(url)
            if d and len(d["desc"]) >= 300:
                text = _detail_text(d, max_chars, start)
                return text + await _follow_note(url, d, max_chars) if follow else text
        _spend_page("linkedin", "LINKEDIN_DAILY_PAGES", 120)
        async with _chrome_lock:
            _, _, raw = await chrome.render(url, timeout=45, retry_hint="call jobs_search again", settle=6,
                                            js=_PAGE_TEXT_JS)
        d = parse_linkedin_detail(json.loads(raw)["text"])
    elif host.endswith("naukri.com") and "job-listings" in url:
        async with _chrome_lock:
            _, _, raw = await chrome.render(url, timeout=45, retry_hint="call jobs_search again", settle=5,
                                            js=_NAUKRI_DETAIL_JS)
            r = json.loads(raw)
            if not r.get("title") or len(r.get("desc") or "") < 200:  # the signed-in premium layout: read the job signed out
                r = json.loads(await chrome.render_clean(url, _NAUKRI_DETAIL_JS, settle=5))
        stats = r.get("stats", "")
        d = {"title": r["title"], "company": r["company"], "location": r["location"], "skills": r["skills"],
             "facts": [r["facts"].replace("\n", " · "), *r["details"], stats.replace("\n", " ")], "desc": r["desc"]}
    elif host.endswith("indeed.com") and ("viewjob" in url or "jk=" in url):
        async with _chrome_lock:
            _, _, raw = await chrome.render(url, timeout=45, retry_hint="call jobs_search again", settle=5,
                                            js=_INDEED_DETAIL_JS)
        r = json.loads(raw)
        head = [ln for ln in r["header"] if ln != r["title"] and not _INDEED_NOISE.match(ln)]
        salary = next((ln for ln in head if _SALARY.search(ln)), "")
        types = [ln for ln in head if ln.lower() in _JOB_TYPES]
        plain = [ln for ln in head if ln not in (salary, *types)]
        company = r["company"] or (plain[0] if plain else "")
        place = next((ln for ln in plain if ln != company), "")
        desc = re.sub(r"^\s*Job details.*?\n\s*Full job description\s*\n", "", r["desc"], count=1, flags=re.S | re.I)
        d = {"title": r["title"], "company": company, "location": place, "facts": [salary, *types], "desc": desc.strip()}
    else:  # any other job page: its schema.org JobPosting (layout-independent), else the page as text
        page = await fetch.fetch(url, 25, interactive=False, deadline=60)
        d = jobs_structured.jobposting(page.body.decode("utf-8", "ignore"))
        if not d:
            return page.text if start else fetch.window(page.text, 0, max_chars)
    d["url"] = url
    text = _detail_text(d, max_chars, start)
    return text + await _follow_note(url, d, max_chars) if follow and not start else text


_DETAIL_HOSTS: dict = {**jobs_india.DETAIL, **jobs_india2.DETAIL, **jobs_india3.DETAIL, **jobs_global.DETAIL, **jobs_country.DETAIL, **jobs_freelance.DETAIL, "weworkremotely.com": jobs_remote.weworkremotely_detail, "google.com": jobs_bigtech.google_detail,
                       "atlassian.com": jobs_bigtech.atlassian_detail, "keka.com": jobs_company.keka_detail}  # host suffix -> reader(url) -> dict|None


async def _follow_note(url: str, d: dict, max_chars: int) -> str:
    """The company's own posting for an aggregator job: where it is, how it was found, and the posting itself when it
    is on an applicant system we can read. Appended to the aggregator's text."""
    target, how = d.get("apply_url") or "", "the page's apply link"
    if not target or not jobs_company.is_company_host(target):
        target, how = await jobs_company.company_posting(d.get("title", ""), d.get("company", ""), d.get("location", ""),
                                                         d.get("desc", ""))
        if not target:
            return (f"\n\n== company's own posting ==\nnot found: {how}. Open the aggregator page with the browser tool and press "
                    f"its 'Apply on company website' (the user is asked first), or open the company's careers page.")
    try:
        own = await jobs_company.ats_detail(target)
    except LookupError as e:
        return f"\n\n== company's own posting ==\n{target} (found via {how}) — {e}"
    if own is None:
        return (f"\n\n== company's own posting ==\n{target} (found via {how}). Not a system with an open API: read it with "
                f"fetch_page, or open it with the browser tool (browser action='open') to see the form and apply.")
    if "the page's" not in how and "description" not in how and jobs_company.elsewhere(d.get("location") or "", own.get("location") or ""):
        return f"\n\n== company's own posting ==\nnot found: the nearest one on the company's site is for {own['location']}, not {d['location']}."
    own["url"] = target
    own["company"] = d.get("company") or own["company"]  # the aggregator's name for it beats a Workday tenant code
    return f"\n\n== company's own posting (found via {how}) ==\n" + _detail_text(own, max_chars)


# ---------------------------------------------------------------- company resolution

_BOARD_LINK = re.compile(r"https?://[^\s\"'<>\\]*?(?:greenhouse\.io|lever\.co|ashbyhq\.com|myworkdayjobs\.com|"
                         r"workable\.com|recruitee\.com|smartrecruiters\.com)[^\s\"'<>\\]*", re.IGNORECASE)


def _parse_board(link: str):
    link = link.rstrip("\\")
    m = re.search(r"(https://[\w.-]+\.oraclecloud\.com)/hcmUI/CandidateExperience/[a-z]{2}/sites/([\w-]+)", link)
    if m:
        return "oracle", f"{m.group(1)}|{m.group(2)}"
    m = re.search(r"(?:job-boards|boards)\.greenhouse\.io/(?:embed/job_board\?for=)?([\w-]+)", link)
    if m:
        return "greenhouse", m.group(1)
    m = re.search(r"jobs\.lever\.co/([\w-]+)", link)
    if m:
        return "lever", m.group(1)
    m = re.search(r"jobs\.ashbyhq\.com/([\w.-]+)", link)
    if m:
        return "ashby", m.group(1)
    m = re.search(r"([\w-]+)\.(wd\d+)\.myworkdayjobs\.com/(?:[\w-]+/)?([\w-]+)", link)
    if m:
        return "workday", f"{m.group(1)}/{m.group(2)}/{m.group(3)}"
    m = re.search(r"apply\.workable\.com/(?!j/)([\w-]+)", link)
    if m:
        return "workable", m.group(1)
    m = re.search(r"([\w-]+)\.recruitee\.com", link)
    if m:
        return "recruitee", m.group(1)
    m = re.search(r"(?:api\.smartrecruiters\.com/v1/companies|jobs\.smartrecruiters\.com)/([\w-]+)", link)
    if m:
        return "smartrecruiters", m.group(1)
    return None


DISCOVERED = store.STATE / "jobs-companies-found.json"  # boards found by discover(); the shipped registry stays as it is


def remember_boards(boards: list) -> None:
    """Add (ats, slug) boards found by a search to the registry, so ats_search and company= know them from now on."""
    found = store.load_json(DISCOVERED)
    known = {(e["ats"], e["slug"]) for e in [*_COMPANIES.values(), *found.values()]}
    for ats, slug in boards:
        if (ats, slug) in known:
            continue
        name = (slug.split("|")[0].split("//")[-1].split(".")[0] if ats == "oracle" else slug.split("/")[0]).replace("-", " ").title()
        found[name if name not in _COMPANIES else f"{name} ({ats})"] = {"ats": ats, "slug": slug}
    store.save_json(DISCOVERED, found)
    _COMPANIES.update(found)


async def resolve_company(name: str) -> dict:
    """A company's ATS + board slug: the registry first, else read its careers page and find the board link."""
    for key, entry in _COMPANIES.items():
        if key.lower() == name.lower():
            return {"company": key, **entry}
    slug = re.sub(r"[^a-z0-9]", "", name.lower())
    urls = [f"https://www.{slug}.com/careers", f"https://{slug}.com/careers",
            f"https://{slug}.com/jobs", f"https://careers.{slug}.com", f"https://www.{slug}.com/careers/"]
    for u in urls:
        html = ""
        try:
            html = (await http(u, timeout=15, headers={"User-Agent": _UA})).text
        except Exception:  # noqa: BLE001 - a JS-heavy careers page: the fetch ladder renders it
            try:
                _, html = await fetch.fetch_text(u, timeout=20, interactive=False)
            except Exception:  # noqa: BLE001, S112
                continue
        for link in dict.fromkeys(_BOARD_LINK.findall(html)):
            parsed = _parse_board(link)
            if parsed:
                return {"company": name, "ats": parsed[0], "slug": parsed[1], "careers": u}
    raise ValueError(f"no public job board found for {name!r}; add it to jobs_companies.json manually")


# ---------------------------------------------------------------- search

def _layered(name: str, *readers, sure=()):
    """A board read several ways, in order: the first reader that returns rows answers; a reader that fails or finds
    nothing hands over to the next. The structured readers (an API, the JSON a page embeds) come first for Naukri,
    Indeed and Glassdoor because a redesign of the page doesn't break them; for LinkedIn the signed-in reader comes
    first (personalised results), the logged-out guest API second. A reader in `sure` is believed when it finds nothing:
    without that, a quiet day on Indeed was reported as the next reader's bot check."""
    async def read(query, location="", limit=25, **opts):
        problems = []
        for reader in readers:
            try:
                rows = await reader(query, location, limit, **opts)
            except chrome.LoginRequired:
                if reader is readers[-1]:
                    raise
                problems.append("login needed")
                continue
            except Exception as e:  # noqa: BLE001 - the other reader may still work
                problems.append(f"{type(e).__name__}: {e}"[:120])
                continue
            if rows:
                for row in rows:  # one board name, whichever reader answered
                    row["source"] = name
                return rows
            if reader in sure:
                return []
        if problems:
            raise RuntimeError(f"{name}: " + "; ".join(problems))
        return []
    read.__name__ = name
    return read


def _role_only(reader):
    """A board whose own search returns any gig (Guru answers "data scientist" with translation work): its rows that
    name the role."""
    async def read(query, location="", limit=25, **opts):
        return _on_topic(await reader(query, location, limit, **opts), query) if query else await reader(query, location, limit, **opts)
    read.__name__ = reader.__name__
    return read


SOURCES = {"ats": ats_search, "hn": hn_hiring, "remotive": remotive, "himalayas": himalayas,
           "remoteok": remoteok, "arbeitnow": arbeitnow,
           "linkedin": _layered("linkedin", linkedin_jobs, jobs_stable.linkedin_guest_jobs),
           "linkedin_guest": jobs_stable.linkedin_guest_jobs,  # logged out, for unattended scans: never the person's account
           "naukri": _layered("naukri", jobs_stable.naukri_json_jobs, naukri_jobs),
           "indeed": _layered("indeed", jobs_stable.indeed_graphql_jobs, jobs_stable.indeed_json_jobs, indeed_jobs, sure=(jobs_stable.indeed_graphql_jobs,)),
           **jobs_india.SOURCES, **jobs_india2.SOURCES, **jobs_india3.SOURCES, **jobs_india4.SOURCES, **jobs_freehire.SOURCES, **jobs_remote.SOURCES, **jobs_global.SOURCES, **jobs_country.SOURCES,
           "glassdoor": _layered("glassdoor", jobs_stable.glassdoor_json_jobs, jobs_india2.glassdoor_jobs),
           "companies": jobs_structured.discover,
           **jobs_freelance.SOURCES, **jobs_work.SOURCES, **jobs_nontech.SOURCES,
           **{n: _role_only(jobs_freelance.SOURCES[n]) for n in ("guru", "truelancer", "alignerr")}}  # loose or no search  # any company's own Workday/Greenhouse/Lever/Ashby/Oracle board, found by search
BOARDS = {"linkedin", "naukri", "indeed"}  # the logged-in agent Chrome: take posted_within, sort and page
INDIA = set(jobs_india.SOURCES) | set(jobs_india2.SOURCES) | set(jobs_india3.SOURCES)  # foundit, shine, hirist, iimjobs, apna: plain HTTP, same options
REMOTE = set(jobs_remote.SOURCES) | set(jobs_global.SOURCES) | set(jobs_country.SOURCES) | set(jobs_freelance.SOURCES)  # remote and global startup boards: most ignore page and posted_within (filtered here)
OPTIONED = BOARDS | INDIA | REMOTE | {"linkedin_guest"}  # the sources that get posted_within, sort and page, and are re-sorted by age
GROUPS = {**jobs_country.COUNTRY,  # a country code or group name stands for its boards
          "india": ["linkedin", "naukri", "indeed", "glassdoor", "instahyre", *jobs_india.SOURCES, "timesjobs", "unstop", "internshala"],
          "internships": ["internshala_internships", "unstop"],
          "freelance": jobs_freelance.FREELANCE,
          "aitraining": ["aitraining", "himalayas_aitraining"],  # 65 AI-training platforms in one feed (micro1,
          # handshake... are its filters) plus the Himalayas AI-training category board
          "nontech": ["urbanpro", "proz"],  # India's tutoring and translation boards
          "experts": ["maven"],  # expert networks that publish open projects; GLG, AlphaSights, Guidepoint don't
          "bounties": ["kaggle", "opire"],
          "remote": [*jobs_remote.SOURCES, "remotive", "himalayas", "remoteok", "hn"],
          "startups": [*jobs_global.SOURCES, "ats", "companies"]}
DEFAULT = ["ats", "hn", "remotive", "himalayas", "remoteok", "arbeitnow"]  # keyless; Chrome is opt-in
_BLOCKED = re.compile(r"bot check|blocked|HTTP (?:403|429)\b", re.IGNORECASE)  # the messages of a wall, for the result line
_ATTRIBUTION = {"remoteok": "Remote OK (remoteok.com) — please link back to remoteok.com",
                "remotive": "Remotive (remotive.com)", "freehire": "freehire (freehire.me)", **jobs_remote.ATTRIBUTION}


async def search(query: str, location: str = "", sources: list | None = None, limit: int = 20,
                 posted_within: int = 0, sort: str = "date", page: int = 1) -> str:
    """Jobs from the chosen sources. posted_within (days) and sort ("date" | "relevance") narrow the Chrome boards at
    the site and then every source's rows by their dates; page is 1-based and applies to the Chrome boards."""
    names = list(dict.fromkeys(m for n in (sources or DEFAULT) for m in GROUPS.get(n, [n])))  # "uk", "india"... -> boards
    unknown = [n for n in names if n not in SOURCES]
    if unknown:
        raise ValueError(f"unknown sources {unknown}; choose from {', '.join(SOURCES)}, or a group: {', '.join(GROUPS)}")
    opts = {"posted_within": posted_within, "sort": sort, "page": max(1, page)}
    runs = await asyncio.gather(*(SOURCES[n](query, location, limit, **opts) if n in OPTIONED
                                  else SOURCES[n](query, location, limit) for n in names), return_exceptions=True)
    parts, notes = [], []
    for name, payload in zip(names, runs):
        if isinstance(payload, chrome.LoginRequired):
            notes.append(f"{name}: login needed")
            parts.append(f"== {name} ==\nLOGIN NEEDED: {payload}")
            continue
        if isinstance(payload, Exception):  # a wall says so, so an empty board is never read as "no jobs"
            if _BLOCKED.search(str(payload)):
                notes.append(f"{name}: failed (blocked: {payload})"[:160])
            else:
                notes.append(f"{name}: failed ({type(payload).__name__}: {payload})"[:160])
            continue
        kept = _fresh(payload, posted_within)
        dropped = len(payload) - len(kept)
        if sort == "date" and name in OPTIONED:  # the boards' own "newest" order isn't strict: order by the posted age
            kept.sort(key=lambda j: age_hours(j["date"]) if age_hours(j["date"]) is not None else 1e6)
        notes.append(f"{name}: {len(kept)}" + (f" ({dropped} older than {posted_within}d dropped)" if dropped else ""))
        if kept:
            block = "\n".join(_line(j) for j in kept)
            if name in _ATTRIBUTION:
                block += f"\n(source: {_ATTRIBUTION[name]})"
            parts.append(f"== {name} ==\n{block}")
    return f"sources: {', '.join(notes)}\n\n" + "\n\n".join(parts)


def _money(v, cur: str) -> str:
    if v in (None, ""):
        return "?"
    v = float(v)
    if cur == "INR":
        return f"₹{v / 100000:.1f}L"
    return f"{cur + ' ' if cur and cur != 'USD' else '$'}{v / 1000:,.0f}k"


async def salary(company: str, role: str) -> str:
    """What `role` earns at `company`: levels.fyi (total compensation, mostly US/global tech) and AmbitionBox (India CTC),
    each with its sample size, read from the sites' embedded data."""
    runs = await asyncio.gather(jobs_stable.levelsfyi_salary(company, role), jobs_stable.ambitionbox_salary(company, role),
                                return_exceptions=True)
    out = []
    for name, r in zip(("levels.fyi", "AmbitionBox"), runs):
        if isinstance(r, Exception):
            out.append(f"{name}: no data ({str(r)[:100]})")
            continue
        cur = "USD" if name == "levels.fyi" else r.get("currency", "")  # levels.fyi stores amounts in USD whatever the location
        pct = r.get("percentiles") or {}
        spread = pct.get("tc") if isinstance(pct.get("tc"), dict) else pct
        band = " · ".join(f"{k} {_money(spread.get(k), cur)}" for k in ("p10", "p25", "p50", "p75", "p90") if isinstance(spread, dict) and spread.get(k))
        out.append(f"{name}: {r.get('company') or company} · {r.get('role') or role} · {r.get('location', '')} · median "
                   f"{_money(r.get('median'), cur)} a year · {r.get('count', 0)} salaries" + (f" · {band}" if band else "")
                   + (f" · as of {str(r['as_of'])[:10]}" if r.get("as_of") else ""))
    return "\n".join(out)


async def freelance_rates(role: str) -> str:
    """What independent work pays, without a company: Topmate's real 1:1-call prices in India for the matching
    services, and AI-training pay by kind of work (aitraining.jobs, live)."""
    runs = await asyncio.gather(jobs_work.topmate_rates(role), jobs_work.ai_training_pay(), return_exceptions=True)
    out = []
    if isinstance(runs[0], Exception):
        out.append(f"Topmate: no data ({type(runs[0]).__name__}: {str(runs[0])[:120]})")
    else:
        for r in runs[0]:
            if "names" in r:
                out.append("Topmate services with data: " + "; ".join(r["names"]))
                continue
            out.append(f"Topmate (India, paid 1:1 calls, {r['period']}): {r['service']} · median ₹{r['median']} a call · middle "
                       f"half ₹{r['low']}–₹{r['high']} · {r['calls']} calls, {r['experts']} experts · {r['url']}")
    out.append(f"AI-training work (aitraining.jobs): no data ({str(runs[1])[:120]})" if isinstance(runs[1], Exception)
               else "\n".join(runs[1]))
    return "\n".join(out)


async def interviews(company: str, role: str = "") -> str:
    """How interviews go at company (for role): each candidate's rounds, questions, difficulty and result from
    AmbitionBox and Glassdoor, plus the HR questions and, for a role, questions asked for it at other companies."""
    runs = await asyncio.gather(jobs_interviews.ambitionbox(company, role), jobs_interviews.glassdoor(company, role),
                                return_exceptions=True)
    out = []
    for name, r in zip(("AmbitionBox", "Glassdoor"), runs):
        if isinstance(r, Exception):
            out.append(f"== {name} ==\nno data ({type(r).__name__}: {str(r)[:160]})")
            continue
        lines = [f"== {name} == {r['total'] or '?'} interviews on file · {r['url']}"]
        for e in r["experiences"]:
            head = " · ".join(x for x in (e["role"], e["when"] or e["posted"], e["difficulty"], e["result"], e["duration"]) if x)
            lines.append(f"- {head}")
            if e.get("text"):
                lines.append("  " + e["text"].replace("\n", " / ")[:500])
            for rnd in e.get("rounds", []):
                bits = [rnd["round"]] + ([rnd["details"]] if rnd["details"] else []) + [f"Q: {q}" for q in rnd["questions"]]
                lines.append("  " + " — ".join(bits)[:400])
            lines += [f"  Q: {q[:200]}" for q in e.get("questions", [])]
        if r["hr"]:
            lines.append("HR questions: " + " | ".join(q[:120] for q in r["hr"]))
        if r["role_bank"]:
            lines.append(f"Asked for {role} at other companies: " + " | ".join(f"{q[:140]} ({c})" for q, c in r["role_bank"]))
        out.append("\n".join(lines))
    return "\n\n".join(out)


async def company_search(company: str, query: str = "", location: str = "", limit: int = 20, posted_within: int = 0) -> str:
    """One company's own board (a name or a careers/board URL), newest first when the board gives dates."""
    try:
        rows = await jobs_company.board_jobs(company, query, location, max(limit, 20) if posted_within else limit)
    except ValueError as e:
        raise ValueError(f"{e}. Search for '{company} careers' with web_search, then open the page with the browser tool "
                         f"(a company's own site can be read and applied to there).") from e
    kept = _fresh(rows, posted_within)
    kept.sort(key=lambda j: age_hours(j["date"]) if age_hours(j["date"]) is not None else 1e6)
    if not kept:
        return (f"no jobs{f' matching {query!r}' if query else ''}{f' within {posted_within} days' if posted_within else ''} "
                f"on {company}'s own board ({len(rows)} found before filtering)")
    return f"{company}: {len(kept[:limit])} jobs on its own board\n\n" + "\n".join(_line(j) for j in kept[:limit])


async def health(board: str) -> str:
    """Whether a job board still works end to end: a search returns rows with a title, company and link, those that carry
    a date include recent ones, and the first job opens in full. Raises with every problem found (a site changed its
    markup, the login expired, a bot wall); returns a one-line summary when healthy. Works for every source that takes
    posted_within (the Chrome boards, the Indian boards, the remote boards)."""
    if board not in OPTIONED:
        raise ValueError(f"board must be one of {', '.join(sorted(OPTIONED))}")
    problems: list[str] = []
    remote = board in REMOTE
    days = 14 if remote else 3  # remote boards list far fewer jobs a day
    rows = await SOURCES[board]("engineer" if remote else "data scientist", "" if remote else "Bangalore", 15,
                                posted_within=days, sort="date", page=1)
    if len(rows) < 3:
        problems.append(f"search gave {len(rows)} rows (want 3+)")
    for field in ("title", "company", "url"):
        empty = sum(1 for r in rows if not r[field])
        if empty > len(rows) // 3:
            problems.append(f"{empty} of {len(rows)} rows have no {field}")
    dated = [r for r in rows if age_hours(r["date"]) is not None]
    fresh = [r for r in dated if age_hours(r["date"]) <= days * 24]
    if dated and not fresh:
        problems.append(f"no row says it was posted in the last {days} days")
    detail_chars = 0
    if rows and rows[0]["url"]:
        text = await job_detail(rows[0]["url"], 3000)
        detail_chars = len(text)
        if detail_chars < 300:
            problems.append(f"the first job opened with only {detail_chars} characters")
        company = (rows[0]["company"].split() or [""])[0].lower()
        if company and board in BOARDS and company not in text[:400].lower():
            problems.append(f"the first job's page doesn't name {rows[0]['company']!r} (wrong page?)")
    if problems:
        raise AssertionError(f"{board}: " + "; ".join(problems))
    return f"OK {board}: {len(rows)} rows, {len(fresh)} posted in {days} days, job opens in {detail_chars} characters"
