"""More Indian job boards: TimesJobs, Unstop and Internshala (jobs and internships).

TimesJobs and Unstop are read from the JSON APIs their own pages call (plain HTTP, no browser).
Internshala's listing pages carry the rows in the JSON-LD ItemList they embed and in the
server-rendered cards; its job pages are a JavaScript app, so they are read in the agent Chrome
(read-only, paced). Every row keeps the board's own wording for its date ("3 weeks ago") or its
posted date, so jobs.age_hours can order and filter it. Nothing is clicked, filled or submitted.
"""

import ast
import html as htmllib
import json
import re
from urllib.parse import quote

import chrome
from jobs_stable import json_or_chrome
from net import http

_TIMESJOBS_LIST = "https://tjapi.timesjobs.com/search/api/v1/search/jobs/list"
_TIMESJOBS_JOB = "https://tjapi.timesjobs.com/job-api/api/jobs/public/"
_UNSTOP_SEARCH = "https://unstop.com/api/public/opportunity/search-result"
_UNSTOP_ONE = "https://unstop.com/api/v2/public/competition/"


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")


def _text(markup: str) -> str:
    """An HTML fragment as plain text."""
    t = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", markup or "")
    t = re.sub(r"<[^>]+>", " ", t)
    return re.sub(r"\s+", " ", htmllib.unescape(t)).strip()


def _ast(value):
    """Unstop sends some of its fields as a Python repr inside a JSON string."""
    if not isinstance(value, str):
        return value
    try:
        return ast.literal_eval(value)
    except (ValueError, SyntaxError):
        return None


def _within_days(rows: list, days: int) -> list:
    """Rows no older than `days` days, by the date each row carries (a row with no date is kept)."""
    if not days:
        return rows
    import jobs

    return [r for r in rows if (age := jobs.age_hours(r["date"])) is None or age <= days * 24 + 12]


def _newest(rows: list) -> list:
    """Rows newest first by their date (rows with no date last)."""
    import jobs

    return sorted(rows, key=lambda r: jobs.age_hours(r["date"]) if jobs.age_hours(r["date"]) is not None else 1e6)


# ---------------------------------------------------------------- TimesJobs

async def timesjobs_jobs(query: str, location: str = "", limit: int = 25, posted_within: int = 0,
                         sort: str = "date", page: int = 1) -> list:
    """TimesJobs search from the JSON endpoint its result page calls (tjapi.timesjobs.com/search/api/v1/search/jobs/list):
    title, company, place, skills, experience and the posted date on every row. The endpoint has no date filter and
    no sort option, so posted_within and sort are applied here (the rows carry their posted date)."""
    import jobs

    body = {"keyword": query, "company": "", "functionAreaId": "", "industry": "", "jobFunction": "",
            "jobFunctions": [], "experience": "", "location": _slug(location).replace("-", " "),
            "page": str(max(1, page)), "size": str(min(max(limit, 10), 50))}
    payload = (await http(_TIMESJOBS_LIST, json_body=body, timeout=25)).json()
    rows = []
    for r in payload.get("jobs") or []:
        low, high = r.get("lowSalary") or 0, r.get("highSalary") or 0
        salary = f"{low / 100000:g}-{high / 100000:g} Lakh/Yr" if low > 0 and high > 0 else ""
        exp = ""
        if r.get("experienceFrom") is not None or r.get("experienceTo") is not None:
            exp = f"{r.get('experienceFrom', 0)}-{r.get('experienceTo', 0)} yrs"
        jtype = r.get("jobType") or ""
        rows.append(jobs._job("timesjobs", r.get("title"), r.get("company") or r.get("hfCompany"),
                              r.get("location", ""), r.get("jobDetailUrl", ""), (r.get("postDate") or "")[:10],
                              jtype.lower() == "remote", salary=salary, exp=exp, jtype=jtype,
                              skills=[s.strip() for s in (r.get("skills") or "").split(",") if s.strip()]))
    rows = _within_days(rows, posted_within)
    if sort == "date":
        rows = _newest(rows)
    return rows[:limit]


