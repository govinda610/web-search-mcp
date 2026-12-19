"""Offline tests for W9: a bot check is reported as blocked, never as an empty result. The pages below are synthetic
(written here), and every network call is replaced, so this runs without the internet.
Run: PYTHONPATH=. uv run python tests_data/jobs_walls_check.py
"""
import asyncio

import fetch
import jobs
import jobs_country
import jobs_global
import jobs_stable

# A Cloudflare interstitial as served with HTTP 200: the page a datacenter address gets instead of the results.
BOT_CHECK_BODY = """<!DOCTYPE html><html lang="en-AU"><head><meta charset="utf-8"><title>Just a moment...</title>
</head><body><div id="cf-wrapper"><p>Checking your browser before accessing seek.com.au.</p></div>
<script>window._cf_chl_opt = {cvId: '3'};</script></body></html>"""

# Two result cards as Seek renders them now (the list is HTML, with data-automation fields).
SEEK_CARDS_HTML = """<div><h3><a href="https://au.seek.com/job/123?type=standard" id="job-title-123"
data-automation="jobTitle">ML Engineer</a></h3><span><a href="https://au.seek.com/acme-jobs" data-type="company"
data-automation="jobCompany">Acme Pty Ltd</a></span><span data-automation="jobCardLocation"><a
data-automation="jobLocation" href="https://au.seek.com/x">Sydney NSW</a></span><span
data-automation="jobListingDate">4h ago</span><span data-automation="jobSalary">$150,000 - $160,000</span></div>
<div><h3><a href="https://au.seek.com/job/456" id="job-title-456" data-automation="jobTitle">Data Analyst</a></h3>
<span><a data-automation="jobCompany" href="#">Beta Ltd</a></span><span data-automation="jobListingDate">2d ago</span></div>"""


class Page:
    def __init__(self, body: str):
        self.body = body.encode()


def expect_blocked(coro, label: str) -> None:
    try:
        asyncio.run(coro)
    except RuntimeError as e:
        assert "bot check" in str(e), f"{label}: {e}"
        return
    raise AssertionError(f"{label}: a bot check was read as a result")


def test_check_wall_flags_the_bot_check_and_passes_results() -> None:
    try:
        jobs_stable.check_wall(BOT_CHECK_BODY)
    except RuntimeError as e:
        assert "bot check" in str(e)
    else:
        raise AssertionError("bot check page not flagged")
    jobs_stable.check_wall(SEEK_CARDS_HTML * 40)  # a results page is long and has no wall markers


def test_seek_reports_bot_check_instead_of_zero_jobs() -> None:
    real_fetch = fetch.fetch

    async def walled(url, *args, **kwargs):
        return Page(BOT_CHECK_BODY)

    fetch.fetch = walled
    try:
        expect_blocked(jobs_country._seek_jobs("seek", "machine learning engineer", "", 5, 0, "date", 1), "seek")
    finally:
        fetch.fetch = real_fetch


def test_seek_empty_results_page_is_a_real_zero() -> None:
    real_fetch = fetch.fetch

    async def empty_results(url, *args, **kwargs):
        return Page("<html><body><h2>No matching search results</h2><p>We couldn't find anything that matched</p></body></html>")

    fetch.fetch = empty_results
    try:
        assert asyncio.run(jobs_country._seek_jobs("seek", "machine learning engineer", "Bangalore", 5, 0, "date", 1)) == []
    finally:
        fetch.fetch = real_fetch


def test_seek_cards_are_parsed() -> None:
    rows = jobs_country._seek_cards(SEEK_CARDS_HTML, "seek")
    assert [(r["title"], r["company"], r["location"], r["date"], r["salary"]) for r in rows] == [
        ("ML Engineer", "Acme Pty Ltd", "Sydney NSW", "4h ago", "$150,000 - $160,000"),
        ("Data Analyst", "Beta Ltd", "", "2d ago", "")], rows
    assert rows[0]["url"] == "https://www.seek.com.au/job/123"


def test_remote_rocketship_reports_bot_check_instead_of_zero_jobs() -> None:
    class Response:
        text = BOT_CHECK_BODY

    async def walled(url, **kwargs):
        return Response()

    real_http = jobs_global.http
    jobs_global.http = walled
    try:
        expect_blocked(jobs_global.remoterocketship_jobs("machine learning engineer", "", 5), "remoterocketship")
    finally:
        jobs_global.http = real_http


def test_search_line_says_blocked() -> None:
    async def walled(query, location="", limit=25):
        raise RuntimeError("HTTP 403")

    jobs.SOURCES["walled_test"] = walled
    try:
        line = asyncio.run(jobs.search("machine learning engineer", sources=["walled_test"]))
    finally:
        del jobs.SOURCES["walled_test"]
    assert line.startswith("sources: walled_test: failed (blocked: HTTP 403)"), line


def test_indeed_salary_and_country() -> None:
    assert jobs_stable._indeed_salary({"baseSalary": {"unitOfWork": "YEAR", "range": {"min": 800000, "max": 1600000}},
                                       "currencyCode": "INR"}) == "INR 800,000-1,600,000/yr"
    assert jobs_stable._indeed_salary({"estimated": {"currencyCode": "INR", "baseSalary": {
        "unitOfWork": "MONTH", "range": {"value": 35000}}}}) == "INR 35,000/mo"
    assert jobs_stable._indeed_salary({}) == ""
    assert jobs_stable._indeed_country("in.indeed.com") == "IN"
    assert jobs_stable._indeed_country("uk.indeed.com") == "GB"


def main() -> None:
    for name, test in list(globals().items()):
        if name.startswith("test_"):
            test()
            print("ok", name)


if __name__ == "__main__":
    main()
