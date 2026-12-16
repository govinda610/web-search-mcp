"""India's non-tech and specialist boards: translation jobs, tutoring and training categories, and the
AI-training category board of Himalayas.

- proz: ProZ.com's public translation job list (its own table rows; the budget is on the job page, which
  members see first). The list ignores a query string, so the rows are filtered here.
- urbanpro: UrbanPro's category pages (jobs.urbanpro.com): each subject's landing page carries a schema.org
  JobPosting for the tutor role and the indicative rate table for that city. These are landing pages with
  indicative earnings, not individual live postings: the work comes through student enquiries on a profile.
- himalayas_aitraining: the Himalayas AI-training category board, read as the site's own markdown table.
"""
import datetime
import json
import re

import fetch
from net import http

_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131 Safari/537.36"


def _words(text: str) -> set:
    return set(re.findall(r"[a-z0-9]+", (text or "").lower()))


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text or "")).strip()


async def proz_jobs(query: str, location: str = "", limit: int = 25) -> list:
    """Open translation and interpreting jobs on ProZ.com, newest first: title, language pair, field, deadline and
    whether it is members-first (the budget is only on the job page). ProZ ignores the query string, so the rows
    are filtered here; an empty query returns the newest rows."""
    import jobs
    page = await fetch.fetch("https://www.proz.com/translation-jobs", 30, interactive=False, deadline=80)
    html = page.body.decode("utf-8", "ignore")
    words = _words(query) - {"translation", "translator", "translators", "job", "jobs"}
    rows = []
    for m in re.finditer(r"<tr id=\"job_row_(\d+)\" class=\"job_row\">(.*?)</tr>", html, re.S):
        jid, block = m.group(1), m.group(2)
        link = re.search(r'href=/translation-jobs/(\d+)>\s*([^<]{3,160})<', block) or re.search(r"href=\"/translation-jobs/(\d+)\"[^>]*>\s*([^<]{3,160})<", block)
        if not link:
            continue
        title = _clean(link.group(2))
        pair = re.search(r"class=\"job_lp\">(.*?)</div>", block, re.S)
        lang = _clean(pair.group(1)) if pair else ""
        field = re.search(r'class=\"pd_top sm\">\s*([^<]{2,60})<', block)
        posted = re.search(r'title="([A-Z][a-z]{2} \d{1,2}, \d{4})[^"]*"', block)
        member = "member_only_message" in block
        text = f"{title} {lang} {field.group(1) if field else ''}"
        if words and not words & _words(text):
            continue
        when = posted.group(1) if posted else ""
        rows.append(jobs._job("proz", title, "ProZ client", lang, f"https://www.proz.com/translation-jobs/{jid}",
                              _iso(when), True, jtype="translation project (members first)" if member else "translation project",
                              exp=field.group(1).strip() if field else "", skills=[lang]))
    return rows[:limit]


def _iso(text: str) -> str:
    """'Dec 16, 2026' -> '2026-12-16'."""
    try:
        return datetime.datetime.strptime(text.strip(), "%b %d, %Y").strftime("%Y-%m-%d")
    except (ValueError, AttributeError):
        return ""


