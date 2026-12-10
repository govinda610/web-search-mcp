"""Offline tests for web-search-mcp/jobs_india.py: fixture JSON/HTML is fed to the parsers with the network patched
out. Run from the repo: PYTHONPATH=. .venv/bin/python /tmp/ws-jobs/test_india.py"""
import asyncio
import json
import sys

import jobs_india as ji

CALLS: list = []


class Resp:
    def __init__(self, body):
        self.body = body

    @property
    def text(self):
        return self.body if isinstance(self.body, str) else json.dumps(self.body)

    def json(self):
        return self.body


def fake_http(body, status=200):
    """A stand-in for net.http that answers every request with `body` (or an error) and records the calls."""

    async def http(url, **kw):
        CALLS.append((url, kw))
        if isinstance(status, Exception):
            raise status
        if status >= 400:
            raise RuntimeError(f"HTTP {status}")
        return Resp(body)

    return http


FOUNDIT_ROW = {
    "title": "Data Scientist", "companyName": "Infosys", "locations": "Bengaluru", "jdUrl": "/job/data-scientist-infosys-bengaluru-70216022",
    "seoJdUrl": "/job/data-scientist-infosys-bengaluru-bangalore-india-70216022", "postedBy": "an hour ago", "exp": "8-14 Years",
    "employmentTypes": ["Full time"], "skills": "GenAI, LLM, Python", "salary": "1,50,000-4,50,000 INR",
    "minimumSalary": {"absoluteValue": 150000}, "maximumSalary": {"absoluteValue": 450000},
}
FOUNDIT_PAGE = {"jobSearchStatus": 200, "jobSearchResponse": {"data": [FOUNDIT_ROW, {"title": "", "jdUrl": None}, {
    "title": "Staff Data Scientist", "companyName": "Swiggy", "locations": "Bengaluru, India", "jdUrl": "/job/staff-data-scientist-swiggy-70205010",
    "postedBy": "20 hours ago", "salary": "0-0 INR", "workFromHome": 0}], "meta": {"paging": {"total": 3}}}}
FOUNDIT_DETAIL = {"jobDetailResponse": {
    "title": "Data Scientist", "company": {"name": "Infosys"}, "locations": [{"city": "Bengaluru / Bangalore"}, {"city": "Pune"}],
    "minimumExperience": {"years": 8}, "maximumExperience": {"years": 14}, "minimumSalary": {"absoluteValue": 0},
    "maximumSalary": {"absoluteValue": 0}, "postedAt": "an hour ago", "employmentTypes": ["Full time"], "functions": ["Data Science"],
    "skills": [{"text": "GenAI"}], "itSkills": [{"text": "Python"}], "description": "<p>Build <b>models</b>.<br/>Second line.</p>",
    "applyUrl": "https://www.linkedin.com/jobs/view/1/"}}
IMJOB = {"id": 1688160, "title": "Data Scientist - Recommendation Systems ", "jobDetailUrl": "https://www.hirist.com/j/data-scientist-recommendation-systems-1688160",
         "min": 6, "max": 10, "createdTime": 1796581800000, "workFromHome": 0, "hideSal": 0, "minSal": 10, "maxSal": 24,
         "createdByAlias": "Chennai/Hyderabad", "tags": [{"name": "Python"}, {"name": "Data Science"}, {"id": 9}],
         "companyData": {"companyName": "Hawk Sense"}, "introText": "<p>About the <b>role</b>:</p><p>Second.</p>",
         "locations": [{"name": "Chennai"}]}
