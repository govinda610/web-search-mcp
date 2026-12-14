"""Offline fixtures for jobs_india2 (no browser or network)."""
import asyncio
import json

import jobs_india2 as india2

ROW = {"title": "Data Scientist", "company": "Acme", "rating": "4.2",
       "location": "Bengaluru", "salary": "₹8L - ₹12L (Glassdoor Est.)",
       "age": "24h", "url": "https://www.glassdoor.co.in/job-listing/data-scientist-acme-JV.htm?jl=1",
       "skills": ["Python", "SQL"]}


async def jobs_india2_tests():
    """URL building, card/detail mapping, limits, empty pages and foreign URLs."""
    url = india2._glassdoor_url("data scientist", "Bangalore", 3, "date", 2)
    assert url == ("https://www.glassdoor.co.in/Job/bangalore-data-scientist-jobs-"
                   "SRCH_IL.0,9_IC2940587_KE10,24_IP2.htm?fromAge=3&sortBy=date_desc")
    assert "sc.keyword=data%20scientist" in india2._glassdoor_url("data scientist", "Pune", 0, "relevance", 1)
    assert india2._posted("30d+") == "30+ days ago"
    assert india2._posted("2w") == "2 weeks ago"

    original = india2.chrome.render
    seen = []

    async def search_render(url, **kwargs):
        seen.append(url)
        return url, "", json.dumps([ROW, ROW])

    india2.chrome.render = search_render
    try:
        rows = await india2.glassdoor_jobs("data scientist", "Bangalore", 1, 3, "date", 1)
        assert len(rows) == 1 and seen[0].endswith("fromAge=3&sortBy=date_desc")
        assert rows[0]["title"] == "Data Scientist" and rows[0]["company"] == "Acme"
        assert rows[0]["date"] == "24 hours ago" and rows[0]["rating"] == "4.2"
        assert rows[0]["salary"].startswith("₹8L") and rows[0]["skills"] == ["Python", "SQL"]

        async def empty_render(url, **kwargs):
            return url, "", "[]"

        india2.chrome.render = empty_render
        assert await india2.glassdoor_jobs("nothing", "Bangalore") == []

        async def detail_render(url, **kwargs):
            raw = {"title": "Data Scientist", "header": "Acme\n4.2\nData Scientist\n₹8L - ₹12L/yr",
                   "location": "Bengaluru", "desc": "Build models.\nShow more",
                   "apply_url": "https://acme.example/careers/1"}
            return url, "", json.dumps(raw)

        india2.chrome.render = detail_render
        d = await india2.glassdoor_detail(ROW["url"])
        assert d["company"] == "Acme" and d["desc"] == "Build models."
        assert d["facts"] == ["₹8L - ₹12L/yr"] and d["apply_url"].startswith("https://acme.example/")
        assert await india2.glassdoor_detail("https://example.com/job/1") is None
    finally:
        india2.chrome.render = original


if __name__ == "__main__":
    asyncio.run(jobs_india2_tests())
    print("jobs_india2_tests: OK")
