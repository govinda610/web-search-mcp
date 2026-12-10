"""Indian job boards that need no login: foundit (ex-Monster India), Shine, Hirist, iimjobs and Apna.

foundit, Hirist and iimjobs are read from the JSON endpoints their own result pages call (plain HTTP, no Chrome);
Shine and Apna are server-rendered HTML. Every row keeps the board's own posted wording ("20 hours ago") or its
posted date, so jobs.age_hours can order and filter it. Read-only: nothing is clicked, filled or submitted.
"""

import html as htmllib
import re
import time
from urllib.parse import quote

from net import http

_FOUNDIT = "https://www.foundit.in"
_FOUNDIT_HEADERS = {
    "Referer": f"{_FOUNDIT}/srp/results"
}  # the middleware answers 400 without it
_SALARY_WORDS = re.compile(
    r"not disclosed|lakh|₹|\binr\b|\bpa\b|per (?:year|month|annum)", re.I
)
_EXP_WORDS = re.compile(r"\byrs?\b|\byears?\b|fresher", re.I)


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def _text(markup: str) -> str:
    """HTML fragment (a job description) as plain text with line breaks kept."""
    t = re.sub(r"<(script|style)\b.*?</\1>", " ", markup or "", flags=re.S | re.I)
    t = re.sub(r"<\s*(br|/p|/li|/div|/h\d|/tr)\s*/?>", "\n", t, flags=re.I)
    t = htmllib.unescape(re.sub(r"<[^>]+>", " ", t))
    t = re.sub(
        r"[ \t\r\f\v]+", " ", re.sub(r" *\n *", "\n", t)
    )  # blank lines and padding around breaks go
    return re.sub(r" +([.,;:!?])", r"\1", t).strip()[
        :20000
    ]  # a tag removed inside a sentence must not leave " ."


def _page_lines(markup: str) -> list:
    """A server-rendered page as its visible text lines (what innerText would give), tags stripped."""
    t = re.sub(
        r"<(script|style|svg|noscript)\b.*?</\1>", "", markup or "", flags=re.S | re.I
    )
    t = htmllib.unescape(re.sub(r"<[^>]+>", "\n", t))
    return [ln.strip() for ln in t.splitlines() if ln.strip()]


def _iso(ms: int) -> str:
    """Epoch milliseconds as YYYY-MM-DD (what a job row's posted date looks like on the board)."""
    try:
        return time.strftime("%Y-%m-%d", time.gmtime(ms / 1000)) if ms else ""
    except (OverflowError, OSError, ValueError):
        return ""


def _lakh(low: float, high: float) -> str:
    """foundit's yearly rupee figures as the wording Indian boards use ("1.5-4.5 Lakh/Yr")."""
    if not high:
        return ""
    lo, hi = low / 100000, high / 100000
    return f"{lo:g} Lakh/Yr" if lo == hi else f"{lo:g}-{hi:g} Lakh/Yr"


def _salary(low, high) -> str:
    try:
        return _lakh(float(low or 0), float(high or 0))
    except (TypeError, ValueError):
        return ""


def _split_skills(text: str) -> list:
    return [s.strip() for s in re.split(r",\s*", text or "") if s.strip()]


def _external(url: str, *own_hosts: str) -> str:
    """An apply link only when it leaves the board's own site."""
    url = (url or "").strip()
    if not url.startswith("http"):
        return ""
    host = (
        (re.match(r"https?://([^/]+)", url) or [None, ""])[1]
        .lower()
        .removeprefix("www.")
    )
    return "" if any(host.endswith(h) for h in own_hosts) else url


def _job_id(url: str) -> str:
    """The numeric job id that foundit, Hirist and iimjobs put at the end of a job URL."""
    return (re.search(r"-(\d+)/?(?:[?#].*)?$", url.split("://", 1)[-1]) or [None, ""])[
        1
    ]


# ---------------------------------------------------------------- foundit (Monster India)


def _foundit_rows(payload: dict) -> list:
    """The job list wherever foundit wraps it (the envelope differs slightly between requests)."""
    stack = [payload]
    while stack:
        node = stack.pop(0)
        if isinstance(node, dict):
            rows = node.get("data")
            if isinstance(rows, list) and any(
                isinstance(r, dict) and "jdUrl" in r for r in rows
            ):
                return [
                    r
                    for r in rows
                    if isinstance(r, dict) and r.get("title") and r.get("jdUrl")
                ]
            stack.extend(node.values())
    return []


