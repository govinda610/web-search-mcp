"""Big employers' own careers sites, read from the public JSON or HTML their own pages load: Google, Microsoft, Amazon,
Apple, Atlassian, Uber and Swiggy. Each reader takes (query, location, limit) like a job board and returns jobs._job
rows. jobs_company.board_jobs() sends `ws jobs ROLE --company NAME` here.

Not readable from plain HTTP: Meta (its list comes from a GraphQL call that needs a page token), Flipkart (a SuccessFactors
iframe), PhonePe and Eternal (Zomato) (no list in the page), Zepto (AWS WAF challenge), Ola Krutrim (no careers page found).
"""
import asyncio
import html as htmllib
import json
import re
from datetime import UTC, datetime
from urllib.parse import urlencode

import net
from net import http

# Words for India or its cities: an employer's own location filter gets India (Apple: india-INDC, Amazon: country IND).
INDIA_PLACES = re.compile(r"india|bengal|bangal|hyderabad|pune|chennai|madras|delhi|gurgaon|gurugram|noida|mumbai|kolkata", re.IGNORECASE)


def _day(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, UTC).date().isoformat()


def _iso_date(text: str) -> str:
    """"December 16, 2026" as 2026-12-16; "" when it isn't that form."""
    try:
        return datetime.strptime(text, "%B %d, %Y").date().isoformat()
    except ValueError:
        return ""


async def google_jobs(query: str, location: str = "", limit: int = 25) -> list:
    """Google's careers results page is server-rendered: each card holds the title, the place and the posting's link."""
    import jobs
    rows = []
    for page in (1, 2, 3):
        params = urlencode({"q": query, "location": location, "page": page})
        page_html = (await http(f"https://www.google.com/about/careers/applications/jobs/results/?{params}", timeout=25)).text
        cards = page_html.split('<li class="lLd3Je"')[1:]
        if not cards:
            break
        for card in cards:
            title, link = re.search(r'<h3 class="QJPWVe">(.*?)</h3>', card), re.search(r"jobs/results/(\d+-[\w-]+)", card)
            place = re.search(r'<span class="r0wTof ">(.*?)</span>', card)
            if title and link:
                rows.append(jobs._job("google", htmllib.unescape(title[1]), "Google", htmllib.unescape(place[1]) if place else "",
                                      f"https://www.google.com/about/careers/applications/jobs/results/{link[1]}"))
    return rows[:limit]


async def google_detail(url: str) -> dict | None:
    """One Google posting, whole, from the data its page carries. A posting that was taken down has none, and says so."""
    if not re.search(r"/careers/applications/jobs/results/\d+", url or ""):
        return None
    page = (await http(url, timeout=25)).text
    found = re.search(r"AF_initDataCallback\(\{key: 'ds:0'.*?data:(.*?), sideChannel", page, re.DOTALL)
    data = json.loads(found[1]) if found else None
    if not data:
        if "Job not found" in page:
            raise LookupError("this posting is no longer on the company's board (closed or filled)")
        return None
    job = data[0]
    parts = [("About the job", job[10]), ("", job[4]), ("Responsibilities", job[3])]
    text = "\n\n".join(f"{head}\n{_plain(part[1])}".strip() for head, part in parts if part and part[1])
    return {"title": job[1], "company": job[7] or "Google", "location": "; ".join(place[0] for place in job[9] or []),
            "facts": [f"posted {_day(job[12][0])}"] if job[12] else [], "skills": [], "desc": text, "apply_url": url}


def _plain(markup: str) -> str:
    text = re.sub(r"<li>", "- ", re.sub(r"</(?:p|li|h\d|ul|div)>|<br ?/?>", "\n", markup))
    return re.sub(r"\n\s*\n+", "\n", htmllib.unescape(re.sub(r"<[^>]+>", "", text))).strip()


async def microsoft_jobs(query: str, location: str = "", limit: int = 25) -> list:
    """Microsoft's careers search: the JSON its results list calls, newest first, ten a page."""
    import jobs
    rows = []
    for start in range(0, limit, 10):
        params = urlencode({"domain": "microsoft.com", "query": query, "location": location, "start": start, "sort_by": "timestamp"})
        for wait in (3, 10, 30, 0):  # it answers "try again later" now and then
            answer = await net.plain(f"https://apply.careers.microsoft.com/api/pcsx/search?{params}", timeout=25)
            if answer.status_code != 429 or not wait:
                break
            await asyncio.sleep(wait)
        if answer.status_code != 200:
            if rows:
                break
            raise RuntimeError(f"Microsoft answered HTTP {answer.status_code}")
        positions = answer.json()["data"]["positions"]
        if not positions:
            break
        rows += [jobs._job("microsoft", p.get("name"), "Microsoft", "; ".join(p.get("locations") or []),
                           f"https://apply.careers.microsoft.com{p.get('positionUrl', '')}",
                           _day(p["postedTs"]) if p.get("postedTs") else "", p.get("workLocationOption") == "remote")
                 for p in positions]
    return rows[:limit]


