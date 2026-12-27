"""Offline tests for jobs_global.py: the parsers on fixture pages saved from the live sites, URL building, the
query/location rule and empty pages, with net.http replaced by a fake. Run:
PYTHONPATH=. .venv/bin/python /tmp/ws-jobs/test_global.py"""
import asyncio
import json

import jobs
import jobs_global as g
import made_up

FIX = {"was_search": made_up.was_search(), "was_job": made_up.was_job(), "yc_science": made_up.yc_science(), "yc_landing": made_up.yc_landing(),
       "yc_job": made_up.yc_job(), "rrs": made_up.rrs_search(), "rrs_job": made_up.rrs_job(), "fdw": made_up.fdw_page(),
       "fdw_remote": made_up.fdw_remote_page(), "builtin": made_up.builtin_page(), "builtin_fresh": made_up.builtin_fresh_page(),
       "wellfound": made_up.wellfound_page(made_up.WELLFOUND_ROLE), "wellfound_all": made_up.wellfound_page(made_up.WELLFOUND_ALL)}
EMPTY = "<html><body><h1>No jobs found</h1></body></html>"


def run(coro):
    """asyncio.run in a worker thread, so the async tests can run inside the runner's own loop."""
    import threading
    out = []
    thread = threading.Thread(target=lambda: out.append(asyncio.run(coro)))
    thread.start()
    thread.join()
    return out.pop()


class Fake:
    """Stands in for net.http's response: records nothing, answers with a fixture body."""

    def __init__(self, body):
        self.body = body
        self.text = body if isinstance(body, str) else json.dumps(body)

    def json(self):
        return self.body


def fake_http(responses: dict):
    """A net.http stand-in that maps a url substring to a fixture and records every call in `calls`."""
    calls = []

    async def http(url, **_):
        calls.append(url)
        for key, body in responses.items():
            if key in url:
                return Fake(body)
        return Fake(EMPTY)
    return http, calls


def complete(rows: list) -> bool:
    """Whether every row has a title, a company and a url."""
    return all(j["title"] and j["company"] and j["url"] for j in rows)


def test_parsers():
    rows = g.parse_workatastartup_search(FIX["was_search"])
    first = rows[0][0]
    assert len(rows) == 6 and complete(j for j, _ in rows)
    assert first["title"] == "Principal Backend Engineer, Python" and first["company"] == "Northwind Labs"
    assert first["url"] == "https://www.workatastartup.com/jobs/101" and first["salary"] == "$170K - $230K"
    assert first["remote"] and first["jtype"] == "Full-time" and first["date"] == "" and jobs.age_hours("") is None
    assert g.parse_workatastartup_search({}) == [] and g.parse_workatastartup_search({"jobs": [None, 5, {}]}) == []
    onsite = next(j for j, _ in rows if j["title"].startswith("Senior Backend"))
    assert not onsite["remote"]  # "San Francisco, CA, US" alone is a job on site

    rows = g.parse_ycombinator_jobs(FIX["yc_science"])
    first = rows[0][0]
    assert len(rows) == 6 and complete(j for j, _ in rows)
    assert first["title"] == "Research Engineer, Grippers" and first["company"] == "Tidewater Robotics"
    assert first["url"] == "https://www.ycombinator.com" + made_up.YC_JOB_PATH
    assert first["salary"] == "$125K - $175K" and first["exp"] == "3+ years" and "Will sponsor" in first["jtype"]
    assert jobs.age_hours(first["date"]) == 4 * 720  # the page says "4 months"
    assert len(g.parse_ycombinator_jobs(FIX["yc_landing"])) == 12 and g.parse_ycombinator_jobs(EMPTY) == []

    rows = g.parse_remoterocketship(g._next_data(FIX["rrs"]))
    first = rows[0][0]
    assert len(rows) == 5 and complete(j for j, _ in rows)
    assert first["title"] == "Software Engineer – Python/Typescript" and first["company"] == "Northwind Labs"
    assert first["url"] == "https://www.remoterocketship.com/company/northwind-labs/jobs/software-engineer-python-typescript-remote/"
    assert first["exp"] == "mid level" and first["jtype"] == "contract" and first["date"] == "2026-12-10" and first["remote"]
    assert "Python" in first["skills"]
    estimates = [j["salary"] for j, _ in rows if j["salary"]]
    assert "~$176k - $194k est." in estimates and "$115,000 - $165,000 per year" in estimates  # estimate and stated
    assert g._next_data(EMPTY) == {} and g.parse_remoterocketship({}) == [] and g._employees("5001,10000") == "5,001-10,000 employees"
    assert g._employees(None) == "company size unknown"


