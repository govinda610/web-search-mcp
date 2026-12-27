"""Offline tests for jobs_stable.py, using made-up structured responses (made_up.py).
Run: PYTHONPATH=. .venv/bin/python -W ignore tests_data/jobs_stable_check.py
"""
import asyncio
import json

import jobs_stable as s
import made_up

FIX = {"linkedin": made_up.linkedin_search(), "linkedin_detail": made_up.linkedin_job(), "indeed": made_up.indeed_cards(), "naukri": made_up.naukri_results(),
       "glassdoor_props": made_up.glassdoor_props(), "levels": made_up.levels_props(), "ambition": made_up.ambitionbox_props(),
       "schema": {"@type": "JobPosting", "title": "Data Scientist", "hiringOrganization": {"@type": "Organization", "name": "Acme"},
                  "jobLocation": {"address": {"addressLocality": "Bengaluru", "addressRegion": "KA", "addressCountry": "IN"}},
                  "datePosted": "2026-12-14", "employmentType": "FULL_TIME", "description": "<p>Build models.</p><ul><li>Python</li></ul>",
                  "baseSalary": {"currency": "INR", "value": {"minValue": 100, "maxValue": 200, "unitText": "YEAR"}}}}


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
    assert rows[0]["title"] == "Data Scientist" and rows[0]["company"] == "Northwind Labs"
    assert rows[0]["url"] == "https://www.linkedin.com/jobs/view/4000/"
    assert rows[0]["date"] == "2026-12-14" and rows[0]["source"] == "linkedin_guest"
    assert s.parse_linkedin_guest("") == []
    d = s.parse_linkedin_guest_detail(FIX["linkedin_detail"], rows[0]["url"])
    assert d["title"] == "Data Scientist" and d["company"] == "Northwind Labs"
    assert d["location"] == "Bengaluru, Karnataka, India" and len(d["desc"]) > 1000
    assert "Employment type: Full-time" in d["facts"] and d["apply_url"] == ""


def test_indeed():
    rows = s.parse_indeed_json(FIX["indeed"])
    assert len(rows) == 2 and complete(rows)
    assert rows[0]["company"] == "Northwind Labs" and rows[0]["location"] == "Bengaluru, Karnataka"
    assert rows[0]["url"] == "https://in.indeed.com/viewjob?jk=0000000000000000"
    assert rows[0]["date"] == "Just posted" and "Python" in rows[0]["skills"]
    assert s.parse_indeed_json({}) == [] and s.parse_indeed_json(None) == []


def test_naukri():
    rows = s.parse_naukri_json(FIX["naukri"])
    assert len(rows) == 2 and complete(rows)
    assert rows[0]["company"] == "Northwind Labs" and rows[0]["exp"] == "8-13 Yrs"
    assert rows[0]["location"] == "Hybrid - Bengaluru" and rows[0]["date"] == "Just Now"
    assert rows[0]["url"].startswith("https://www.naukri.com/job-listings-")
    assert "Forecasting" in rows[0]["skills"] and s.parse_naukri_json({}) == []


def test_glassdoor():
    rows = s.parse_glassdoor_json(FIX["glassdoor_props"])
    assert len(rows) == 2 and complete(rows)
    assert rows[0]["title"] == "Data Scientist" and rows[0]["company"] == "Northwind Labs"
    assert rows[0]["location"] == "Bengaluru" and rows[0]["date"] == "Today"
    assert rows[0]["salary"] == "₹285,000–900,000/yr est." and rows[0]["rating"] == "3.7"
    assert "jl=900" in rows[0]["url"] and s.parse_glassdoor_json({}) == []
    streamed = '<script>self.__next_f.push(' + json.dumps([1, '6:' + json.dumps(["$", "$L52", None,
                  {"pageProps": FIX["glassdoor_props"]}])]) + ')</script>'
    assert s.parse_glassdoor_json(s._glassdoor_props(streamed))[0]["title"] == "Data Scientist"


def test_salaries():
    levels = s.parse_levelsfyi_salary(FIX["levels"])
    assert levels["company"] == "Northwind Labs" and levels["currency"] == "USD" and levels["count"] == 130
    assert levels["median"] == 210000 and levels["percentiles"]["tc"]["p50"] == 210000
    ambition = s.parse_ambitionbox_salary(FIX["ambition"])
    assert ambition["company"] == "Northwind Labs" and ambition["currency"] == "INR" and ambition["count"] == 542
    assert ambition["percentiles"]["p10"] == 600000.25 and ambition["median"] == 1_300_000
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
        assert (await s.levelsfyi_salary("Northwind Labs", "Software Engineer"))["median"] == 210000
        assert (await s.ambitionbox_salary("Northwind Labs", "Software Engineer"))["currency"] == "INR"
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