SHINE_CARD = """<article class="result-card_card__p42UB" itemProp="itemListElement" itemtype="https://schema.org/ListItem">
<meta itemProp="url" content="https://www.shine.com/jobs/data-scientist/albireo-recruiters/20097516">
<span aria-hidden="true">AR</span><div><span class="result-card_company__V6mN_">Albireo Recruiters</span><span>·</span>
<span class="result-card_posted__i_x9C">3 weeks ago</span></div><div><span>Actively Hiring</span><span>Be An Early Applicant</span></div>
<h2 class="result-card_role__tUHBe" itemProp="name"><a href="/jobs/data-scientist/albireo-recruiters/20097516?jobtype=rs">Data Scientist</a></h2>
<div><span><svg></svg></span><span><span>6 to 9 Yrs</span></span><span></span><span><span>10 - 18 Lakh/Yr</span></span>
<span></span><span><span>Bangalore, Mumbai City</span></span></div>
<div><span>Required:</span><span><span>python</span><span><span>·</span>data science</span><span><span>·</span>machine learning</span></span></div>
<button aria-label="Save job"></button><button aria-label="Apply">Apply</button></article>"""
SHINE_LINES = ["Data Scientist Job in Albireo Recruiters at Bangalore - Shine.com", "Back", "Posted By", "Albireo Recruiters",
               "Actively Hiring", "Data Scientist", "3 weeks ago", "Albireo Recruiters", "Location", "Bangalore", ",", "Mumbai City",
               "Experience", "6 to 9 Yrs", "Salary", "Not Disclosed", "Type", "Full Time", "Apply Now", "0 similar jobs found",
               "Skills For This Role", "2", "skill", "s", "python", "sql", "Job Description", "ROLES", "Analyze data.",
               "Industry", "KPO / Analytics", "Read full description", "Similar Jobs", "Data Engineer"]
APNA_CARD = """<a target="_blank" data-testid="job-card" class="block rounded-xl" href="/job/bengaluru/data-scientist-1406480884">
<div><div><img alt="Hewlett Packard Enterprise" src="x.png"/></div><div><h2 class="text-xl">Data Scientist</h2>
<span class="text-xs truncate">Hewlett Packard Enterprise</span></div></div>
<div><div><span class="text-sm text-secondary-text flex-1 truncate">Bengaluru/Bangalore</span></div>
<div><span class="text-sm text-secondary-text flex-1 truncate">Not disclosed</span></div>
<div><span>Work from Office</span></div><div><span>Full Time</span></div><div><span>Freshers only</span></div></div></a>"""
APNA_LINES = ["Data Scientist in HPE  | apna.co", "Search jobs", "Data Scientist", "Hewlett Packard Enterprise", "Share",
              "Apply on company website", "Data Scientist", "Hewlett Packard Enterprise", "Bengaluru/Bangalore", "Not disclosed",
              "Work from Office", "Full Time", "Freshers only", "Apply on company website", "Share", "Job details", "About Company",
              "Job Description", "Data Scientist", "This role is onsite.", "Show more", "Job posted by", "Hewlett Packard Enterprise",
              "Links", "© 2026 Apna"]


async def jobs_india_tests():
    real = ji.http
    try:
        await foundit_tests()
        await shine_tests()
        await imjobs_tests()
        await apna_tests()
    finally:
        ji.http = real