_TIMESJOBS_JS = """() => {
  const ld = [...document.querySelectorAll('script[type="application/ld+json"]')]
    .map(s => s.textContent).find(t => t.includes('JobPosting')) || '';
  const h1 = document.querySelector('h1');
  return JSON.stringify({ld: ld.slice(0, 4000), h1: h1 ? h1.innerText.trim() : '',
    text: document.body ? document.body.innerText : ''});
}"""


async def timesjobs_detail(url: str) -> dict | None:
    """One TimesJobs job in full. The job page is a JavaScript app whose JSON API answers the site's own browser
    only, so the page is read in the agent Chrome: its schema.org JobPosting gives the title, company and posted
    date, and the text after "Job Description" the whole description. The header lines give the place, the
    experience and the salary."""
    if not re.match(r"https?://(www\.)?timesjobs\.com/job-detail/", url):
        return None
    import jobs

    async with jobs._chrome_lock:
        _, _, raw = await chrome.render(url, timeout=45, retry_hint="call jobs_search again", settle=6, js=_TIMESJOBS_JS)
    data = json.loads(raw)
    try:
        ld = json.loads(data["ld"])
    except ValueError:
        ld = {}
    text = data.get("text") or ""
    desc = text.split("Job Description", 1)[1].strip() if "Job Description" in text else ""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    h1 = data.get("h1") or ld.get("title", "")
    at = next((i for i, ln in enumerate(lines) if h1 and h1 in ln), -1)
    head = lines[at + 1:at + 5] if at >= 0 else []
    company = head[0] if head else ""
    if m := re.search(r"(\d{2}-\d{2}-\d{4})$", company):  # the company and the posted date share a line
        company = company[:m.start()].strip()
    place = head[1] if len(head) > 1 else ""
    facts = [ln for ln in head[2:] if ln]
    return {"title": h1 or ld.get("title", ""), "company": company or (ld.get("hiringOrganization") or {}).get("name", ""),
            "location": place, "facts": facts, "skills": [], "desc": desc or ld.get("description", ""),
            "apply_url": "", "date": (ld.get("datePosted") or "")[:10], "url": url}


# ---------------------------------------------------------------- Unstop

async def unstop_jobs(query: str, location: str = "", limit: int = 25, posted_within: int = 0,
                      sort: str = "date", page: int = 1) -> list:
    """Unstop's job search from the JSON endpoint its result page calls (unstop.com/api/public/opportunity/search-result):
    title, company, place, salary, skills and the eligibility tags on every row. The endpoint has no date filter and
    no sort option, so posted_within and sort are applied here."""
    import jobs

    url = (f"{_UNSTOP_SEARCH}?opportunity=jobs&page={max(1, page)}&per_page={min(max(limit, 10), 30)}"
           f"&oppstatus=open&searchTerm={quote(query)}")
    if location:
        url += f"&location={quote(location)}"
    payload = await json_or_chrome(url, "https://unstop.com/job?oppstatus=open", timeout=25)
    rows = []
    for r in (payload.get("data") or {}).get("data") or []:
        org = _ast(r.get("organisation")) or {}
        locs = _ast(r.get("locations")) or []
        detail = _ast(r.get("jobDetail")) or {}
        skills = [_ast(s) or {} for s in (_ast(r.get("required_skills")) or [])]
        place = ", ".join(dict.fromkeys(str(l.get("city") or "") for l in locs if l.get("city")))
        salary = ""
        if detail.get("min_salary") and detail.get("max_salary"):
            salary = f"{detail['min_salary'] / 100000:g}-{detail['max_salary'] / 100000:g} Lakh/Yr"
        remote = str(detail.get("type") or "").lower() in ("remote", "work_from_home", "workfromhome")
        rows.append(jobs._job("unstop", r.get("title"), org.get("name", ""), place,
                              "https://unstop.com/" + (r.get("public_url") or ""),
                              (r.get("approved_date") or r.get("updated_at") or "")[:10], remote,
                              salary=salary, jtype=detail.get("timing", ""),
                              skills=[str(s.get("skill") or s.get("skill_name") or "") for s in skills]))
    words = {w for w in re.findall(r"[a-z]+", query.lower()) if len(w) > 2}
    if words:  # its keyword match is loose (sales and CRM roles for "data scientist"): keep rows that name the role
        rows = [r for r in rows if words & set(re.findall(r"[a-z]+", (r["title"] + " " + " ".join(r.get("skills") or [])).lower()))]
    if location:  # the site's own search ignores its location filter, so the place is checked here
        wanted = set(re.findall(r"[a-z]+", location.lower()))
        rows = [r for r in rows if r["remote"] or wanted & set(re.findall(r"[a-z]+", r["location"].lower()))]
    rows = _within_days(rows, posted_within)
    if sort == "date":
        rows = _newest(rows)
    return rows[:limit]


