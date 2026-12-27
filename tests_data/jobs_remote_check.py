"""Offline tests for jobs_remote.py: the parsers on made-up pages, URL building and the location rule,
with net.http replaced by a fake. Run: PYTHONPATH=. .venv/bin/python tests_data/jobs_remote_check.py"""
import asyncio
import json

import jobs
import jobs_remote as jr
import made_up

FIX = {"wwr_search": made_up.wwr_search(), "wwr_job": made_up.wwr_job(), "wn": made_up.working_nomads(), "ji": made_up.jobicy()}


def run(coro):
    """asyncio.run in a worker thread, so the async tests can run inside the runner's own loop."""
    import threading
    out = []
    thread = threading.Thread(target=lambda: out.append(asyncio.run(coro)))
    thread.start()
    thread.join()
    return out.pop()


class Fake:
    """Stands in for net.http: records the URL, answers with a fixture."""

    def __init__(self, body, status=200):
        self.body, self.status, text = body, status, body if isinstance(body, str) else json.dumps(body)
        self.text, self.headers = text, {"content-type": "text/html" if isinstance(body, str) else "application/json"}

    def json(self):
        return self.body


def test_search_parsers():
    rows = jr.parse_weworkremotely_search(FIX["wwr_search"])
    first = rows[0][0]
    assert len(rows) == len(made_up.WWR_CARDS), len(rows)  # the menu link and the advert are not jobs
    assert first["title"] == "Senior Data Scientist (R100)" and first["company"] == "Northwind Labs"
    assert first["url"] == "https://weworkremotely.com/remote-jobs/northwind-labs-senior-data-scientist-r100"
    assert first["location"] == "Asia Only" and first["jtype"] == "Full-Time" and first["remote"]
    assert jobs.age_hours(first["date"]) == 20 * 24  # the card says "20d"
    assert jr.parse_weworkremotely_search("<html><body>nothing</body></html>") == []  # empty page
    assert jr._wwr_date("3h") == "3 hours ago" and jr._wwr_date("1w") == "1 week ago" and jr._wwr_date("2 days ago") == "2 days ago"

    rows = jr.parse_jobicy(FIX["ji"])
    assert len(rows) == 3
    j = rows[0][0]
    assert j["company"] == "Northwind Labs" and j["location"] == "USA" and j["date"] == "2026-12-10"
    assert j["salary"] == "$123k-188k/yr" and j["jtype"] == "Full-Time" and j["url"].startswith("https://jobicy.com/jobs/100")
    assert jr.parse_jobicy({}) == [] and jr.parse_jobicy({"jobs": [None, 5]}) == []
    assert jr._jobicy_salary({"salaryMin": 20, "salaryMax": 30, "salaryCurrency": "EUR", "salaryPeriod": "hourly"}) == "€20-30/hr"
    assert jr._jobicy_salary({"salaryMin": None}) == ""


def test_location_rule():
    assert jr._open_to("Anywhere in the World", {"india"})
    assert jr._open_to("Asia Only", {"india"}) and jr._open_to("EMEA Only", {"germany"})
    assert jr._open_to("Europe, LATAM, APAC, the U.S., Canada", {"india"})
    assert jr._open_to("Spain", {"spain"}) and jr._open_to("Spain, Poland", {"europe"})
    assert jr._open_to("Time zone: CET (+/- 3 hours)", {"germany"})  # a CET job is open to Europe
    assert jr._open_to("", {"india"}) and jr._open_to("USA Only", set())  # no location asked, or none shown
    assert not jr._open_to("USA Only", {"india"}) and not jr._open_to("Europe Only", {"india"})
    assert not jr._open_to("Latin America Only", {"germany"})  # "Latin America" is not "North America"
    assert not jr._open_to("USA Only", {"berlin"})  # an unknown place: no literal match, not open
    assert jr._open_to("Remote", {"berlin"})  # a job with no region info is treated as open


async def test_search_functions():
    calls = []

    async def fake_http(url, **_):
        calls.append(url)
        if "weworkremotely" in url:
            return Fake(FIX["wwr_search"])
        if "workingnomads" in url:
            return Fake(FIX["wn"])
        return Fake(FIX["ji"])

    jr.http = fake_http
    rows = run(jr.weworkremotely_jobs("data scientist", "", 5))
    assert calls[-1] == "https://weworkremotely.com/remote-jobs/search?term=data%20scientist"
    ages = [jobs.age_hours(r["date"]) for r in rows]  # newest first: the cards say 2d, 4d, 4d, 5d, 5d
    assert ages == sorted(ages) and ages[0] == 48, ages
    eu = run(jr.weworkremotely_jobs("data scientist", "Europe", 25))  # Europe, Worldwide and geography-free cards
    assert eu and all("Anywhere" in r["location"] or jr._open_to(r["location"], {"europe"}) for r in eu)
    rows = run(jr.workingnomads_jobs("machine learning", "", 10))
    assert calls[-1] == "https://www.workingnomads.com/api/exposed_jobs/" and rows, "ml must match an ML job"
    assert all(rows[0][k] for k in ("title", "company", "url")) and rows[0]["date"][:4] == "2026"
    assert run(jr.workingnomads_jobs("zzzNoSuchWord", "", 10)) == []  # strict: this board does not search
    assert len(run(jr.workingnomads_jobs("", "", 99))) == len(FIX["wn"])
    assert run(jr.workingnomads_jobs("", "", 3)) == run(jr.workingnomads_jobs("", "", 3))[:3]
    calls.clear()
    rows = run(jr.jobicy_jobs("engineer", "", 10))
    assert calls == ["https://jobicy.com/api/v2/remote-jobs?count=50&tag=engineer"]
    assert [r["title"] for r in rows] == ["IT Systems Engineer II"]  # only title match in this fixture
    assert run(jr.jobicy_jobs("", "", 50)) and calls[-1].endswith("count=50")  # no tag without a query


async def test_detail():
    d = jr.parse_weworkremotely_job("https://weworkremotely.com/remote-jobs/x", FIX["wwr_job"])
    assert d["title"].startswith("Backend Engineer (Python)") and d["company"] == "Kestrel Works"
    assert "Job type: Full-Time" in d["facts"] and "Canada" in d["location"] and "Kestrel Works is the" in d["desc"]
    assert d["apply_url"] == "" and len(d["desc"]) > 1000
    assert jr.parse_weworkremotely_job("https://weworkremotely.com/remote-jobs/x", "<html></html>") is None

    async def fake_http(url, **_):
        calls.append(url)
        return Fake(FIX["wwr_job"])

    calls = []
    jr.http = fake_http
    assert run(jr.weworkremotely_detail("https://jobicy.com/jobs/1-x")) is None  # another site
    assert run(jr.weworkremotely_detail("https://weworkremotely.com/remote-jobs/x?utm_source=rss"))["company"] == "Kestrel Works"
    assert calls == ["https://weworkremotely.com/remote-jobs/x?utm_source=rss"]


async def jobs_remote_tests():
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            out = fn()
            if out is not None:  # the async tests
                await out
            print("ok", name)
    assert set(jr.SOURCES) == {"weworkremotely", "workingnomads", "jobicy"} and set(jr.DETAIL) == {"weworkremotely"}


if __name__ == "__main__":
    asyncio.run(jobs_remote_tests())
