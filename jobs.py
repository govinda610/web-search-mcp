"""Job search for an India-based ML/AI engineer: keyless public ATS boards (Greenhouse, Lever,
Ashby, SmartRecruiters, Workable, Recruitee, Workday) over a shipped company registry, HN "Who is
hiring", remote boards (Remotive, Himalayas, RemoteOK, Arbeitnow), and the logged-in agent Chrome
for LinkedIn and Naukri (read-only, human-paced).

Each source is one small async function: (query, location, limit) -> list of job dicts
{source, title, company, location, remote, date, url}. Requests go through media.http (1 req/s/host,
Tor fallback). Chrome sources are opt-in via `sources`; a login wall raises chrome.LoginRequired.
"""
import asyncio
import calendar
import html as htmllib
import json
import re
import time
from pathlib import Path
from urllib.parse import quote

import chrome
import fetch
from media import http

_UA = "web-search-mcp/1.0 (+https://github.com/govinda610/web-search-mcp)"
_COMPANIES: dict = json.loads((Path(__file__).parent / "jobs_companies.json").read_text())
_chrome_lock = asyncio.Lock()  # simultaneous CDP targets can abort one another's navigation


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


def _remote(location: str, text: str = "") -> bool:
    return bool(re.search(r"\bremote\b|\bwork from home\b|\bwfh\b", _norm(location + " " + text)))


def _job(source, title, company, location, url, date="", remote=False) -> dict:
    return {"source": source, "title": _clean(title, 160), "company": _clean(company, 80),
            "location": _clean(location, 120), "remote": bool(remote) or _remote(location),
            "date": date or "", "url": url}


def _line(j: dict) -> str:
    parts = [j["title"], j["company"], j["location"] or ("Remote" if j["remote"] else "")]
    if j["remote"]:
        parts.append("remote")
    if j["date"]:
        parts.append(j["date"])
    parts.append(j["url"])
    return " · ".join(p for p in parts if p)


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
                        j.get("url") or j.get("shortlink", ""), (j.get("published_on") or "")[:10],
                        j.get("telecommuting")))
    return out


async def recruitee(slug: str, company: str = "") -> list:
    d = (await http(f"https://{slug}.recruitee.com/api/offers/")).json()
    return [_job("recruitee", j.get("title"), company or slug, j.get("location", ""),
                 j.get("careers_url", ""), (j.get("created_at") or "")[:10]) for j in d.get("offers", [])]


async def workday(tenant: str, wd: str, site: str, company: str = "", query: str = "") -> list:
    base = f"https://{tenant}.{wd}.myworkdayjobs.com"
    d = (await http(f"{base}/wday/cxs/{tenant}/{site}/jobs",
                    json_body={"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": query})).json()
    return [_job("workday", j.get("title"), company or tenant, j.get("locationsText", ""),
                 base + j.get("externalPath", ""), j.get("postedOn", "")) for j in d.get("jobPostings", [])]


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
    return []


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
    return [_job("remotive", j.get("title"), j.get("company_name"), j.get("candidate_required_location", ""),
                 j.get("url", ""), (j.get("publication_date") or "")[:10], True) for j in d.get("jobs", [])]


async def himalayas(query: str, location: str = "", limit: int = 20) -> list:
    d = (await http(f"https://himalayas.app/jobs/api/search?query={quote(query)}&limit={limit}")).json()
    out = []
    for j in d.get("jobs", []):
        url = j.get("applicationLink") or j.get("guid") or f"https://himalayas.app/companies/{j.get('companySlug')}/jobs"
        date = time.strftime("%Y-%m-%d", time.gmtime(j["pubDate"])) if j.get("pubDate") else ""
        loc = ", ".join(j.get("locationRestrictions") or []) or "Worldwide"
        out.append(_job("himalayas", j.get("title"), j.get("companyName"), loc, url, date, True))
    return out


async def remoteok(query: str, location: str = "", limit: int = 20) -> list:
    d = (await http("https://remoteok.com/api")).json()
    words, out = _words(query), []
    for j in d[1:] if isinstance(d, list) else []:  # first element is the legal notice
        title = j.get("position", "")
        tags = " ".join(j.get("tags", []) if isinstance(j.get("tags"), list) else [])
        if words and not (words & _words(title + " " + tags)):
            continue
        out.append(_job("remoteok", title, j.get("company"), j.get("location", ""),
                        j.get("url", ""), (j.get("date") or "")[:10], True))
        if len(out) >= limit:
            break
    return out