async def unstop_detail(url: str) -> dict | None:
    """One Unstop job in full: the title, company, place, salary, skills and the whole description, from the JSON
    the job page loads (unstop.com/api/v2/public/competition/<id>)."""
    m = re.search(r"(\d+)(?:[/?#]|$)", url)
    if not re.match(r"https?://(www\.)?unstop\.com/(jobs|job)/", url) or not m:
        return None
    payload = (await http(f"{_UNSTOP_ONE}{m.group(1)}?round_lang=1", timeout=25)).json()
    c = (payload.get("data") or {}).get("competition") or {}
    if not c.get("title"):
        raise RuntimeError(f"unstop has no job {m.group(1)} any more (it was taken down); run jobs_search again.")
    org = _ast(c.get("organisation")) or {}
    locs = _ast(c.get("locations")) or []
    detail = _ast(c.get("job_detail")) or _ast(c.get("jobDetail")) or {}
    place = ", ".join(dict.fromkeys(str(l.get("city") or "") for l in locs if l.get("city")))
    facts = []
    if detail.get("min_salary") and detail.get("max_salary"):
        facts.append(f"salary: {detail['min_salary'] / 100000:g}-{detail['max_salary'] / 100000:g} Lakh/Yr")
    if detail.get("timing"):
        facts.append(f"type: {detail['timing']}")
    if c.get("end_date"):
        facts.append(f"apply by {str(c['end_date'])[:10]}")
    skills = [str(s.get("skill") or "") for s in (_ast(c.get("skills")) or []) if isinstance(s, dict)]
    return {"title": (c.get("title") or "").strip(), "company": org.get("name", ""), "location": place, "facts": facts,
            "skills": [s for s in skills if s], "desc": _text(c.get("details", "")), "apply_url": "",
            "date": (c.get("created_at") or "")[:10], "url": url}


# ---------------------------------------------------------------- Internshala

