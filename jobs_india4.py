"""Instahyre jobs (India), read from the JSON API its own search page calls: plain HTTP, no login, no browser.

The endpoint narrows by skill and title words (`skills`). Its location and keyword parameters are ignored, so the rows
are filtered by query and location here, as for the other boards.
"""

from urllib.parse import quote

from net import http

_INSTAHYRE = "https://www.instahyre.com/api/v1/candidate_opportunities/job_search"


async def instahyre_jobs(query: str, location: str = "", limit: int = 25) -> list:
    import jobs
    data = (await http(f"{_INSTAHYRE}?skills={quote(query)}&limit=50&offset=0", timeout=25)).json()
    rows = [jobs._job("instahyre", o.get("title"), (o.get("employer") or {}).get("company_name"), o.get("locations") or "",
                      o.get("public_url") or "", skills=o.get("keywords") or [])
            for o in data.get("objects") or []]
    return jobs._filter(rows, query, location)[:limit]


SOURCES = {"instahyre": instahyre_jobs}
