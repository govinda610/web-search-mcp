"""Offline: AI-training, Maven, Kaggle and Opire readers on saved responses (jobs_work_fixtures.json.gz)."""
import gzip
import json
from pathlib import Path

import jobs_work

FX = json.loads(gzip.decompress((Path(__file__).parent / "jobs_work_fixtures.json.gz").read_bytes()))


class _Reply:
    def __init__(self, text: str):
        self.text, self.content = text, text.encode()

    def json(self):
        return json.loads(self.text)


async def _fake_http(url, **kw):
    for part, key in (("aitraining.jobs", "ait"), ("maven.co", "maven"), ("kaggle.com", "kaggle"), ("opire.dev", "opire")):
        if part in url:
            return _Reply(FX[key])
    raise AssertionError(f"unexpected request: {url}")


async def jobs_work_tests():
    real_http, real_auth = jobs_work.http, jobs_work._kaggle_auth
    jobs_work.http, jobs_work._kaggle_auth = _fake_http, lambda: {"Authorization": "Bearer test"}
    try:
        rows = await jobs_work.aitraining_jobs("machine learning", "Bengaluru")
        assert rows and all(r["title"] and r["company"] and r["url"].startswith("https://aitraining.jobs/") for r in rows), rows[:1]
        assert not any("src=mcp" in r["url"] for r in rows) and any(r["salary"] for r in rows)
        assert jobs_work._country("Bengaluru") == "IN" and jobs_work._country("Dubai") == "AE" and jobs_work._country("") == ""
        mine = await jobs_work.SOURCES["micro1"]("data", "", 5)
        assert all(r["source"] == "micro1" for r in mine)
        projects = await jobs_work.maven_jobs("", "", 20)
        assert len(projects) >= 5 and all(r["url"].startswith("https://www.maven.co/open-projects/") and r["date"] for r in projects)
        topic = await jobs_work.maven_jobs("payment gateways", "", 20)
        assert topic and all("payment" in r["title"].lower() or "gateway" in r["title"].lower() for r in topic), topic
        comps = await jobs_work.kaggle_jobs("llm", "", 10)
        assert comps and all(r["url"].startswith("https://www.kaggle.com/competitions/") and "ends" in r["jtype"] for r in comps)
        bounties = await jobs_work.opire_jobs("", "", 10)
        assert bounties and all(r["salary"].startswith("$") and r["url"].startswith("https://github.com/") for r in bounties)
        assert [r["date"] for r in bounties] == sorted((r["date"] for r in bounties), reverse=True)
    finally:
        jobs_work.http, jobs_work._kaggle_auth = real_http, real_auth