async def amazon_jobs(query: str, location: str = "", limit: int = 25) -> list:
    """amazon.jobs: the JSON its search page calls. An India place sets country IND; the rest is matched on the place."""
    import jobs
    params = {"base_query": query, "result_limit": min(limit, 100)}
    if INDIA_PLACES.search(location):
        params["country"] = "IND"
    data = (await http(f"https://www.amazon.jobs/en/search.json?{urlencode(params)}", timeout=25)).json()
    return [jobs._job("amazon", j.get("title"), "Amazon", (j.get("normalized_location") or j.get("location") or "").replace(", IND", ", India"),
                      f"https://www.amazon.jobs{j.get('job_path', '')}", _iso_date(j.get("posted_date", "")))
            for j in data.get("jobs") or []]


async def apple_jobs(query: str, location: str = "", limit: int = 25) -> list:
    """jobs.apple.com: its search page embeds the results as JSON, twenty a page. An India place uses Apple's code india-INDC."""
    import jobs
    rows = []
    for page in (1, 2):
        params = {"search": query, "page": page}
        if INDIA_PLACES.search(location):
            params["location"] = "india-INDC"
        page_html = (await http(f"https://jobs.apple.com/en-in/search?{urlencode(params)}", timeout=25)).text
        at = page_html.find('JSON.parse("')
        end = page_html.find('");</script>', at)
        if at < 0 or end < 0:
            raise ValueError("Apple's search page has no embedded results any more")
        literal = page_html[at + len("JSON.parse("):end + 1]  # a JS string holding the JSON text
        results = json.loads(json.loads(literal))["loaderData"]["search"]["searchResults"]
        if not results:
            break
        rows += [jobs._job("apple", p.get("postingTitle"), "Apple",
                           "; ".join(dict.fromkeys(loc.get("name") or "" for loc in p.get("locations") or [])),
                           f"https://jobs.apple.com/en-in/details/{p.get('positionId')}", (p.get("postDateInGMT") or "")[:10])
                 for p in results]
    return rows[:limit]


async def atlassian_jobs(query: str, location: str = "", limit: int = 25) -> list:
    """Atlassian's careers page lists every open job in one HTML table (title, place, link); matched here."""
    import jobs
    page_html = (await http("https://www.atlassian.com/company/careers/all-jobs", timeout=25)).text
    rows = [jobs._job("atlassian", htmllib.unescape(title), "Atlassian", htmllib.unescape(place),
                      f"https://www.atlassian.com/company/careers/details/{job_id}")
            for job_id, title, place in re.findall(r'<a href="/company/careers/details/(\d+)"[^>]*>([^<]+)</a></td><td[^>]*>([^<]*)</td>', page_html)]
    return rows[:limit]


async def atlassian_detail(url: str) -> dict | None:
    """One Atlassian posting: its page carries no structured data, so the text between its two "Apply for this job" links.
    An id that isn't in the list of open jobs is closed."""
    import jobs_company
    number = re.search(r"/careers/details/(\d+)", url)
    if not number:
        return None
    job = next((row for row in await atlassian_jobs("", limit=5000) if row["url"].endswith(f"/{number[1]}")), None)
    if not job:
        raise LookupError("this posting is no longer on the company's board (closed or filled)")
    text = jobs_company.html_text((await http(url, timeout=25)).text)
    parts = text.split("Apply for this job")
    if len(parts) < 3:
        return None
    return {"title": job["title"], "company": "Atlassian", "location": job["location"], "facts": [], "skills": [],
            "desc": parts[1].strip(), "apply_url": url}


def _uber_place(locations: str) -> str:
    """Uber sends its locations as the text of a Python list of dicts: pull each City and Country out of it."""
    cities, countries = re.findall(r"'City': '([^']*)'", locations), re.findall(r"'Country': '([^']*)'", locations)
    return "; ".join(f"{city}, {country}" for city, country in zip(cities, countries))


async def uber_jobs(query: str, location: str = "", limit: int = 25) -> list:
    """jobs.uber.com: the JSON its search page calls (keyword search, ten a page, three pages read)."""
    import jobs
    rows = []
    for page in (1, 2, 3):
        data = (await http(f"https://jobs.uber.com/api/jobs/search/?{urlencode({'keyword': query, 'page': page})}", timeout=25)).json()
        rows += [jobs._job("uber", j.get("Title"), "Uber", _uber_place(str(j.get("Locations") or "")), f"https://jobs.uber.com/en/jobs/{j.get('Id')}/",
                           (j.get("DisplayDate") or "")[:10], j.get("Remote") == "True")
                 for j in data.get("jobs") or []]
        if page >= data.get("totalPages", 0):
            break
    return rows[:limit]


async def swiggy_jobs(query: str, location: str = "", limit: int = 25) -> list:
    """careers.swiggy.in: the jobs feed its careers page loads (every open job, linked to its SmartRecruiters posting)."""
    import jobs
    data = (await http("https://careers.swiggy.in/api/jobs.json", timeout=25)).json()
    rows = [jobs._job("swiggy", j.get("t"), "Swiggy", j.get("l") or j.get("c", ""), (j.get("u") or "").split("?")[0],
                      _day(j["d"] / 1000) if j.get("d") else "", bool(j.get("r")))
            for j in data.get("jobs") or []]
    return rows[:limit]


READERS = {"Google": google_jobs, "Microsoft": microsoft_jobs, "Amazon": amazon_jobs, "Apple": apple_jobs,
           "Atlassian": atlassian_jobs, "Uber": uber_jobs, "Swiggy": swiggy_jobs}
ALIASES = {"DeepMind": "Google", "Google DeepMind": "Google"}  # DeepMind's roles are listed on Google's careers site
