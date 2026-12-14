"""Glassdoor India jobs, read-only through the agent Chrome.

The result cards expose stable data-test attributes. Instahyre and Cutshort are not
included: when probed, both were logged out; Instahyre ignored its keyword and
Cutshort rendered no job cards.
"""

import json
import re
from urllib.parse import quote

import chrome

_BASE = "https://www.glassdoor.co.in"
_CITY_IDS = {"bangalore": "2940587", "bengaluru": "2940587"}


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def _glassdoor_url(query: str, location: str, posted_within: int, sort: str, page: int) -> str:
    """Glassdoor's SRCH path where the city id is known, otherwise its resolving search URL."""
    params = []
    if posted_within:
        params.append(f"fromAge={int(posted_within)}")
    if sort == "date":
        params.append("sortBy=date_desc")
    city_id = _CITY_IDS.get(location.strip().lower())
    if location and not city_id:
        params += [f"sc.keyword={quote(query)}", f"locKeyword={quote(location)}"]
        if page > 1:
            params.append(f"p={page}")
        return f"{_BASE}/Job/jobs.htm?" + "&".join(params)
    role_start = len(location) + 1 if location else 0
    srch = f"KE{role_start},{role_start + len(query)}"
    if location:
        srch = f"IL.0,{len(location)}_IC{city_id}_{srch}"
    name = f"{_slug(location + ' ' + query)}-jobs-SRCH_{srch}"
    suffix = f"_IP{page}" if page > 1 else ""
    return f"{_BASE}/Job/{name}{suffix}.htm" + ("?" + "&".join(params) if params else "")


def _posted(age: str) -> str:
    """Turn Glassdoor's compact 24h/7d/30d+ into wording jobs.age_hours understands."""
    m = re.fullmatch(r"(\d+)(h|d|w|mo)(\+?)", (age or "").strip(), re.I)
    if not m:
        return age or ""
    unit = {"h": "hours", "d": "days", "w": "weeks", "mo": "months"}[m[2].lower()]
    return f"{m[1]}{m[3]} {unit} ago"


_GLASSDOOR_JS = r"""() => JSON.stringify([...document.querySelectorAll('li[data-test="jobListing"]')].map(c => {
  const q = s => c.querySelector(s)?.innerText?.trim() || '';
  const a = c.querySelector('a[data-test="job-title"]');
  const employer = c.querySelector('[id^="job-employer-"]');
  const lines = (employer?.innerText || '').split('\n').map(s => s.trim()).filter(Boolean);
  const rating = lines.find(s => /^\d(\.\d)?$/.test(s)) || '';
  const company = lines.find(s => s !== rating) ||
    (c.querySelector('[id^="job-employer-"] img')?.alt || '').replace(/ Logo$/, '');
  const skills = (q('[data-test="descSnippet"]').match(/Skills:\s*([^\n]+)/i) || [])[1] || '';
  return {title: a?.innerText?.trim() || '', company, rating,
    location: q('[data-test="emp-location"]'), salary: q('[data-test="detailSalary"]'),
    age: q('[data-test="job-age"]'), url: a?.href || '',
    skills: skills.split(',').map(s => s.trim()).filter(Boolean)};
}))"""


async def glassdoor_jobs(query: str, location: str = "", limit: int = 25, posted_within: int = 0,
                         sort: str = "date", page: int = 1) -> list:
    """Glassdoor India cards in the agent Chrome: rating, salary estimate, skills and posting age.
    fromAge filters age at the site, date_desc sorts newest first, and _IPN selects result page N.
    Glassdoor has only about 30 cards a page. Unknown cities use its locKeyword resolver."""
    import jobs

    url = _glassdoor_url(query, location, posted_within, sort, max(1, page))
    async with jobs._chrome_lock:
        _, _, text = await chrome.render(url, timeout=45, retry_hint="call jobs_search again", settle=5,
                                         scrolls=1, js=_GLASSDOOR_JS)
    out = []
    for r in json.loads(text):
        job = jobs._job("glassdoor", r.get("title"), r.get("company"), r.get("location", ""),
                        r.get("url", ""), _posted(r.get("age", "")), salary=r.get("salary"),
                        skills=r.get("skills"))
        job["rating"] = r.get("rating", "")
        out.append(job)
    return out[:limit]


_GLASSDOOR_DETAIL_JS = r"""() => {
  const q = s => document.querySelector(s)?.innerText?.trim() || '';
  const header = q('[data-test="job-details-header"]');
  const external = [...document.querySelectorAll('a[href^="http"]')].find(a =>
    /apply/i.test(a.innerText || '') && !/glassdoor\./i.test(new URL(a.href).hostname));
  return JSON.stringify({title: q('h1'), header,
    location: q('[data-test="location"]'),
    desc: q('[data-test="jobDescriptionContent"]') || q('[class*="JobDetails_jobDescription"]'),
    apply_url: external?.href || ''});
}"""


def parse_glassdoor_detail(raw: dict, url: str) -> dict:
    """Map the detail reader's stable header/description text to the common detail contract."""
    lines = [ln.strip() for ln in (raw.get("header") or "").splitlines() if ln.strip()]
    title = raw.get("title", "")
    company = next((ln for ln in lines if ln != title and not re.fullmatch(r"\d(\.\d)?", ln)), "")
    salary = next((ln for ln in lines if re.search(r"₹|\bINR\b|per year|/yr", ln, re.I)), "")
    desc = re.sub(r"\n?Show more\s*$", "", raw.get("desc") or "", flags=re.I).strip()
    return {"title": title, "company": company, "location": raw.get("location", ""),
            "facts": [salary] if salary else [], "skills": [], "desc": desc,
            "apply_url": raw.get("apply_url", ""), "url": url}


async def glassdoor_detail(url: str) -> dict | None:
    """One Glassdoor job's description and employer apply link, if publicly shown."""
    if not re.match(r"https?://(www\.)?glassdoor\.co\.in/job-listing/", url):
        return None
    import jobs

    async with jobs._chrome_lock:
        _, _, text = await chrome.render(url, timeout=45, retry_hint="call jobs_search again", settle=5,
                                         js=_GLASSDOOR_DETAIL_JS)
    d = parse_glassdoor_detail(json.loads(text), url)
    if not d["title"]:
        raise RuntimeError("Glassdoor showed no job details (the job expired or a bot wall appeared); "
                           "run jobs_search again for current links.")
    return d


SOURCES = {"glassdoor": glassdoor_jobs}
DETAIL = {"glassdoor.co.in": glassdoor_detail}