async def foundit_jobs(
    query: str,
    location: str = "",
    limit: int = 25,
    posted_within: int = 0,
    sort: str = "date",
    page: int = 1,
) -> list:
    """foundit.in search from the JSON endpoint its results page calls (foundit.in/middleware/jobsearch).
    sort "date" is its newest-first order (sort=2); page moves the start offset. The page's postedDate filter
    changes nothing on this endpoint, so posted_within is left to the caller: every row carries "N hours ago"."""
    import jobs

    url = (
        f"{_FOUNDIT}/middleware/jobsearch?sort={2 if sort == 'date' else 1}&limit={limit}"
        f"&start={(page - 1) * limit}&query={quote(query)}"
    )
    if location:
        url += f"&locations={quote(location)}"
    rows = _foundit_rows((await http(url, headers=_FOUNDIT_HEADERS, timeout=20)).json())
    return [
        jobs._job(
            "foundit",
            r["title"],
            r.get("companyName", ""),
            r.get("locations", ""),
            _FOUNDIT + r["jdUrl"],
            r.get("postedBy") or "",
            _remote(r),
            salary=_foundit_salary(r),
            exp=r.get("exp", ""),
            jtype=", ".join(r.get("employmentTypes") or []),
            skills=_split_skills(r.get("skills", "")),
        )
        for r in rows
    ][:limit]


def _remote(row: dict) -> bool:
    return bool(row.get("workFromHome")) or bool(
        re.search(r"\bremote\b|work from home", str(row.get("locations", "")), re.I)
    )


def _foundit_salary(row: dict) -> str:
    if row.get("salary") in ("", "0-0 INR", None):
        return ""
    return (
        _salary(
            (row.get("minimumSalary") or {}).get("absoluteValue"),
            (row.get("maximumSalary") or {}).get("absoluteValue"),
        )
        or row["salary"]
    )


def _foundit_detail_url(url: str) -> str:
    """The job page's id, or "" when this is not a foundit job page."""
    return _job_id(url) if re.match(r"https?://(www\.)?foundit\.in/job/", url) else ""


async def foundit_detail(url: str) -> dict | None:
    """One foundit job from the JSON its job page loads (middleware/jobdetail/<id>): experience, salary, type,
    skills, the description and the employer's own apply link when the posting redirects to one."""
    job_id = _foundit_detail_url(url)
    if not job_id:
        return None
    payload = (
        await http(
            f"{_FOUNDIT}/middleware/jobdetail/{job_id}",
            headers=_FOUNDIT_HEADERS,
            timeout=20,
        )
    ).json()
    r = payload.get("jobDetailResponse")
    if not isinstance(r, dict) or not r.get("title"):
        raise RuntimeError(
            f"foundit has no job {job_id} any more (it was taken down or the id is wrong); "
            "run jobs_search again for a current list."
        )
    cities = ", ".join(
        c["city"]
        for c in r.get("locations") or []
        if isinstance(c, dict) and c.get("city")
    )
    exp = f"{(r.get('minimumExperience') or {}).get('years', '?')}-{(r.get('maximumExperience') or {}).get('years', '?')} Years"
    skills = [
        s["text"]
        for s in (r.get("skills") or []) + (r.get("itSkills") or [])
        if isinstance(s, dict) and s.get("text")
    ]
    return {
        "title": r["title"],
        "company": (r.get("company") or {}).get("name") or r.get("companyName", ""),
        "location": cities,
        # facts with nothing behind them (an undisclosed salary) are dropped
        "facts": [
            f
            for f in (
                _salary(
                    (r.get("minimumSalary") or {}).get("absoluteValue"),
                    (r.get("maximumSalary") or {}).get("absoluteValue"),
                ),
                exp,
                ", ".join(r.get("employmentTypes") or r.get("jobTypes") or []),
                ", ".join(r.get("functions") or []),
                "Posted " + (r.get("postedAt") or ""),
            )
            if f.strip(" -?")
        ],
        "skills": list(dict.fromkeys(skills)),
        "desc": _text(r.get("description")),
        "apply_url": _external(
            r.get("applyUrl") or r.get("redirectUrl"), "foundit.in", "monsterindia.com"
        ),
        "url": url,
    }


# ---------------------------------------------------------------- Shine


