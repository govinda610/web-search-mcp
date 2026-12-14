"""Offline tests for jobs_india3 (TimesJobs, Unstop, Internshala jobs and internships).

Every source is fed saved fixtures (captured from the live sites on 2026-12-14) instead of the
network: net.http and chrome.render are replaced by stubs that answer with the saved body.

    uv run test_stack.py jobs_sources_tests
"""
import asyncio
import gzip
import json
from pathlib import Path

import server  # noqa: F401 - the repo's own import order (server before the job modules)
import jobs
import jobs_india3

FIXTURES = Path(__file__).parent / "jobs_india3_fixtures.json.gz"


class _Response:
    """What net.http returns: a body with .text and .json()."""

    def __init__(self, text: str):
        self.text = text

    def json(self):
        return json.loads(self.text)


def _fixture(prefix: str) -> str:
    data = json.loads(gzip.decompress(FIXTURES.read_bytes()))
    for key, body in data.items():
        if key.startswith(prefix):
            return body
    raise AssertionError(f"no fixture for {prefix}")


def _stub(monkey_urls: dict):
    """A net.http that answers from the fixtures, by URL prefix."""
    async def fake_http(url: str, *args, **kwargs):
        for prefix, body in monkey_urls.items():
            if url.startswith(prefix):
                return _Response(body)
        raise AssertionError(f"unexpected request: {url}")
    return fake_http


async def _checks() -> None:
    """Every source returns rows with a title, a company and a link from the saved fixtures."""
    jobs_india3.http = _stub({
        "https://tjapi.timesjobs.com/search/api/v1/search/jobs/list": _fixture("https://tjapi.timesjobs.com"),
        "https://unstop.com/api/public/opportunity/search-result": _fixture("https://unstop.com/api/public/opportunity/search-result"),
        "https://unstop.com/api/v2/public/competition/": _fixture("https://unstop.com/api/v2/public/competition/"),
        "https://internshala.com/jobs/": _fixture("https://internshala.com/jobs/"),
        "https://internshala.com/internships/": _fixture("https://internshala.com/internships/"),
    })

    async def fake_render(url: str, **kwargs):
        return url, "", _fixture("chrome:" + url)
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
    tj = await jobs_india3.timesjobs_detail(
        "https://www.timesjobs.com/job-detail/principal-data-systems-software-engineer-oracle-bengaluru-6-10-years"
        "-jobid-A+9YUQmaXMBzpSvf+uAgZw==&source=srp")
    assert tj and tj["title"] and tj["company"] and tj["desc"], "the timesjobs detail reader came back empty"
    assert tj["desc"].startswith("Principal Data Systems"), "the timesjobs description is not the job's"

    un = await jobs_india3.unstop_detail("https://unstop.com/jobs/marketing-executive-yula-constructions-llp-1862562")
    assert un and un["title"] and un["company"] and un["desc"], "the unstop detail reader came back empty"

    isd = await jobs_india3.internshala_detail(
        "https://internshala.com/internship/detail/quality-analyst-internship-in-bangalore-at-sedna-horeca-"
        "private-limited1796895488")
    assert isd and isd["title"] and isd["company"] and isd["desc"], "the internshala detail reader came back empty"
    assert any("STIPEND" in f for f in isd["facts"]), "the internshala facts carry no stipend"

    # a URL of another site is not ours
    assert await jobs_india3.timesjobs_detail("https://example.com/job/1") is None
    assert await jobs_india3.unstop_detail("https://example.com/job/1") is None
    assert await jobs_india3.internshala_detail("https://example.com/job/1") is None

    # --- the module's own exports
    assert set(jobs_india3.SOURCES) == {"timesjobs", "unstop", "internshala", "internshala_internships"}
    assert set(jobs_india3.DETAIL) == {"timesjobs.com", "unstop.com", "internshala.com"}


async def jobs_india3_tests() -> None:
    """The checks patch jobs_india3.http and chrome.render; put both back afterwards."""
    saved = jobs_india3.http, jobs_india3.chrome.render
    try:
        await _checks()
    finally:
        jobs_india3.http, jobs_india3.chrome.render = saved


if __name__ == "__main__":
    asyncio.run(jobs_india3_tests())
    print("jobs_india3_tests: OK")