async def foundit_tests():
    ji.http = fake_http(FOUNDIT_PAGE)
    rows = await ji.foundit_jobs("data scientist", "Bengaluru", 25, posted_within=3, sort="date", page=2)
    url, kw = CALLS[-1]
    assert url.startswith("https://www.foundit.in/middleware/jobsearch?sort=2&limit=25&start=25&query=data%20scientist&locations=Bengaluru"), url
    assert kw["headers"]["Referer"].startswith("https://www.foundit.in/"), "the middleware answers 400 without a Referer"
    assert len(rows) == 2, "the title-less filler row is dropped"
    r = rows[0]
    assert r["source"] == "foundit" and r["title"] == "Data Scientist" and r["company"] == "Infosys"
    assert r["url"] == "https://www.foundit.in/job/data-scientist-infosys-bengaluru-70216022"
    assert r["salary"] == "1.5-4.5 Lakh/Yr" and r["exp"] == "8-14 Years" and r["jtype"] == "Full time"
    assert r["date"] == "an hour ago" and r["skills"] == ["GenAI", "LLM", "Python"] and not r["remote"]
    assert rows[1]["salary"] == "", "0-0 INR means not disclosed"
    assert (await ji.foundit_jobs("data scientist", sort="relevance", limit=5))[0]["title"] == "Data Scientist"
    assert "sort=1&limit=5&start=0&query=data%20scientist" in CALLS[-1][0] and "locations" not in CALLS[-1][0]
    ji.http = fake_http({"jobSearchResponse": {"data": []}})
    assert await ji.foundit_jobs("x") == [], "an empty result page gives no rows"
    ji.http = fake_http({})
    assert await ji.foundit_jobs("x") == [], "an unexpected envelope gives no rows"

    assert ji._foundit_detail_url("https://www.foundit.in/job/x-70216022") == "70216022"
    assert await ji.foundit_detail("https://www.naukri.com/job-listings-x") is None
    assert await ji.foundit_detail("https://www.foundit.in/srp/results?query=x") is None, "not a job page"
    ji.http = fake_http(FOUNDIT_DETAIL)
    d = await ji.foundit_detail("https://www.foundit.in/job/data-scientist-infosys-bengaluru-70216022?ref=1")
    assert CALLS[-1][0].endswith("/middleware/jobdetail/70216022")
    assert d["title"] == "Data Scientist" and d["company"] == "Infosys" and d["location"] == "Bengaluru / Bangalore, Pune"
    assert d["facts"] == ["8-14 Years", "Full time", "Data Science", "Posted an hour ago"], d["facts"]
    assert d["skills"] == ["GenAI", "Python"] and d["desc"] == "Build models.\nSecond line."
    assert d["apply_url"] == "https://www.linkedin.com/jobs/view/1/" and d["url"].endswith("?ref=1")
    FOUNDIT_DETAIL["jobDetailResponse"]["applyUrl"] = "https://www.foundit.in/apply/1"
    assert (await ji.foundit_detail("https://www.foundit.in/job/a-1"))["apply_url"] == "", "a foundit apply link is not external"
    ji.http = fake_http({"jobDetailStatus": 404})
    await raises(RuntimeError, ji.foundit_detail, "https://www.foundit.in/job/gone-1")


async def shine_tests():
    assert ji._shine_url("Data Scientist", "Bangalore", 2, "date") == \
        "https://www.shine.com/job-search/data-scientist-jobs-in-bangalore-2?sort=2"
    assert ji._shine_url("data scientist", "", 1, "relevance") == "https://www.shine.com/job-search/data-scientist-jobs?sort=1"
    cards = ji._shine_cards("<html>" + SHINE_CARD.replace("result-card_posted__i_x9C", "result-card_posted__Zz9") +
                            '<article><span>not a result card</span></article></html>')
    assert len(cards) == 1, "only list-item articles are result cards; hashed class names are not relied on"
    card = cards[0]
    assert card["url"] == "https://www.shine.com/jobs/data-scientist/albireo-recruiters/20097516"
    assert ji._shine_row(card) == ("Data Scientist", "Albireo Recruiters", "3 weeks ago", "6 to 9 Yrs", "10 - 18 Lakh/Yr",
                                   "Bangalore, Mumbai City", ["python", "data science", "machine learning"])
    ji.http = fake_http("<html>" + SHINE_CARD + "</html>")
    rows = await ji.shine_jobs("data scientist", "Bangalore", 25, sort="date")
    assert CALLS[-1][0] == "https://www.shine.com/job-search/data-scientist-jobs-in-bangalore?sort=2"
    assert len(rows) == 1 and rows[0]["salary"] == "10 - 18 Lakh/Yr" and rows[0]["date"] == "3 weeks ago"
    assert rows[0]["skills"] == ["python", "data science", "machine learning"] and rows[0]["remote"] is False
    ji.http = fake_http("<html><body>No results found</body></html>")
    assert await ji.shine_jobs("zzz") == [], "an empty result page gives no rows"

    d = ji.parse_shine_detail(SHINE_LINES)
    assert d["title"] == "Data Scientist" and d["company"] == "Albireo Recruiters" and d["location"] == "Bangalore, Mumbai City"
    assert d["facts"] == ["experience: 6 to 9 Yrs", "type: Full Time", "posted: 3 weeks ago"], d["facts"]
    assert d["salary"] == "", "Not Disclosed is not a salary"
    assert d["skills"] == ["python", "sql"], "the '2 skills' counter split into lines is not a skill"
    assert d["desc"] == "ROLES\nAnalyze data."
    assert ji.parse_shine_detail(["Something else"])["title"] == "", "a page without the Location block is not a job page"
    assert await ji.shine_detail("https://www.shine.com/job-search/data-scientist-jobs-in-bangalore") is None
    assert await ji.shine_detail("https://www.example.com/jobs/data-scientist/x/1") is None
    ji.http = fake_http("<html>" + "".join(f"<p>{ln}</p>" for ln in SHINE_LINES) + "</html>")
    d = await ji.shine_detail("https://www.shine.com/jobs/data-scientist/albireo-recruiters/20097516")
    assert d["url"].endswith("/20097516") and d["apply_url"] == "" and "date" not in d
    ji.http = fake_http("<html><body>Job not found</body></html>")
    await raises(RuntimeError, ji.shine_detail, "https://www.shine.com/jobs/gone/x/1")