def _shine_url(query: str, location: str, page: int, sort: str) -> str:
    path = f"{_slug(query)}-jobs" + (f"-in-{_slug(location)}" if location else "")
    return (
        f"https://www.shine.com/job-search/{path}"
        + (f"-{page}" if page > 1 else "")
        + f"?sort={2 if sort == 'date' else 1}"
    )


def _shine_cards(markup: str) -> list:
    """One entry per result card: its job URL and its visible lines (company, posted, title, exp, salary, place...)."""
    cards = []
    for card in re.findall(
        r"<article\b(?=[^>]*itemProp=\"itemListElement\")[^>]*>(.*?)</article>",
        markup,
        re.S,
    ):
        url = (re.search(r'itemProp="url" content="([^"]+)"', card) or [None, ""])[1]
        title = (re.search(r"<h2\b[^>]*>(.*?)</h2>", card, re.S) or [None, ""])[1]
        if url and title:
            cards.append(
                {
                    "url": htmllib.unescape(url),
                    "title": _page_lines(title)[0],
                    "lines": _page_lines(card),
                }
            )
    return cards


def _shine_row(card: dict) -> tuple:
    """(title, company, posted, exp, salary, location, skills) from a card's line order, which is stable:
    logo initials, company, posted, chips, title, experience, salary, location, "Required:", skills..."""
    lines = card["lines"]
    posted = next(
        (
            i
            for i, ln in enumerate(lines)
            if re.search(r"\bago\b|just now|^today$", ln, re.I)
        ),
        None,
    )
    # the company name sits just above the posted age, sometimes behind a "·" separator line
    company = (
        next(
            (ln for ln in lines[:posted][::-1] if re.search(r"\w", ln)),
            "",
        )
        if posted
        else ""
    )
    exp, salary, place = "", "", ""
    rest = (
        lines[lines.index(card["title"]) + 1 : lines.index(card["title"]) + 4]
        if card["title"] in lines
        else []
    )
    skills = []
    if "Required:" in lines:
        start = lines.index("Required:") + 1
        skills = [
            ln.lstrip("· ")
            for ln in lines[start : start + 10]
            if len(ln) > 1 and ln not in ("Apply", "Share")
        ]
    for ln in rest:
        if _SALARY_WORDS.search(ln) and ln != "Not Disclosed":
            salary = ln
        elif _EXP_WORDS.search(ln):
            exp = ln
        else:
            place = ln
    return (
        card["title"],
        company,
        (lines[posted] if posted is not None else ""),
        exp,
        salary,
        place,
        skills,
    )


async def shine_jobs(
    query: str,
    location: str = "",
    limit: int = 25,
    posted_within: int = 0,
    sort: str = "date",
    page: int = 1,
) -> list:
    """Shine.com search from the server-rendered result list (plain HTML, no JSON endpoint).
    sort "date" is Shine's "Most recent" (sort=2); page N is the path suffix "-N". Shine has no posted-age
    filter in the URL, so posted_within is left to the caller: every row says "N hours ago"."""
    import jobs

    markup = (await http(_shine_url(query, location, page, sort), timeout=20)).text
    out = []
    for card in _shine_cards(markup):
        title, company, posted, exp, salary, place, skills = _shine_row(card)
        out.append(
            jobs._job(
                "shine",
                title,
                company,
                place,
                card["url"],
                posted,
                exp=exp,
                salary=salary,
                skills=skills,
            )
        )
    return out[:limit]