def _ld_itemlist(markup: str) -> list:
    """The rows of a listing page's JSON-LD ItemList: [{name, url}, ...]."""
    out = []
    for block in re.findall(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', markup or "", re.S):
        try:
            data = json.loads(block.strip())
        except ValueError:
            continue
        if data.get("@type") != "ItemList":
            continue
        for item in data.get("itemListElement") or []:
            if item.get("url"):
                out.append({"name": _text(item.get("name") or ""), "url": item["url"]})
    return out


def _internshala_cards(markup: str) -> list:
    """One entry per card of an Internshala listing page: its job page, title, company, place, money, duration,
    skills and how old it is."""
    cards = []
    for block in re.split(r'(?=class="container-fluid individual_internship)', markup or "")[1:]:
        href = re.search(r"data-href='([^']+)'", block) or re.search(r'data-href="([^"]+)"', block)
        if not href:
            continue
        title = re.search(r'<a[^>]*class="job-title-href"[^>]*>(.*?)</a>', block, re.S)
        company = re.search(r'<p class="company-name">(.*?)</p>', block, re.S)
        loc = re.search(r'locations">(.*?)</(?:p|div)>', block, re.S)
        money = re.search(r'<span class="desktop">\s*(.*?)\s*</span>', block, re.S) or \
            re.search(r"<span class='stipend'>(.*?)</span>", block, re.S)
        exp = re.search(r"<span>(\d+ year\(s\)|Fresher[^<]*)</span>", block)
        duration = re.search(r"<span>(\d+ Months?)</span>", block)
        age = re.search(r"<span>(\d+ (?:minutes?|hours?|days?|weeks?|months?) ago)</span>", block)
        skills = re.findall(r"<div class='job_skill'>([^<]+)</div>", block)
        cards.append({
            "path": href.group(1).strip(),
            "key": href.group(1).strip().rstrip("/").rsplit("/", 1)[-1],
            "title": _text(title.group(1)) if title else "",
            "company": _text(company.group(1)) if company else "",
            "location": _text(re.search(r"<a[^>]*>(.*?)</a>", loc.group(1), re.S).group(1)) if loc and
            re.search(r"<a[^>]*>(.*?)</a>", loc.group(1), re.S) else "",
            "salary": _text(money.group(1)) if money else "",
            "exp": exp.group(1) if exp else "",
            "duration": duration.group(1) if duration else "",
            "age": age.group(1) if age else "",
            "skills": [_text(s) for s in skills],
        })
    return cards


async def _internshala_listing(kind: str, query: str, location: str, limit: int, page: int) -> list:
    """One Internshala listing page (jobs or internships): the rows come from the JSON-LD ItemList the page embeds,
    and the company, place, money, duration and age of each row from its server-rendered card."""
    import jobs

    slug = _slug(query)
    if kind == "internships":
        path = f"internships/{slug}-internship-in-{_slug(location)}" if location else f"internships/{slug}-internship"
        source = "internshala_internships"
    else:
        path = f"jobs/{slug}-jobs-in-{_slug(location)}" if location else f"jobs/{slug}-jobs"
        source = "internshala"
    if page > 1:
        path += f"/page-{page}"
    markup = (await http(f"https://internshala.com/{path}/", timeout=30)).text
    cards = {c["key"]: c for c in _internshala_cards(markup)}
    rows = []
    for item in _ld_itemlist(markup):
        card = cards.get(item["url"].rstrip("/").rsplit("/", 1)[-1]) or {}
        title = item["name"] or card.get("title", "")
        url = "https://internshala.com" + card["path"] if card.get("path") else item["url"]
        rows.append(jobs._job(source, title, card.get("company", ""), card.get("location", ""),
                              url, card.get("age", ""),
                              exp=card.get("exp", ""), jtype=card.get("duration", ""),
                              salary=card.get("salary", ""), skills=card.get("skills", [])))
    return rows[:limit]


async def internshala_jobs(query: str, location: str = "", limit: int = 25, posted_within: int = 0,
                            sort: str = "date", page: int = 1) -> list:
    """Internshala's job listings (the JSON-LD ItemList of the listing page, with each row's company, place, salary
    and age from its card). posted_within and sort are applied here: the cards say how old a job is ("3 weeks ago")."""
    rows = await _internshala_listing("jobs", query, location, limit, page)
    rows = _within_days(rows, posted_within)
    if sort == "date":
        rows = _newest(rows)
    return rows[:limit]


async def internshala_internships(query: str, location: str = "", limit: int = 25, posted_within: int = 0,
                                  sort: str = "date", page: int = 1) -> list:
    """Internshala's internships (same listing pages, the internship ones); see internshala_jobs."""
    rows = await _internshala_listing("internships", query, location, limit, page)
    rows = _within_days(rows, posted_within)
    if sort == "date":
        rows = _newest(rows)
    return rows[:limit]


_INTERN_JS = """() => {
  const h1 = document.querySelector('h1');
  return JSON.stringify({h1: h1 ? h1.innerText.trim() : '', text: document.body ? document.body.innerText : ''});
}"""


def _internshala_has_job(data: dict) -> bool:
    """Whether a read Internshala page carries a posting (the expired ones show the home page instead)."""
    return bool(re.search(r"About the (job|internship)", data.get("text") or ""))


async def internshala_detail(url: str) -> dict | None:
    """One Internshala job or internship in full: title, company, place, stipend or salary, duration, apply-by date,
    how long ago it was posted and the whole description. The job page is a JavaScript app, so it is read in the
    agent Chrome."""
    if not re.match(r"https?://(www\.)?internshala\.com/(job|internship)/details?/", url):
        return None
    import jobs

    async def read(target: str) -> dict:
        async with jobs._chrome_lock:
            _, _, raw = await chrome.render(target, timeout=45, retry_hint="call jobs_search again", settle=7,
                                            js=_INTERN_JS)
        return json.loads(raw)

    data = await read(url)
    if not _internshala_has_job(data):
        # the site spells its job pages both /job/detail/ and /job/details/; the other one may carry the posting
        other = url.replace("/details/", "/detail/") if "/details/" in url else url.replace("/detail/", "/details/")
        if other != url:
            second = await read(other)
            if _internshala_has_job(second):
                data, url = second, other
    if not _internshala_has_job(data):
        raise RuntimeError(f"this Internshala page has no posting on it (the job expired or the link is wrong): {url}")
    lines = [ln.strip() for ln in (data.get("text") or "").splitlines() if ln.strip()]
    h1 = data.get("h1") or ""
    title = h1.replace(" - Internship", "").strip()
    labels = ("START DATE", "DURATION", "STIPEND", "CTC (ANNUAL)", "SALARY", "EXPERIENCE", "APPLY BY")
    first_label = next((i for i, ln in enumerate(lines) if ln in labels), len(lines))
    facts = []
    i = first_label
    while i < len(lines) - 1 and len(facts) < 8:
        if lines[i] in labels and lines[i + 1] not in labels:
            facts.append(f"{lines[i]}: {lines[i + 1]}")
            i += 2
        else:
            i += 1
    head = [ln for ln in lines[max(0, first_label - 3):first_label] if ln]
    if head and head[0] == title:  # the page repeats the title under the heading
        head = head[1:]
    company = head[0] if head else ""
    place = head[1] if len(head) > 1 else ""
    facts += [ln for ln in lines if re.match(r"Posted .* ago", ln)]
    desc = ""
    for marker in ("About the internship", "About the job"):
        if marker in lines:
            start = lines.index(marker) + 1
            stop = next((j for j in range(start, len(lines))
                         if lines[j] in ("Skill(s) required", "Who can apply", "Other requirements")), len(lines))
            desc = "\n".join(lines[start:stop])
            break
    skills = []
    if "Skill(s) required" in lines:
        i = lines.index("Skill(s) required") + 1
        for ln in lines[i:]:
            if re.match(r"(Earn certifications|Learn |Who can apply|Other requirements|About |Number of openings|Salary)", ln):
                break
            skills.append(ln)
    return {"title": title, "company": company, "location": place, "facts": facts, "skills": skills[:25],
            "desc": desc.strip(), "apply_url": "", "url": url}


SOURCES = {
    "timesjobs": timesjobs_jobs,
    "unstop": unstop_jobs,
    "internshala": internshala_jobs,
    "internshala_internships": internshala_internships,
}
DETAIL = {
    "timesjobs.com": timesjobs_detail,
    "unstop.com": unstop_detail,
    "internshala.com": internshala_detail,
}