def test_html_parsers():
    rows = g.parse_fourdayweek(FIX["fdw"])
    first = rows[0][0]
    assert len(rows) == 4 and complete(j for j, _ in rows)
    assert first["url"] == "https://4dayweek.io/job/senior-field-officer-at-larkspur-health"
    assert first["company"] == "Larkspur Health" and first["jtype"] == "4 Day Work Week" and first["remote"]
    hybrid = next(j for j, _ in g.parse_fourdayweek(FIX["fdw"]) if "Torino" in j["location"])
    assert hybrid["location"].startswith("Torino") and not hybrid["remote"]  # "Hybrid · Torino or Milano" is not remote
    fresh = g.parse_fourdayweek(FIX["fdw_remote"])[0][0]
    assert fresh["company"] == "Saffron Freight" and fresh["location"] == "USA" and fresh["date"] == "3 days ago"
    assert jobs.age_hours(fresh["date"]) == 72 and g.parse_fourdayweek(EMPTY) == []
    assert g._fdw_age("7mo") == "7 months ago" and g._fdw_age("1h") == "1 hour ago" and g._fdw_age("") == ""

    rows = g.parse_builtin(FIX["builtin"])
    first = rows[0][0]
    assert len(rows) == 3 and complete(j for j, _ in rows)
    assert first["title"] == "Data Scientist" and first["company"] == "Ærø & Søn Foods"
    assert first["url"] == "https://builtin.com/job/data-scientist/301" and first["location"] == "India"
    assert first["date"] == "3 Days Ago" and first["remote"] and first["exp"] == "Mid level" and jobs.age_hours(first["date"]) == 72
    fresh = [j for j, _ in g.parse_builtin(FIX["builtin_fresh"])]
    assert [j["date"] for j in fresh[:2]] == ["1 hour ago", "Yesterday"]  # "An Hour Ago", "Reposted Yesterday"
    no_place = next(j for j in fresh if j["title"] == "Lead Engineer, Growth")
    assert no_place["location"].startswith("Greece Norway Chile") and no_place["remote"] and no_place["exp"] == "Senior level"
    assert g.parse_builtin(EMPTY) == []

    rows = g.parse_wellfound(g._next_data(FIX["wellfound"]))
    first = rows[0][0]
    assert len(rows) == 4 and complete(j for j, _ in rows)
    assert first["title"] == "Data Scientist" and first["company"] == "Northwind Labs"  # the card's company links sit before its job link
    assert first["url"] == "https://wellfound.com/jobs/500-data-scientist" and first["date"] == "2026-11-30"
    assert first["remote"] and first["location"] == "Remote (United States) · Charlotte" and first["salary"] == "$72k – $120k"
    assert first["exp"] == "2+ years" and g.parse_wellfound({}) == [] and g.parse_wellfound({"apolloState": 5}) == []
    assert len(g.parse_wellfound(g._next_data(FIX["wellfound_all"]))) == 7  # an unknown role slug: every remote role
    assert g._wf_iso("x") == "" and g._wf_iso(1795996800) == "2026-11-30"