def parse_shine_detail(lines: list) -> dict:
    """A Shine job page's visible lines. Around the "Location" label the order is fixed: title, posted, company,
    Location (1-3 lines), Experience, Salary, Type; then "Skills For This Role", "Job Description", "Industry"."""
    out: dict = {
        "title": "",
        "company": "",
        "location": "",
        "facts": [],
        "skills": [],
        "desc": "",
        "apply_url": "",
    }
    try:
        at = lines.index("Location")
    except ValueError:
        return out
    out["title"] = lines[at - 3]
    out["company"] = lines[at - 1]
    out["facts"].append(f"posted: {lines[at - 2]}")
    end = next(i for i in range(at + 1, len(lines)) if lines[i] == "Experience")
    out["location"] = ", ".join(
        ln for ln in lines[at + 1 : end] if ln not in (",", ",", "·")
    )
    for label, key in (("Experience", "exp"), ("Salary", "salary"), ("Type", "jtype")):
        if lines[end] == label:
            value = lines[end + 1] if end + 1 < len(lines) else ""
            out[key] = "" if value == "Not Disclosed" else value
            end += 2
    if "Skills For This Role" in lines:
        a = lines.index("Skills For This Role") + 1
        b = next((i for i in range(a, len(lines)) if lines[i] == "Job Description"), a)
        out["skills"] = [
            ln
            for ln in lines[a:b]
            if len(ln) > 1 and not re.fullmatch(r"\d+|skills?", ln, re.I)
        ]
    if "Job Description" in lines:
        a = lines.index("Job Description") + 1
        b = next(
            (
                i
                for i in range(a, len(lines))
                if lines[i]
                in ("Industry", "Department", "Read full description", "Similar Jobs")
            ),
            len(lines),
        )
        out["desc"] = "\n".join(lines[a:b])
    out["facts"] = [
        f"{label}: {out[key]}"
        for label, key in (
            ("experience", "exp"),
            ("salary", "salary"),
            ("type", "jtype"),
        )
        if out.get(key)
    ] + out["facts"]
    return out


async def shine_detail(url: str) -> dict | None:
    """One Shine job from its server-rendered page: experience, salary, type, skills and the description.
    Shine's Apply button works inside its own site, so apply_url stays empty."""
    if not re.match(r"https?://(www\.)?shine\.com/jobs/", url):
        return None
    d = parse_shine_detail(_page_lines((await http(url, timeout=20)).text))
    if not d["title"]:
        raise RuntimeError(
            f"this Shine page has no job on it (taken down or not a job URL): {url}"
        )
    d.pop("exp", None), d.pop("salary", None), d.pop("jtype", None)
    return {**d, "url": url}


# ---------------------------------------------------------------- Hirist and iimjobs (one API)

_IMJOBS = {
    "hirist": ("hirist.com", "hirist.com"),
    "iimjobs": ("iimjobs.com", "iimjobs.com"),
}  # name -> (site host, api host)


async def _imjobs_jobs(
    name: str, query: str, location: str, limit: int, posted_within: int, page: int
) -> list:
    """Hirist and iimjobs share a Next.js site and one search API (gladiator.<site>/job/search).
    posted_within days is the API's posting filter; page is 0-based there. It has no sort option, so rows come in
    the site's own relevance order with their posted date."""
    import jobs

    api = _IMJOBS[name][1]
    url = (
        f"https://gladiator.{api}/job/search?query={quote(query)}&page={page - 1}&posting={int(posted_within)}"
        f"&industry=&size={limit}"
    )
    if location:
        url += f"&locations={quote(location)}"
    out = []
    for r in (await http(url, timeout=20)).json().get("data") or []:
        place = r.get("createdByAlias") or "/".join(
            l.get("name", "") for l in r.get("locations") or []
        )
        salary = (
            ""
            if r.get("hideSal") or not r.get("maxSal")
            else f"{r['minSal']}-{r['maxSal']} LPA"
        )
        company = (r.get("companyData") or {}).get("companyName") or ""
        out.append(
            jobs._job(
                name,
                r.get("title", ""),
                company,
                place,
                r.get("jobDetailUrl", ""),
                _iso(r.get("createdTime")),
                bool(r.get("workFromHome")),
                salary=salary,
                exp=f"{r['min']}-{r['max']} yrs"
                if r.get("min") or r.get("max")
                else "",
                skills=[
                    t["name"]
                    for t in r.get("tags") or []
                    if isinstance(t, dict) and t.get("name")
                ],
            )
        )
    return out[:limit]


async def hirist_jobs(
    query: str,
    location: str = "",
    limit: int = 25,
    posted_within: int = 0,
    sort: str = "date",
    page: int = 1,
) -> list:
    """Hirist (tech and data roles) from its search API; see _imjobs_jobs."""
    return await _imjobs_jobs("hirist", query, location, limit, posted_within, page)


async def iimjobs_jobs(
    query: str,
    location: str = "",
    limit: int = 25,
    posted_within: int = 0,
    sort: str = "date",
    page: int = 1,
) -> list:
    """iimjobs (management and analytics roles) from its search API; see _imjobs_jobs."""
    return await _imjobs_jobs("iimjobs", query, location, limit, posted_within, page)


