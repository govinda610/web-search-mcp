"""Offline tests for jobs_india3 (TimesJobs, Unstop, Internshala jobs and internships).

Every source is fed made-up pages (made_up.py) instead of the network: net.http and chrome.render are
replaced by stubs.

    uv run test_stack.py jobs_sources_tests
"""
import asyncio
import json

import server  # noqa: F401 - the repo's own import order (server before the job modules)
import jobs
import jobs_india3
import jobs_stable
import made_up


class _Response:
    """What net.http returns: a body with .text and .json()."""

    def __init__(self, text: str):
        self.text = text

    def json(self):
        return json.loads(self.text)


def _stub(monkey_urls: dict):
    """A net.http that answers from the fixtures, by URL prefix."""
    async def fake_http(url: str, *args, **kwargs):
        for prefix, body in monkey_urls.items():
            if url.startswith(prefix):
                return _Response(body)
        raise AssertionError(f"unexpected request: {url}")
    return fake_http


async def _checks() -> None:
    """Every source returns rows with a title, a company and a link from the made-up pages."""
    jobs_india3.http = jobs_stable.http = _stub({  # json_or_chrome fetches through jobs_stable
        "https://tjapi.timesjobs.com/search/api/v1/search/jobs/list": made_up.timesjobs_list(),
        "https://unstop.com/api/public/opportunity/search-result": made_up.unstop_list(),
        "https://unstop.com/api/v2/public/competition/": made_up.unstop_job(),
        "https://internshala.com/jobs/": made_up.internshala_page("job"),
        "https://internshala.com/internships/": made_up.internshala_page("internship"),
    })

    rendered = {made_up.TIMESJOBS_URL: made_up.timesjobs_job(), made_up.INTERNSHIP_URL: made_up.internshala_job("internship"),
                made_up.EXPIRED_JOB_URL: made_up.INTERNSHALA_HOME,
                made_up.EXPIRED_JOB_URL.replace("/details/", "/detail/"): made_up.internshala_job("job")}

    async def fake_render(url: str, **kwargs):
        return url, "", rendered[url]
    jobs_india3.chrome.render = fake_render

    # --- TimesJobs
    rows = await jobs_india3.timesjobs_jobs("data scientist", "Bangalore", 5)
    assert rows, "timesjobs returned no rows"
    assert all(r["title"] and r["company"] and r["url"] for r in rows), "a timesjobs row misses title/company/url"
    assert all(r["source"] == "timesjobs" for r in rows)
    assert all(jobs.age_hours(r["date"]) is not None for r in rows), "a timesjobs row has no usable date"
    assert rows[0]["skills"], "timesjobs rows carry no skills"
    fresh = await jobs_india3.timesjobs_jobs("data scientist", "Bangalore", 5, posted_within=1)
    assert len(fresh) <= len(rows)

    # --- Unstop
    loose = await jobs_india3.unstop_jobs("data scientist", "Bangalore", 5)  # the site sends sales/CRM rows for this
    assert not any("executive" in r["title"].lower() for r in loose), "unstop rows that don't name the role were kept"
    rows = await jobs_india3.unstop_jobs("executive", "Bangalore", 5)
    assert rows, "unstop returned no rows"
    assert all(r["title"] and r["company"] and r["url"] for r in rows), "an unstop row misses title/company/url"
    assert all("bangalore" in r["location"].lower() for r in rows), "the unstop rows are not in the wanted place"
    assert all(r["salary"] for r in rows), "no unstop row carries a salary"

    # --- Internshala (jobs and internships)
    rows = await jobs_india3.internshala_jobs("data scientist", "Bangalore", 5)
    assert rows, "internshala returned no rows"
    assert all(r["title"] and r["company"] and r["url"] for r in rows), "an internshala row misses title/company/url"
    assert all(r["location"] for r in rows), "an internshala row misses its place"
    assert all(r["salary"] for r in rows), "an internshala row misses its salary"
    assert all(jobs.age_hours(r["date"]) is not None for r in rows), "an internshala row has no age"

    interns = await jobs_india3.internshala_internships("data scientist", "Bangalore", 5)
    assert interns, "internshala returned no internships"
    assert all(r["source"] == "internshala_internships" for r in interns)
    assert all("/internship/detail/" in r["url"] for r in interns), "an internship row has the wrong link"
    assert all(r["jtype"] for r in interns), "an internship row misses its duration"

    # --- detail readers
    tj = await jobs_india3.timesjobs_detail(made_up.TIMESJOBS_URL)
    assert tj and tj["title"] and tj["company"] and tj["desc"], "the timesjobs detail reader came back empty"
    assert tj["desc"].startswith("Principal Data Systems"), "the timesjobs description is not the job's"

    un = await jobs_india3.unstop_detail(made_up.UNSTOP_URL)
    assert un and un["title"] and un["company"] and un["desc"], "the unstop detail reader came back empty"

    isd = await jobs_india3.internshala_detail(made_up.INTERNSHIP_URL)
    assert isd and isd["title"] and isd["company"] and isd["desc"], "the internshala detail reader came back empty"
    assert any("STIPEND" in f for f in isd["facts"]), "the internshala facts carry no stipend"

    moved = await jobs_india3.internshala_detail(made_up.EXPIRED_JOB_URL)  # /details/ shows the home page, /detail/ the job
    assert moved and moved["title"] == "Data Associate" and "/job/detail/" in moved["url"], "the other spelling of the link was not tried"

    # a URL of another site is not ours
    assert await jobs_india3.timesjobs_detail("https://example.com/job/1") is None
    assert await jobs_india3.unstop_detail("https://example.com/job/1") is None
    assert await jobs_india3.internshala_detail("https://example.com/job/1") is None

    # --- the module's own exports
    assert set(jobs_india3.SOURCES) == {"timesjobs", "unstop", "internshala", "internshala_internships"}
    assert set(jobs_india3.DETAIL) == {"timesjobs.com", "unstop.com", "internshala.com"}


async def jobs_india3_tests() -> None:
    """The checks patch http (both modules) and chrome.render; put them back afterwards."""
    saved = jobs_india3.http, jobs_stable.http, jobs_india3.chrome.render
    try:
        await _checks()
    finally:
        jobs_india3.http, jobs_stable.http, jobs_india3.chrome.render = saved


if __name__ == "__main__":
    asyncio.run(jobs_india3_tests())
    print("jobs_india3_tests: OK")
