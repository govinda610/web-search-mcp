"""Job data that doesn't depend on any site's page layout.

* jobposting(html): the schema.org JobPosting a job page embeds (JSON-LD). Google Jobs only lists pages that carry it, so
  nearly every career site and board has one: title, company, place, remote, salary, posted, valid until, type and the
  full description, whatever the page looks like.
* discover(query, location): companies' own boards found by a web search for postings on applicant systems (Workday,
  Greenhouse, Lever, Ashby, SmartRecruiters, Workable, Recruitee, Oracle, Personio, BambooHR, Breezy...), saved to the
  registry, then read through those systems' APIs (jobs_company). Any company, in any country, with no list to maintain.
"""
import html as htmllib
import json
import re

_LD = re.compile(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', re.DOTALL | re.IGNORECASE)


def _walk(data):
    if isinstance(data, dict):
        yield data
        for v in data.values():
            yield from _walk(v)
    elif isinstance(data, list):
        for v in data:
            yield from _walk(v)


def _name(v) -> str:
    if isinstance(v, list):
        v = v[0] if v else ""
    return str(v.get("name", "")) if isinstance(v, dict) else str(v or "")


def _open_to(req) -> str:
    """Every place a remote job can be done from: "Canada, India, United States"."""
    places = [_place(one) or _name(one) for one in (req if isinstance(req, list) else [req]) if one]
    return ", ".join(dict.fromkeys(place for place in places if place))


def _place(loc) -> str:
    """A JobPosting's jobLocation (one or several Places) as 'City, Region, Country'."""
    out = []
    for p in loc if isinstance(loc, list) else [loc]:
        addr = p.get("address", p) if isinstance(p, dict) else {}
        if isinstance(addr, str):
            out.append(addr)
            continue
        parts = [addr.get(k) for k in ("addressLocality", "addressRegion")] + [_name(addr.get("addressCountry"))]
        text = ", ".join(dict.fromkeys(str(x) for x in parts if x))
        if text:
            out.append(text)
    return " / ".join(dict.fromkeys(out))


def _salary(s) -> str:
    """baseSalary / estimatedSalary as '₹ 20,00,000-35,00,000 a year' style text."""
    if isinstance(s, list):
        s = s[0] if s else {}
    if not isinstance(s, dict):
        return str(s or "")
    cur, v = s.get("currency", ""), s.get("value", s)
    if not isinstance(v, dict):
        return f"{cur} {v}".strip()
    lo, hi = v.get("minValue") or v.get("value"), v.get("maxValue")
    fmt = (lambda x: f"{float(x):,.0f}" if str(x).replace(".", "", 1).isdigit() else str(x))
    amount = f"{fmt(lo)}-{fmt(hi)}" if lo and hi and lo != hi else fmt(lo or hi or "")
    unit = str(v.get("unitText") or "").lower()
    return f"{cur} {amount}".strip() + (f" a {unit}" if unit else "") if amount else ""


def _text(html: str) -> str:
    html = re.sub(r"(?i)<li[^>]*>", "\n- ", html or "")
    html = re.sub(r"(?i)</(p|div|h\d|ul|ol)>|<br\s*/?>", "\n", html)
    text = htmllib.unescape(re.sub(r"<[^>]+>", "", htmllib.unescape(html)))
    return re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t]+", " ", text)).strip()


