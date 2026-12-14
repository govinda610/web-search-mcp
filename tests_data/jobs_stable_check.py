"""Offline tests for jobs_stable.py, using real structured responses saved in fixtures_stable.json.
Run: PYTHONPATH=. .venv/bin/python -W ignore /tmp/ws-jobs/test_stable.py
"""
import asyncio
import json
from pathlib import Path

import jobs_stable as s

FIX = json.loads((Path(__file__).parent / "jobs_stable_fixtures.json").read_text())


def run(coro):
    """Run async checks in a fresh thread so this also works inside an existing event loop."""
    import threading
    out = []
    thread = threading.Thread(target=lambda: out.append(asyncio.run(coro)))
    thread.start()
    thread.join()
    return out.pop()


class FakeResponse:
    def __init__(self, text):
        self.text = text


def complete(rows):
    return rows and all(j["title"] and j["company"] and j["url"] for j in rows)


def test_linkedin():
    rows = s.parse_linkedin_guest(FIX["linkedin"])
    assert len(rows) == 10 and complete(rows)
    assert rows[0]["title"] == "Staff Machine Learning Engineer" and rows[0]["company"] == "PayPal"
    assert rows[0]["url"] == "https://www.linkedin.com/jobs/view/4501955159/"
    assert rows[0]["date"] == "2026-12-14" and rows[0]["source"] == "linkedin_guest"
    assert s.parse_linkedin_guest("") == []
    d = s.parse_linkedin_guest_detail(FIX["linkedin_detail"], rows[0]["url"])
    assert d["title"] == "Staff Machine Learning Engineer" and d["company"] == "PayPal"
    assert d["location"] == "Bengaluru, Karnataka, India" and len(d["desc"]) > 1000
    assert "Employment type: Full-time" in d["facts"] and d["apply_url"] == ""


def test_indeed():
    rows = s.parse_indeed_json(FIX["indeed"])
    assert len(rows) == 2 and complete(rows)
    assert rows[0]["company"] == "Magna International" and rows[0]["location"] == "Bengaluru, Karnataka"
    assert rows[0]["url"] == "https://in.indeed.com/viewjob?jk=8391aab4116953bb"
    assert rows[0]["date"] == "Just posted" and "Python" in rows[0]["skills"]
    assert s.parse_indeed_json({}) == [] and s.parse_indeed_json(None) == []


def test_naukri():
    rows = s.parse_naukri_json(FIX["naukri"])
    assert len(rows) == 2 and complete(rows)
    assert rows[0]["company"] == "Optum" and rows[0]["exp"] == "8-13 Yrs"
    assert rows[0]["location"] == "Hybrid - Bengaluru" and rows[0]["date"] == "Just Now"
    assert rows[0]["url"].startswith("https://www.naukri.com/job-listings-")
    assert "Data Engineering" in rows[0]["skills"] and s.parse_naukri_json({}) == []


def test_glassdoor():
    rows = s.parse_glassdoor_json(FIX["glassdoor_props"])
    assert len(rows) == 2 and complete(rows)
    assert rows[0]["title"] == "Data Scientist" and rows[0]["company"] == "Takeda Pharmaceuticals"
    assert rows[0]["location"] == "Bengaluru" and rows[0]["date"] == "Today"
    assert rows[0]["salary"] == "₹285,000–900,000/yr est." and rows[0]["rating"] == "3.7"
    assert "jl=1010353916106" in rows[0]["url"] and s.parse_glassdoor_json({}) == []
    streamed = '<script>self.__next_f.push(' + json.dumps([1, '6:' + json.dumps(["$", "$L52", None,
                  {"pageProps": FIX["glassdoor_props"]}])]) + ')</script>'
    assert s.parse_glassdoor_json(s._glassdoor_props(streamed))[0]["title"] == "Data Scientist"


