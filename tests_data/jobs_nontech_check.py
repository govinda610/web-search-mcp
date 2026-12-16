"""Offline: ProZ translation jobs, UrbanPro categories and the Himalayas AI-training board on saved pages."""
import gzip
import json
import re
from pathlib import Path

import jobs_nontech

FX = json.loads(gzip.decompress((Path(__file__).parent / "jobs_nontech_fixtures.json.gz").read_bytes()))


class _Page:
    def __init__(self, body: str):
        self.body = body.encode()
        self.text = body
        self.via = "fixture"


async def _fake_fetch(url, *a, **kw):
    for part, key in (("proz.com", "proz"), ("urbanpro", "urbanpro"), ("himalayas", "himalayas")):
        if part in url:
            if key == "himalayas":
                class _R:
                    text = FX[key]
                return _R()
            return _Page(FX[key])
    raise AssertionError(f"unexpected fetch: {url}")


async def _fake_http(url, *a, **kw):
    class _R:
        text = FX["himalayas"]
    return _R()


async def jobs_nontech_tests():
    real_fetch, real_http = jobs_nontech.fetch.fetch, jobs_nontech.http
    jobs_nontech.fetch.fetch, jobs_nontech.http = _fake_fetch, _fake_http
    try:
        rows = await jobs_nontech.proz_jobs("", "", 10)
        assert rows and all(r["url"].startswith("https://www.proz.com/translation-jobs/") and r["title"] for r in rows), rows[:1]
        assert all(re.match(r"\d{4}-\d{2}-\d{2}", r["date"]) for r in rows), [r["date"] for r in rows[:3]]
        assert any("members first" in r["jtype"] for r in rows)
        medical = await jobs_nontech.proz_jobs("medical", "", 10)
        assert medical and all("medical" in (r["title"] + r["location"]).lower() for r in medical), [r["title"] for r in medical]
        urban = await jobs_nontech.urbanpro_jobs("data science", "Bangalore", 3)
        assert urban and any("Data Science" in r["title"] for r in urban), [r["title"] for r in urban]
        assert any("₹" in r["salary"] for r in urban), [r["salary"] for r in urban]
        him = await jobs_nontech.himalayas_aitraining_jobs("chemistry", "", 5)
        assert him and all(r["url"].startswith("https://himalayas.app/") and r["company"] for r in him), him[:1]
        assert all("chemistry" in (r["title"] + r["company"]).lower() for r in him)
        assert all(r["source"] == "himalayas_aitraining" for r in him)
    finally:
        jobs_nontech.fetch.fetch, jobs_nontech.http = real_fetch, real_http