async def _imjobs_detail(name: str, url: str) -> dict | None:
    """One Hirist / iimjobs job from the API its job page loads (gladiator.<site>/job/detail?jobcode=<id>)."""
    site, api = _IMJOBS[name]
    job_id = _job_id(url) if re.match(rf"https?://(www\.)?{site}/j/", url) else ""
    if not job_id:
        return None
    r = (
        (await http(f"https://gladiator.{api}/job/detail?jobcode={job_id}", timeout=20))
        .json()
        .get("data")
    )
    if not isinstance(r, dict) or not r.get("title"):
        raise RuntimeError(
            f"{name} has no job {job_id} any more (it was taken down or the id is wrong); "
            "run jobs_search again for a current list."
        )
    facts = []
    if r.get("createdTime"):
        facts.append(f"posted: {_iso(r['createdTime'])}")
    if r.get("min") or r.get("max"):
        facts.append(f"experience: {r['min']}-{r['max']} yrs")
    if not r.get("hideSal") and r.get("maxSal"):
        facts.append(f"salary: {r['minSal']}-{r['maxSal']} LPA")
    if r.get("workFromHome"):
        facts.append("may work from home")
    return {
        "title": r["title"].strip(),
        "company": (r.get("companyData") or {}).get("companyName", ""),
        "location": r.get("createdByAlias")
        or "/".join(l.get("name", "") for l in r.get("locations") or []),
        "facts": facts,
        "skills": [
            t["name"]
            for t in r.get("tags") or []
            if isinstance(t, dict) and t.get("name")
        ],
        "desc": _text(r.get("introText")),
        "apply_url": _external(r.get("applyUrl"), site),
        "url": url,
    }


async def hirist_detail(url: str) -> dict | None:
    """One Hirist job in full; see _imjobs_detail."""
    return await _imjobs_detail("hirist", url)


async def iimjobs_detail(url: str) -> dict | None:
    """One iimjobs job in full; see _imjobs_detail."""
    return await _imjobs_detail("iimjobs", url)


# ---------------------------------------------------------------- Apna


def _apna_url(query: str, location: str, page: int) -> str:
    url = f"https://apna.co/jobs?search=true&text={quote(query)}"
    if location:
        url += f"&locations={quote(location)}"
    return url + (f"&page={page}" if page > 1 else "")


def _apna_cards(markup: str) -> list:
    """One entry per job card (data-testid="job-card"): its href, the h2 title and the card's visible lines."""
    cards = []
    for attrs, body in re.findall(
        r"<a\b([^>]*\bdata-testid=\"job-card\"[^>]*)>(.*?)</a>", markup, re.S
    ):
        href = (re.search(r'href="([^"]+)"', attrs) or [None, ""])[1]
        title = (re.search(r"<h2\b[^>]*>(.*?)</h2>", body, re.S) or [None, ""])[1]
        logo = re.search(r'<img\b[^>]*\balt="([^"]*)"', body)
        if href and title:
            cards.append(
                {
                    "url": "https://apna.co" + htmllib.unescape(href),
                    "title": _page_lines(title)[0] if title else "",
                    "logo": htmllib.unescape(logo.group(1)) if logo else "",
                    "lines": _page_lines(body),
                }
            )
    return cards


def parse_apna_card(card: dict) -> dict:
    """A card's lines read in order: title, company, location, salary, workplace ("Work from Office"/"Work from
    Home"), type ("Full Time"), experience ("Min. 2 years" / "Freshers only"). A card shows no posted age."""
    lines = card["lines"]
    body = lines[lines.index(card["title"]) + 1 :] if card["title"] in lines else lines
    company = body[0] if body else ""
    place, salary, jtype, exp = body[1] if len(body) > 1 else "", "", "", ""
    for ln in body[2:6]:
        if _SALARY_WORDS.search(ln):
            salary = ln
        elif _EXP_WORDS.search(ln) or ln.startswith("Min."):
            exp = ln
        elif re.search(r"\btime\b|internship", ln, re.I):
            jtype = ln
    remote = any(re.search(r"work from home|\bwfh\b|remote", ln, re.I) for ln in body)
    return {
        "title": card["title"],
        "company": card["logo"] or company,
        "location": place,
        "salary": salary,
        "jtype": jtype,
        "exp": exp,
        "remote": remote,
    }


