"""Offline test of jobs_country.py: saved pages from the probing runs are fed to the parsers through
monkeypatched net.http / fetch.fetch."""
import asyncio
import gzip
import json
from pathlib import Path


import jobs_country


class FakeResponse:
    def __init__(self, body):
        self.text = body
        self.status_code = 200

    def json(self):
        return json.loads(self.text)


class FakePage:
    def __init__(self, body):
        self.body = body.encode()
        self.text = body
        self.via = "fixture"


_PAGES = json.loads(gzip.decompress((Path(__file__).parent / "jobs_country_pages.json.gz").read_bytes()))


def saved(name):
    return _PAGES[name]


def patch_http_for(body_by_url_part):
    async def fake_http(url, **kw):
        for part, body in body_by_url_part.items():
            if part in url:
                return FakeResponse(body)
        raise RuntimeError(f"no fixture for {url}")
    return fake_http


async def main():
    # jobup: API fixture
    api = json.dumps({"documents": [{
        "job_id": "abc-123", "slug": "abc-123-data-scientist", "title": "Senior Data Scientist",
        "company_name": "ACME AG", "place": "Zurich", "age": 3,
        "publication_date": "2026-12-11T02:39:38+01:00",
        "_links": {"detail_en": {"href": "https://www.jobup.ch/en/jobs/detail/abc-123/"}}}]})
    jobs_country.http = patch_http_for({"jobup.ch": api})
    rows = await jobs_country.jobup_jobs("data scientist", "Zurich")
    assert len(rows) == 1
    j = rows[0]
    assert j["title"] == "Senior Data Scientist" and j["company"] == "ACME AG"
    assert j["url"] == "https://www.jobup.ch/en/jobs/detail/abc-123/" and j["date"].startswith("2026-12-11")
    print("jobup OK", j["title"], "|", j["company"], "|", j["location"], "|", j["date"])

    # reed: saved __NEXT_DATA__ page
    jobs_country.http = patch_http_for({"reed.co.uk": saved("reed.html")})
    orig_get = jobs_country._get
    async def fake_reed(url, site):
        await asyncio.sleep(0)
        return saved("reed.html")
    jobs_country._get = fake_reed
    rows = await jobs_country.reed_jobs("data scientist", "London")
    assert len(rows) == 25, len(rows)
    ok = sum(1 for r in rows if r["title"] and r["company"] and r["url"])
    assert ok >= 20, ok
    print(f"reed OK {len(rows)} rows, {ok} complete; first:", jobs_country_jobline(rows[0]))

    # seek + jobstreet: saved redux pages
    orig_fetch = jobs_country._page
    async def fake_seek_page(url, site):
        await asyncio.sleep(0)
        return saved("seek.html") if "seek.com.au" in url else saved("jobstreet.html")
    jobs_country._page = fake_seek_page
    rows = await jobs_country.seek_jobs("data scientist", "Sydney", limit=40)
    assert len(rows) == 32, len(rows)
    assert rows[0]["url"].startswith("https://www.seek.com.au/job/")
    print(f"seek OK {len(rows)} rows; first:", jobs_country_jobline(rows[0]))
    rows = await jobs_country.jobstreet_jobs("data scientist", "Singapore", limit=40)
    assert len(rows) == 30, len(rows)
    assert rows[0]["url"].startswith("https://sg.jobstreet.com/job/")
    print(f"jobstreet OK {len(rows)} rows; first:", jobs_country_jobline(rows[0]))

    # dice: saved RSC stream
    jobs_country._get = orig_get
    jobs_country._page = orig_fetch
    jobs_country.http = patch_http_for({"dice.com": saved("dice2.html")})
    rows = await jobs_country.dice_jobs("data scientist", "New York")
    assert len(rows) > 10, len(rows)
    ok = sum(1 for r in rows if r["title"] and r["company"] and r["url"])
    assert ok >= len(rows) * 0.8, ok
    print(f"dice OK {len(rows)} rows, {ok} complete; first:", jobs_country_jobline(rows[0]))

    # bayt: saved HTML
    async def fake_bayt(url, site):
        await asyncio.sleep(0)
        return saved("bayt.html")
    jobs_country._page = fake_bayt
    rows = await jobs_country.bayt_jobs("data scientist")
    assert len(rows) > 10, len(rows)
    ok = sum(1 for r in rows if r["title"] and r["company"] and r["url"])
    assert ok >= len(rows) * 0.8, ok
    print(f"bayt OK {len(rows)} rows, {ok} complete; first:", jobs_country_jobline(rows[0]))

    # hellowork: saved HTML
    async def fake_hw(url, site):
        await asyncio.sleep(0)
        return saved("lp_hellowork.html")
    jobs_country._page = fake_hw
    rows = await jobs_country.hellowork_jobs("data scientist", "Paris")
    assert len(rows) > 5, len(rows)
    ok = sum(1 for r in rows if r["title"] and r["company"] and r["url"])
    assert ok >= len(rows) * 0.8, ok
    print(f"hellowork OK {len(rows)} rows, {ok} complete; first:", jobs_country_jobline(rows[0]))


    # detail readers from saved job pages
    jobs_country._page = orig_fetch
    async def fake_get2(url, site):
        await asyncio.sleep(0)
        if "reed.co.uk" in url:
            return saved("reed_job.html")
        if "seek.com.au" in url:
            return saved("seek_job.html")
        return saved("hw_job.html")
    jobs_country._get = fake_get2
    jobs_country._page = fake_get2  # every detail reader reads the saved page, never the live site
    d = await jobs_country.reed_detail("https://www.reed.co.uk/jobs/data-scientist/57246865")
    assert d and d["title"] == "Data Scientist" and len(d["desc"]) > 300, d and d["title"]
    d = await jobs_country.seek_detail("https://www.seek.com.au/job/96469406")
    assert d and d["title"].startswith("A-Grade Electrician") and d["company"], d
    d = await jobs_country.hellowork_detail("https://www.hellowork.com/fr-fr/emplois/86392451.html")
    assert d and d["title"] and len(d["desc"]) > 300, d and d["title"]
    print("detail readers OK:", d["title"], "|", d["company"], "|", d["location"])

    print("ALL OFFLINE TESTS PASSED; COUNTRY =", jobs_country.COUNTRY)


async def _fake_page(body):
    return body


def jobs_country_jobline(j):
    import jobs
    return jobs._line(j)


async def jobs_country_tests():
    """main() patches the module's network helpers; put them back afterwards."""
    saved_attrs = {k: getattr(jobs_country, k) for k in ("http", "_page", "_get") if hasattr(jobs_country, k)}
    try:
        await main()
    finally:
        for k, v in saved_attrs.items():
            setattr(jobs_country, k, v)


if __name__ == "__main__":
    asyncio.run(jobs_country_tests())