def jobposting(html: str) -> dict | None:
    """The first JobPosting in the page's JSON-LD as a job_detail dict (title, company, location, facts, skills, desc,
    apply_url), or None when the page carries none."""
    for block in _LD.findall(html or ""):
        try:
            data = json.loads(block.strip().rstrip(";"))
        except ValueError:
            try:  # some sites put raw newlines inside strings
                data = json.loads(re.sub(r"[\r\n\t]+", " ", block.strip()))
            except ValueError:
                continue
        for node in _walk(data):
            kind = node.get("@type")
            kinds = kind if isinstance(kind, list) else [kind]
            if "JobPosting" not in kinds or not node.get("title"):
                continue
            remote = str(node.get("jobLocationType", "")).upper() == "TELECOMMUTE"
            place = _place(node.get("jobLocation")) or ("Remote" if remote else "")
            req = node.get("applicantLocationRequirements")
            emp = node.get("employmentType")
            facts = [_salary(node.get("baseSalary") or node.get("estimatedSalary")),
                     ", ".join(emp) if isinstance(emp, list) else str(emp or ""),
                     "remote" if remote else "",
                     f"open to: {_open_to(req)}" if _open_to(req) else "",
                     f"posted {str(node.get('datePosted', ''))[:10]}" if node.get("datePosted") else "",
                     f"apply by {str(node.get('validThrough', ''))[:10]}" if node.get("validThrough") else "",
                     _experience(node.get("experienceRequirements"))]
            skills = node.get("skills") or []
            skills = [s.strip() for s in (skills.split(",") if isinstance(skills, str) else skills) if str(s).strip()]
            return {"title": _text(str(node["title"])), "company": _name(node.get("hiringOrganization")),
                    "location": place, "facts": [f for f in facts if f], "skills": [str(s) for s in skills][:25],
                    "desc": _text(str(node.get("description", ""))), "apply_url": str(node.get("url") or ""),
                    "date": str(node.get("datePosted", ""))[:10]}
    return None


def _experience(e) -> str:
    if isinstance(e, dict):
        months = e.get("monthsOfExperience")
        return f"{round(float(months) / 12, 1):g}+ years" if months else _name(e) or str(e.get("description") or "")
    return str(e or "")[:60]


ATS_SITES = ("myworkdayjobs.com", "job-boards.greenhouse.io", "jobs.lever.co", "jobs.ashbyhq.com", "jobs.smartrecruiters.com",
             "apply.workable.com", "oraclecloud.com/hcmUI", "recruitee.com")


async def discover(query: str, location: str = "", limit: int = 25) -> list:
    """Jobs on companies' own applicant systems for this role and place, found by a web search of those systems' sites,
    then read through their APIs. New boards are added to the registry so the next search knows them."""
    import asyncio

    import jobs
    import jobs_company
    import websearch

    found: dict[tuple, str] = {}
    sites = " OR ".join(f"site:{s.split('/')[0]}" for s in ATS_SITES)
    for q in (f'"{query}" {location} ({sites})', f"{query} {location} jobs careers ({sites})"):
        try:
            items, _ = await websearch._search(q, 20, "merge", None, None, "month", {})
        except Exception:  # noqa: BLE001, S112 - the second phrasing may still work
            continue
        for it in items:
            board = jobs._parse_board(it.get("url", ""))
            if board:
                found.setdefault(board, it.get("url", ""))
        if len(found) >= 8:
            break
    boards = list(found)[:10]
    if not boards:
        return []
    jobs.remember_boards(boards)
    runs = await asyncio.gather(*(jobs_company.board_jobs(f"https://{_board_url(b)}", query, location, 10) for b in boards),
                                return_exceptions=True)
    rows = [r for run in runs if isinstance(run, list) for r in run]
    return jobs._filter(rows, query, location)[:limit]


def _board_url(board: tuple) -> str:
    """A (ats, slug) pair back as a board URL (without https://) that jobs._parse_board reads."""
    ats, slug = board
    if ats == "workday":
        tenant, wd, site = slug.split("/")
        return f"{tenant}.{wd}.myworkdayjobs.com/{site}"
    if ats == "oracle":
        host, site = slug.split("|")
        return f"{host.removeprefix('https://')}/hcmUI/CandidateExperience/en/sites/{site}"
    return {"greenhouse": f"job-boards.greenhouse.io/{slug}", "lever": f"jobs.lever.co/{slug}",
            "ashby": f"jobs.ashbyhq.com/{slug}", "smartrecruiters": f"jobs.smartrecruiters.com/{slug}",
            "workable": f"apply.workable.com/{slug}", "recruitee": f"{slug}.recruitee.com"}[ats]