async def imjobs_tests():
    ji.http = fake_http({"data": [IMJOB], "totalJobs": 1})
    rows = await ji.hirist_jobs("data scientist", "Bangalore", 10, posted_within=3, page=2)
    assert CALLS[-1][0] == ("https://gladiator.hirist.com/job/search?query=data%20scientist&page=1&posting=3"
                            "&industry=&size=10&locations=Bangalore"), CALLS[-1][0]
    r = rows[0]
    assert r["source"] == "hirist" and r["title"].strip() == "Data Scientist - Recommendation Systems"
    assert r["company"] == "Hawk Sense" and r["location"] == "Chennai/Hyderabad" and r["salary"] == "10-24 LPA"
    assert r["date"] == "2026-12-06" and r["exp"] == "6-10 yrs" and r["skills"] == ["Python", "Data Science"]
    assert r["remote"] is False and r["url"] == IMJOB["jobDetailUrl"]
    assert (await ji.iimjobs_jobs("data scientist", limit=5))[0]["source"] == "iimjobs"
    assert CALLS[-1][0].startswith("https://gladiator.iimjobs.com/job/search?query=data%20scientist&page=0&posting=0&industry=&size=5")
    IMJOB.update(hideSal=1, workFromHome=1, min=0, max=0, createdByAlias="", minSal=0, maxSal=0)
    r = (await ji.hirist_jobs("data scientist"))[0]
    assert r["salary"] == "" and r["exp"] == "" and r["remote"] is True and r["location"] == "Chennai"
    IMJOB.update(hideSal=0, workFromHome=0, min=6, max=10, createdByAlias="Chennai/Hyderabad", minSal=10, maxSal=24)
    ji.http = fake_http({"data": None, "totalJobs": 0})
    assert await ji.hirist_jobs("zzz") == [], "an empty result gives no rows"
    assert await ji.iimjobs_jobs("zzz") == []

    assert await ji.hirist_detail("https://www.iimjobs.com/j/data-scientist-1") is None, "each reader knows only its own site"
    assert await ji.iimjobs_detail("https://www.hirist.com/j/data-scientist-1") is None
    assert await ji.hirist_detail("https://www.hirist.com/search/data-scientist-jobs") is None
    ji.http = fake_http({"data": {**IMJOB, "applyUrl": "https://www.hirist.com/apply"}})
    d = await ji.hirist_detail("https://www.hirist.com/j/data-scientist-recommendation-systems-1688160")
    assert CALLS[-1][0] == "https://gladiator.hirist.com/job/detail?jobcode=1688160"
    assert d["title"] == "Data Scientist - Recommendation Systems" and d["company"] == "Hawk Sense"
    assert d["facts"] == ["posted: 2026-12-06", "experience: 6-10 yrs", "salary: 10-24 LPA"], d["facts"]
    assert d["skills"] == ["Python", "Data Science"] and d["desc"] == "About the role:\nSecond." and d["apply_url"] == ""
    ji.http = fake_http({"data": {**IMJOB, "applyUrl": "https://jobs.lever.co/hawk/1"}})
    assert (await ji.iimjobs_detail("https://www.iimjobs.com/j/data-scientist-1688160"))["apply_url"] == "https://jobs.lever.co/hawk/1"
    ji.http = fake_http({"data": None})
    await raises(RuntimeError, ji.iimjobs_detail, "https://www.iimjobs.com/j/gone-1688160")