async def arbeitnow(query: str, location: str = "", limit: int = 20) -> list:
    d = (await http("https://www.arbeitnow.com/api/job-board-api")).json()
    words, out = _words(query), []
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
    return {title:g('a.title'), company:g('a.comp-name'), location:g('.locWdth'),
            posted:g('.job-post-day'), url:t?t.href:''};
  }));
}"""


async def linkedin_jobs(query: str, location: str = "", limit: int = 25) -> list:
    """LinkedIn Jobs search through the logged-in agent Chrome (read-only, paced)."""
    url = f"https://www.linkedin.com/jobs/search/?keywords={quote(query)}"
    if location:
        url += f"&location={quote(location)}"
    async with _chrome_lock:
        _, _, text = await chrome.render(url, timeout=45, retry_hint="call jobs_search again",
                                         settle=6, scrolls=2, js=_LINKEDIN_JS)
    return [_job("linkedin", r.get("title"), r.get("company"), r.get("location", ""),
                 r.get("url", ""), r.get("posted", ""), r.get("remote")) for r in json.loads(text)][:limit]


async def naukri_jobs(query: str, location: str = "", limit: int = 25) -> list:
    """Naukri search through the agent Chrome (read-only, paced)."""
    slug = re.sub(r"[^a-z0-9]+", "-", query.lower()).strip("-")
    url = f"https://www.naukri.com/{slug}-jobs"
    if location:
        url += "-in-" + re.sub(r"[^a-z0-9]+", "-", location.lower()).strip("-")
    async with _chrome_lock:
        _, _, text = await chrome.render(url, timeout=45, retry_hint="call jobs_search again",
                                         settle=5, scrolls=1, js=_NAUKRI_JS)
    return [_job("naukri", r.get("title"), r.get("company"), r.get("location", ""),
                 r.get("url", ""), r.get("posted", "")) for r in json.loads(text)][:limit]


# ---------------------------------------------------------------- company resolution

_BOARD_LINK = re.compile(r"https?://[^\s\"'<>\\]*?(?:greenhouse\.io|lever\.co|ashbyhq\.com|myworkdayjobs\.com|"
                         r"workable\.com|recruitee\.com|smartrecruiters\.com)[^\s\"'<>\\]*", re.IGNORECASE)


def _parse_board(link: str):
    link = link.rstrip("\\")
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

SOURCES = {"ats": ats_search, "hn": hn_hiring, "remotive": remotive, "himalayas": himalayas,
           "remoteok": remoteok, "arbeitnow": arbeitnow, "linkedin": linkedin_jobs, "naukri": naukri_jobs}
DEFAULT = ["ats", "hn", "remotive", "himalayas", "remoteok", "arbeitnow"]  # keyless; Chrome is opt-in
_ATTRIBUTION = {"remoteok": "Remote OK (remoteok.com) — please link back to remoteok.com",
                "remotive": "Remotive (remotive.com)"}


async def search(query: str, location: str = "", sources: list | None = None, limit: int = 20) -> str:
    names = sources or DEFAULT
    unknown = [n for n in names if n not in SOURCES]
    if unknown:
        raise ValueError(f"unknown sources {unknown}; choose from {', '.join(SOURCES)}")
    runs = await asyncio.gather(*(SOURCES[n](query, location, limit) for n in names), return_exceptions=True)
    parts, notes = [], []
    for name, payload in zip(names, runs):
        if isinstance(payload, chrome.LoginRequired):
            notes.append(f"{name}: login needed")
            parts.append(f"== {name} ==\nLOGIN NEEDED: {payload}")
            continue
        if isinstance(payload, Exception):
            notes.append(f"{name}: failed ({type(payload).__name__}: {payload})"[:160])
            continue
        notes.append(f"{name}: {len(payload)}")
        if payload:
            block = "\n".join(_line(j) for j in payload)
            if name in _ATTRIBUTION:
                block += f"\n(source: {_ATTRIBUTION[name]})"
            parts.append(f"== {name} ==\n{block}")
    return f"sources: {', '.join(notes)}\n\n" + "\n\n".join(parts)
