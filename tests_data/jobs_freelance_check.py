"""Offline tests for jobs_freelance.py: every source and detail reader runs against saved fixtures
(tests_data/jobs_freelance_fixtures.json.gz) with net.http monkeypatched; the patch is restored afterwards.
Run: uv run test_stack.py jobs_sources_tests"""
import asyncio
import gzip
import json
from pathlib import Path


FIXTURES = Path(__file__).parent / "jobs_freelance_fixtures.json.gz"


class FakeResponse:
    def __init__(self, text):
        self.text = text
        self.headers = {"content-type": "text/html"}
        self.status_code = 200

    def json(self):
        return json.loads(self.text)


def load_fixtures() -> dict:
    with gzip.open(FIXTURES, "rt") as f:
        return json.load(f)


def patch_net(fx: dict):
    import jobs_freelance as J

    async def fake_http(url, **kwargs):
        if "/projects/0.1/jobs/search/" in url:  # Freelancer's skill lookup (the role -> skill ids)
            return FakeResponse(json.dumps({"status": "success", "result": [{"id": 292, "name": "Machine Learning (ML)"}]}))
        best, best_len = None, -1
        for spec in fx.values():
            if spec["url"] == url:
                return FakeResponse(spec["text"])
            common = len(set(url.split("?")[0].split("/")) & set(spec["url"].split("?")[0].split("/")))
            if common > best_len:
                best, best_len = spec, common
        return FakeResponse(best["text"])

    return J, J.net.http, fake_http


async def jobs_freelance_tests():
    fx = load_fixtures()
    J, orig, fake = patch_net(fx)
    try:
        J.net.http = fake

        rows = await J.upwork_jobs("data scientist", limit=5)
        assert len(rows) == 5, f"upwork rows {len(rows)}"
        r = rows[0]
        assert r["title"] and r["url"].startswith("https://www.upwork.com/jobs/")
        assert r["source"] == "upwork" and r["date"]
        assert rows[0]["salary"] or rows[1]["salary"], "upwork salary missing"
        assert rows[0]["skills"], "upwork skills missing"

        rows = await J.freelancer_jobs("machine learning", limit=5)
        assert len(rows) == 5, f"freelancer rows {len(rows)}"
        assert rows[0]["source"] == "freelancer"
        assert rows[0]["date"].startswith("20") and rows[0]["url"].startswith("https://www.freelancer.com/projects/")
        assert rows[0]["jtype"] in ("fixed", "hourly")

        rows = await J.guru_jobs("machine learning", limit=5)
        assert len(rows) == 5, f"guru rows {len(rows)}"
        assert rows[0]["url"].startswith("https://www.guru.com/jobs/") and rows[0]["date"]
        assert rows[0]["jtype"] == "fixed price" and rows[0]["salary"]

        rows = await J.truelancer_jobs("machine learning", limit=5)
        assert len(rows) == 5, f"truelancer rows {len(rows)}"
        assert rows[0]["url"].startswith("https://www.truelancer.com/")
        assert rows[0]["jtype"] in ("hourly", "fixed price") and rows[0]["date"].startswith("20")

        rows = await J.alignerr_jobs("quantitative", limit=5)
        assert 1 <= len(rows) <= 5, f"alignerr rows {len(rows)}"
        assert rows[0]["company"] == "Alignerr" and "/hr" in rows[0]["salary"]

        d = await J.upwork_detail(fx["upwork_job"]["url"])
        assert d and d["title"] == "Machine Learning project" and d["desc"], "upwork_detail"
        d = await J.guru_detail(fx["guru_job"]["url"])
        assert d and d["title"] and isinstance(d["skills"], list), "guru_detail"
        assert await J.upwork_detail("https://example.com/jobs/x") is None
        assert await J.guru_detail("https://example.com/jobs/x") is None
        assert set(J.FREELANCE) == set(J.SOURCES) - {"guru"} and set(J.DETAIL) == {"upwork.com", "guru.com"}
        print("all jobs_freelance tests passed")
    finally:
        J.net.http = orig  # restore the monkeypatched attribute


if __name__ == "__main__":
    asyncio.run(jobs_freelance_tests())