async def apna_tests():
    assert ji._apna_url("data scientist", "Bengaluru", 1) == "https://apna.co/jobs?search=true&text=data%20scientist&locations=Bengaluru"
    assert ji._apna_url("data scientist", "", 3) == "https://apna.co/jobs?search=true&text=data%20scientist&page=3"
    remote_card = APNA_CARD.replace("Bengaluru/Bangalore", "Mumbai").replace("Work from Office", "Work From Home").replace(
        "Freshers only", "Min. 2 years").replace("Full Time", "Internship")
    ji.http = fake_http("<html>" + APNA_CARD + remote_card + '<a href="/job/other" data-testid="job-card"><div>no title</div></a>' + "</html>")
    rows = await ji.apna_jobs("data scientist", "Bangalore", 25)
    assert CALLS[-1][0] == ji._apna_url("data scientist", "Bangalore", 1) and CALLS[-1][1]["headers"]["Referer"] == "https://apna.co/jobs"
    assert len(rows) == 1, "Apna ignores the location itself, so rows are filtered to it here"
    r = rows[0]
    assert r["source"] == "apna" and r["title"] == "Data Scientist" and r["company"] == "Hewlett Packard Enterprise"
    assert r["location"] == "Bengaluru/Bangalore" and r["url"] == "https://apna.co/job/bengaluru/data-scientist-1406480884"
    assert r["date"] == "" and r["salary"] == "" and r["jtype"] == "Full Time" and r["exp"] == "Freshers only"
    assert r["remote"] is False, "Work from Office is not remote"
    assert len(await ji.apna_jobs("data scientist", "", limit=1)) == 1, "limit is honoured"
    both = await ji.apna_jobs("data scientist", "")
    assert len(both) == 2, both
    far = next(x for x in both if "mumbai" in x["location"].lower() or x["remote"])
    assert far["remote"] is True and far["jtype"] == "Internship" and far["exp"] == "Min. 2 years"
    ji.http = fake_http("<html><body>No jobs found</body></html>")
    assert await ji.apna_jobs("zzz") == [], "an empty result page gives no rows"

    markup = '<script>self.__next_f.push([1,"{\\"external_job_url\\":\\"https://hpe.wd5.myworkdayjobs.com/x?src=1\\u0026y=2\\"}"])</script>'
    d = ji.parse_apna_detail(APNA_LINES, markup)
    assert d["title"] == "Data Scientist" and d["company"] == "Hewlett Packard Enterprise" and d["location"] == "Bengaluru/Bangalore"
    assert d["facts"] == ["type: Full Time", "experience: Freshers only", "Work from Office"], d["facts"]
    assert d["desc"] == "Data Scientist\nThis role is onsite." and "Show more" not in d["desc"]
    assert d["apply_url"] == "https://hpe.wd5.myworkdayjobs.com/x?src=1&y=2", d["apply_url"]
    assert ji.parse_apna_detail(["No job here"], "")["title"] == ""
    assert await ji.apna_detail("https://www.naukri.com/job-listings-x") is None
    assert await ji.apna_detail("https://apna.co/jobs?search=true") is None
    ji.http = fake_http("<html>" + markup + "".join(f"<p>{ln}</p>" for ln in APNA_LINES) + "</html>")
    d = await ji.apna_detail("https://apna.co/job/bengaluru/data-scientist-1406480884")
    assert d["url"] == "https://apna.co/job/bengaluru/data-scientist-1406480884" and "remote" not in d
    ji.http = fake_http("<html><body>This job is closed</body></html>")
    await raises(RuntimeError, ji.apna_detail, "https://apna.co/job/bengaluru/closed-1")


async def raises(exc, fn, *args):
    try:
        await fn(*args)
    except exc:
        return
    raise AssertionError(f"{getattr(fn, '__name__', fn)}({args[0]!r}) should have raised {exc.__name__}")


async def _main():
    await jobs_india_tests()
    print("jobs_india tests passed")


if __name__ == "__main__":
    asyncio.run(_main())