async def apna_jobs(
    query: str,
    location: str = "",
    limit: int = 25,
    posted_within: int = 0,
    sort: str = "date",
    page: int = 1,
) -> list:
    """Apna.co search from the server-rendered list (plain HTML). Apna ignores its location parameter for a keyword
    search, so rows are filtered to the location here; cards carry no posted age (date is empty) and there is no
    sort option, so posted_within and sort are left to the caller."""
    import jobs

    markup = (
        await http(
            _apna_url(query, location, page),
            timeout=25,
            headers={"Referer": "https://apna.co/jobs"},
        )
    ).text
    wanted = set(re.findall(r"[a-z]+", location.lower()))
    out = []
    for card in _apna_cards(markup):
        r = parse_apna_card(card)
        if wanted and not wanted & set(re.findall(r"[a-z]+", r["location"].lower())):
            continue
        out.append(
            jobs._job(
                "apna",
                r["title"],
                r["company"],
                r["location"],
                card["url"],
                "",
                r["remote"],
                salary=""
                if r["salary"].lower().startswith("not disclosed")
                else r["salary"],
                exp=r["exp"],
                jtype=r["jtype"],
            )
        )
    return out[:limit]


def parse_apna_detail(lines: list, markup: str) -> dict:
    """An Apna job page's visible lines. Above "Share" the header is a fixed block: title, company, location, salary,
    workplace, type, experience. The description follows "Job Description"; apply_url is the employer's link that
    the page's "Apply on company website" button opens, found in the page's embedded data."""
    out: dict = {
        "title": "",
        "company": "",
        "location": "",
        "facts": [],
        "skills": [],
        "desc": "",
        "apply_url": "",
    }
    share = next(
        (
            i
            for i, ln in enumerate(lines)
            if ln == "Share"
            and lines[i - 9 : i - 1].count("Apply on company website") == 1
        ),
        None,
    )  # the job header's Share button (it follows an Apply button), not the nav bar's
    if share is None:
        return out
    # The header block: Apply on company website, title, company, location, salary, workplace, type, experience,
    # Apply on company website, Share.
    (
        out["title"],
        out["company"],
        out["location"],
        salary,
        workplace,
        jtype,
        exp,
    ) = lines[share - 8 : share - 1]
    if not salary.lower().startswith("not disclosed"):
        out["facts"].append(f"salary: {salary}")
    out["facts"] += [f"type: {jtype}", f"experience: {exp}"] + (
        [workplace] if workplace else []
    )
    if re.search(r"work from home|\bwfh\b|remote", workplace, re.I):
        out["remote"] = True
    if "Job Description" in lines:
        a = lines.index("Job Description") + 1
        b = next(
            (
                i
                for i in range(a, len(lines))
                if re.search(
                    # the page's own sections after the text: "Show more" ends the clipped description, then
                    # "Job role", "Work location", "Job requirements", "About company", "Job posted by"
                    r"^(show more|job role|work location|job requirements|about company|job posted by|"
                    r"other jobs|similar jobs|jobs from this company|recently posted jobs)",
                    lines[i],
                    re.I,
                )
            ),
            len(lines),
        )
        out["desc"] = "\n".join(lines[a:b]).strip().removesuffix("Show more").strip()
    link = re.search(r'\\"external_job_url\\":\\"(.*?)\\"', markup) or re.search(
        r'"external_job_url":"(.*?)"', markup
    )
    if link:
        out["apply_url"] = _external(
            link.group(1).replace("\\/", "/").replace("\\u0026", "&"), "apna.co"
        )
    return out


async def apna_detail(url: str) -> dict | None:
    """One Apna job from its server-rendered page: salary, type, experience, the description and the employer's
    apply link (Apna jobs are applied on the company's own site)."""
    if not re.match(r"https?://(www\.)?apna\.co/job/", url):
        return None
    markup = (
        await http(url, timeout=25, headers={"Referer": "https://apna.co/jobs"})
    ).text
    d = parse_apna_detail(_page_lines(markup), markup)
    if not d["title"]:
        raise RuntimeError(
            f"this Apna page has no job on it (taken down or not a job URL): {url}"
        )
    return {**d, "url": url}


SOURCES = {
    "foundit": foundit_jobs,
    "shine": shine_jobs,
    "hirist": hirist_jobs,
    "iimjobs": iimjobs_jobs,
    "apna": apna_jobs,
}
DETAIL = {
    "foundit.in": foundit_detail,
    "shine.com": shine_detail,
    "hirist.com": hirist_detail,
    "iimjobs.com": iimjobs_detail,
    "apna.co": apna_detail,
}