async def urbanpro_jobs(query: str, location: str = "", limit: int = 25) -> list:
    """UrbanPro's tutoring and training categories (jobs.urbanpro.com): for each subject whose name matches the
    query, the category's JobPosting (tutor partner, part-time, the monthly figure) and the indicative hourly rate
    table for that city. These are category pages with indicative earnings, not individual live postings."""
    import jobs
    city = _words(location)
    city_slug = next((c for c in ("bangalore", "mumbai", "delhi", "pune", "hyderabad", "chennai", "kolkata", "noida")
                       if c in city), "")
    index_url = f"https://jobs.urbanpro.com/india/{city_slug}/tutoring-jobs" if city_slug else \
        "https://jobs.urbanpro.com/india/online-teaching-jobs"
    index = await fetch.fetch(index_url, 30, interactive=False, deadline=80)
    html = index.body.decode("utf-8", "ignore")
    words = _words(query) - {"tutor", "tutors", "teacher", "teachers", "job", "jobs", "training", "trainer"}
    links = {}
    for m in re.finditer(r'href="(https://jobs\.urbanpro\.com/india/(?:[a-z0-9-]+/)?[a-z0-9-]+-jobs)"[^>]*>([^<]{3,60})<', html):
        links.setdefault(m.group(1), _clean(m.group(2)))
    chosen = [(url, name) for url, name in links.items() if words and words & _words(name)]
    if not chosen:
        chosen = list(links.items())[:2]
    rows = []
    for url, name in chosen[:3]:
        page = await fetch.fetch(url, 30, interactive=False, deadline=80)
        body = page.body.decode("utf-8", "ignore")
        posting = next((d for d in _ld(body) if d.get("@type") == "JobPosting"), {})
        pay = (posting.get("baseSalary") or {}).get("value", {})
        amount = pay.get("value") if isinstance(pay, dict) else ""
        unit = pay.get("unitText", "") if isinstance(pay, dict) else ""
        title = re.search(r"<title>(.*?)</title>", body, re.S)
        title = re.split(r"\s+[-|]\s+", _clean(title.group(1)))[0] if title else f"{name} tutor"
        earn = re.search(r"₹\s?([\d,]+)\s*to\s*₹?\s?([\d,]+)\s*per month", body)
        rates = re.findall(r"<td>([A-Za-z0-9()/ +.-]{3,40})</td>\s*<td>₹\s?([\d,]+)\s*-\s*₹?\s?([\d,]*)</td>", body)
        place = (posting.get("jobLocation") or {}).get("address", {}) if isinstance(posting.get("jobLocation"), dict) else {}
        rows.append(jobs._job("urbanpro", title,
                              "UrbanPro (student enquiries to your profile)",
                              place.get("addressLocality") or city_slug.title() or "India",
                              url, (posting.get("datePosted") or "")[:10], True,
                              salary=(f"₹{amount} {unit.lower()}" if amount else
                                      (f"₹{earn.group(1)}–₹{earn.group(2)} a month" if earn else "")),
                              jtype=posting.get("employmentType", "part-time"),
                              skills=[f"{r[0]}: ₹{r[1]}-{r[2]}" for r in rates[:3]]))
    return rows[:limit]


def _ld(html: str) -> list:
    out = []
    for block in re.findall(r"<script[^>]*ld\+json[^>]*>(.*?)</script>", html, re.S):
        try:
            data = json.loads(block)
        except ValueError:
            continue
        out += data if isinstance(data, list) else [data]
    return out


async def himalayas_aitraining_jobs(query: str, location: str = "", limit: int = 25) -> list:
    """The Himalayas AI-training board (its own category page, read as the site's markdown table): title, company,
    advertised salary, country, posted date."""
    import jobs
    body = (await http("https://himalayas.app/jobs/ai-training.md", timeout=30)).text
    rows = []
    for line in body.splitlines():
        m = re.match(r"\|\s*\[([^\]]+)\]\((https://himalayas\.app/[^)]+)\)\s*\|\s*\[([^\]]+)\]\([^)]*\)\s*\|([^|]*)\|([^|]*)\|([^|]*)\|", line)
        if not m:
            continue
        title, url, company, salary, where, posted = (x.strip() for x in m.groups())
        rows.append(jobs._job("himalayas_aitraining", title, company, where, url.replace(".md", ""), posted, True,
                              salary=salary, jtype="contract"))
    words = _words(query) - {"ai", "training", "job", "jobs"}
    if words:
        rows = [r for r in rows if words & _words(r["title"] + " " + r["company"])]
    return rows[:limit]


SOURCES = {"proz": proz_jobs, "urbanpro": urbanpro_jobs, "himalayas_aitraining": himalayas_aitraining_jobs}