def test_detail_parsers():
    d = g.parse_workatastartup_job("https://www.workatastartup.com/jobs/101", g._data_page(FIX["was_job"]))
    assert d["title"] == "Principal Backend Engineer, Python" and d["company"] == "Northwind Labs"
    assert "salary: $170K - $230K" in d["facts"] and "Internship" not in str(d["facts"])
    assert d["location"] == "United States / Remote (United States)" and "68 people" in " ".join(d["facts"])
    assert d["skills"] == ["Python"] and d["apply_url"] == "" and "experience: 6+ years" in d["facts"]
    assert "\n\nWe are looking for" in d["desc"] and "\n• " not in d["desc"]  # paragraphs kept, list bullets tidied
    assert g.parse_workatastartup_job("https://www.workatastartup.com/jobs/1", {}) is None

    d = g.parse_ycombinator_job("https://www.ycombinator.com/companies/tidewater/jobs/x", g._data_page(FIX["yc_job"]))
    assert d["title"] == "Research Engineer, Grippers" and d["company"] == "Tidewater Robotics"
    assert "posted 4 months ago" in d["facts"] and "tidewater.example" in " ".join(d["facts"]) and d["apply_url"] == ""
    assert "**About the role**\n\n" in d["desc"] and len(d["desc"]) > 500  # markdown passes through with its breaks
    assert g.parse_ycombinator_job("https://www.ycombinator.com/companies/x", g._data_page(FIX["yc_landing"])) is None

    d = g.parse_remoterocketship_job(made_up.RRS_JOB_URL,
                                     g._next_data(FIX["rrs_job"]))
    assert d["company"] == "Kestrel Works" and d["location"] == "Argentina" and d["skills"][0] == "Docker"
    assert "experience: senior" in d["facts"] and "5,001-10,000 employees" in d["facts"]
    assert d["apply_url"] == made_up.RRS_APPLY_URL and "LangGraph" in d["desc"]
    assert g.parse_remoterocketship_job("https://www.remoterocketship.com/company/x/jobs/y/", {}) is None


async def test_search_functions():
    http, calls = fake_http({"workatastartup.com/jobs/search": FIX["was_search"], "ycombinator.com/jobs/role/": FIX["yc_science"],
                             "ycombinator.com/jobs": FIX["yc_landing"], "remoterocketship.com/remote-jobs": FIX["rrs"],
                             "4dayweek.io/remote-jobs": FIX["fdw_remote"], "4dayweek.io/": FIX["fdw"],
                             "builtin.com/jobs/remote": FIX["builtin"], "wellfound.com/role/r/data-scientist": FIX["wellfound"],
                             "wellfound.com/role/r/": FIX["wellfound_all"]})
    g.http = http

    def went(coro):
        """Run a source once and return (rows, the urls asked for)."""
        calls.clear()
        return run(coro), list(calls)

    rows, asked = went(g.workatastartup_jobs("python", "India", 25))
    assert asked == ["https://www.workatastartup.com/jobs/search?q=python"] and len(rows) >= 3 and complete(rows)
    assert all(j["remote"] for j in rows)  # the onsite US jobs are dropped, remote ones kept
    assert "Python" in rows[0]["title"] or "Python" in rows[0]["company"]
    assert went(g.workatastartup_jobs("zzzNoSuchWord", "", 25))[0] == []  # unknown terms come back unfiltered
    assert len(went(g.workatastartup_jobs("python", "", 3))[0]) == 3  # limit

    rows, asked = went(g.ycombinator_jobs("data scientist", "", 25))
    assert asked == ["https://www.ycombinator.com/jobs/role/science"] and len(rows) == 3 and complete(rows)
    _, asked = went(g.ycombinator_jobs("frontend engineer", "remote", 25))
    assert asked == ["https://www.ycombinator.com/jobs/role/software-engineer/remote"]
    rows, asked = went(g.ycombinator_jobs("", "", 25))  # no role in the query: the landing page's latest jobs
    assert asked == ["https://www.ycombinator.com/jobs"] and len(rows) == 12
    assert g._yc_role("chef") == "" and g._yc_location_path("Mars") == "" and g._yc_location_path("Bangalore") == ""

    rows, asked = went(g.remoterocketship_jobs("python", "", 25, page=2))
    assert asked == ["https://www.remoterocketship.com/remote-jobs/?jobTitle=python&page=2"] and len(rows) == 5
    ages = [jobs.age_hours(j["date"]) for j in rows]
    assert ages == sorted(ages)  # newest first
    assert all(j["remote"] for j in went(g.remoterocketship_jobs("python", "India", 25))[0])
    assert "page=1" in went(g.remoterocketship_jobs("python", "", 25, page=0))[1][0]  # page 0 is the first page

    rows, asked = went(g.fourdayweek_jobs("data", "", 25))
    assert asked == ["https://4dayweek.io/data-jobs"] and len(rows) == 2
    assert all("data" in (j["title"] + j["company"]).lower() for j in rows)  # the category page's other jobs are dropped
    assert went(g.fourdayweek_jobs("chef", "", 25))[1] == ["https://4dayweek.io/remote-jobs"]

    rows, asked = went(g.builtin_jobs("data scientist", "", 25, posted_within=3, page=2))
    assert asked == ["https://builtin.com/jobs/remote?search=data%20scientist&page=2&daysSinceUpdated=3"] and len(rows) == 3
    assert complete(rows)
    g.http = fake_http({})[0]
    assert went(g.builtin_jobs("zzz", "", 25))[0] == []  # a results page with no cards
    g.http = http

    rows, asked = went(g.wellfound_jobs("data scientist", "", 25))
    assert asked == ["https://wellfound.com/role/r/data-scientist?page=1"] and len(rows) == 4 and complete(rows)
    ages = [jobs.age_hours(j["date"]) for j in rows]
    assert ages == sorted(ages)
    rows, asked = went(g.wellfound_jobs("chef", "", 25))  # no known role: every remote role, the query matched here
    assert asked == ["https://wellfound.com/role/r/all?page=1"] and len(rows) == 1
    assert all("chef" in (j["title"] + j["company"]).lower() for j in rows)
    assert went(g.wellfound_jobs("python", "", 25, page=3))[1] == ["https://wellfound.com/role/r/software-engineer?page=3"]
    assert g._wf_role("data engineer") == "data-engineer" and g._wf_role("machine learning") == "ml-engineer"