def test_salaries():
    levels = s.parse_levelsfyi_salary(FIX["levels"])
    assert levels["company"] == "Google" and levels["currency"] == "USD" and levels["count"] == 130
    assert levels["median"] == 342520 and levels["percentiles"]["tc"]["p50"] == 342520
    ambition = s.parse_ambitionbox_salary(FIX["ambition"])
    assert ambition["company"] == "Google" and ambition["currency"] == "INR" and ambition["count"] == 5426
    assert ambition["percentiles"]["p10"] == 1206657.83399806 and ambition["median"] > 3_000_000
    assert s.parse_levelsfyi_salary({}) == {} and s.parse_ambitionbox_salary({}) == {}


def test_schema_detail():
    d = s.parse_schema_detail(FIX["schema"], "https://example.test/job")
    assert d["title"] == "Data Scientist" and d["company"] == "Acme"
    assert d["location"] == "Bengaluru, KA, IN" and d["desc"] == "Build models.\n• Python"
    assert d["facts"] == ["posted 2026-12-14", "FULL_TIME", "salary INR 100–200 YEAR"]


async def test_source_functions():
    calls = []

    async def fake_http(url, **_):
        calls.append(url)
        if "linkedin" in url:
            return FakeResponse(FIX["linkedin"])
        if "glassdoor" in url:
            return FakeResponse("<html></html>")
        if "levels.fyi" in url:
            return FakeResponse('<script id="__NEXT_DATA__" type="application/json">' +
                                json.dumps({"props": {"pageProps": FIX["levels"]}}) + "</script>")
        if "ambitionbox" in url:
            return FakeResponse('<script id="__NEXT_DATA__" type="application/json">' +
                                json.dumps({"props": {"pageProps": FIX["ambition"]}}) + "</script>")
        raise AssertionError(url)

    async def fake_render(url, **kwargs):
        calls.append(url)
        assert "mosaic-provider-jobcards" in kwargs["js"]
        return url, "", json.dumps(FIX["indeed"])

    async def fake_naukri(url):
        calls.append(url)
        return FIX["naukri"]

    real_http, real_render, real_naukri = s.http, s.chrome.render, s._naukri_response
    s.http, s.chrome.render, s._naukri_response = fake_http, fake_render, fake_naukri
    try:
        rows = await s.linkedin_guest_jobs("data scientist", "Bangalore", 5, posted_within=1, page=2)
        assert len(rows) == 5 and "f_TPR=r86400" in calls[-1] and "start=25" in calls[-1] and "sortBy=DD" in calls[-1]
        rows = await s.indeed_json_jobs("data scientist", "Bangalore", 1, posted_within=1)
        assert len(rows) == 1 and "fromage=1" in calls[-1] and "sort=date" in calls[-1]
        rows = await s.naukri_json_jobs("data scientist", "Bangalore", 1, posted_within=1)
        assert len(rows) == 1 and calls[-1].endswith("data-scientist-jobs-in-bangalore?jobAge=1&sort=f")
        assert await s.glassdoor_json_jobs("data scientist", "Bangalore") == []  # no embedded props
        assert (await s.levelsfyi_salary("Google", "Software Engineer"))["median"] == 342520
        assert (await s.ambitionbox_salary("Google", "Software Engineer"))["currency"] == "INR"
    finally:
        s.http, s.chrome.render, s._naukri_response = real_http, real_render, real_naukri


async def test_detail_dispatch():
    assert await s.linkedin_guest_detail("https://example.com/jobs/view/1") is None
    assert await s.indeed_json_detail("https://example.com/viewjob?jk=1") is None
    assert await s.naukri_json_detail("https://example.com/job-listings-x") is None
    assert await s.glassdoor_json_detail("https://example.com/job-listing/x") is None


async def jobs_stable_tests():
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            result = fn()
            if asyncio.iscoroutine(result):
                await result
            print("ok", name)


if __name__ == "__main__":
    asyncio.run(jobs_stable_tests())