async def test_detail_readers():
    http, calls = fake_http({"workatastartup.com/jobs/101": FIX["was_job"], "ycombinator.com/companies/": FIX["yc_job"],
                             "remoterocketship.com/company/kestrel-works/jobs/": FIX["rrs_job"]})
    g.http = http
    calls.clear()
    assert run(g.workatastartup_detail("https://www.ycombinator.com/companies/northwind/jobs")) is None  # another site's page
    assert run(g.ycombinator_detail("https://www.workatastartup.com/jobs/101")) is None
    assert run(g.remoterocketship_detail("https://www.remoterocketship.com/remote-jobs/?jobTitle=x")) is None  # a search page
    assert calls == []  # another site's URL is refused without a request
    d = run(g.workatastartup_detail("https://www.workatastartup.com/jobs/101?utm_source=x"))
    assert d["company"] == "Northwind Labs" and calls[-1] == "https://www.workatastartup.com/jobs/101?utm_source=x"
    d = run(g.ycombinator_detail("https://www.ycombinator.com" + made_up.YC_JOB_PATH))
    assert d["company"] == "Tidewater Robotics" and calls[-1].endswith(made_up.YC_JOB_PATH)
    d = run(g.remoterocketship_detail(made_up.RRS_JOB_URL))
    assert d["company"] == "Kestrel Works" and d["apply_url"] == made_up.RRS_APPLY_URL


def test_error_wording():
    """A board that does not answer becomes one sentence naming the next board to try."""
    async def down(url, **_):
        raise RuntimeError("HTTP 403")

    g.http = down
    async def message():
        try:
            await g.builtin_jobs("data scientist")
        except RuntimeError as e:
            return str(e)
        return ""

    assert run(message()) == "Built In did not answer (HTTP 403). Try weworkremotely."


async def jobs_global_tests():
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            out = fn()
            if out is not None:  # the async tests
                await out
            print("ok", name)
    assert set(g.SOURCES) == {"workatastartup", "ycombinator", "remoterocketship", "fourdayweek", "builtin", "wellfound"}
    assert set(g.DETAIL) == {"workatastartup", "ycombinator", "remoterocketship"}


if __name__ == "__main__":
    asyncio.run(jobs_global_tests())
