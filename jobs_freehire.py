"""freehire (freehire.me, MIT): tech jobs crawled from company career boards, read from its keyless public search API.

`source_type=ats` keeps only the postings from companies' own boards (not the job-board aggregators it also indexes).
Public reads carry no original link, so a row's URL is freehire's redirect to the posting. Its cities are spelled its
own way ("Bengaluru"), and the location is matched as a word of the full-text search.
"""

from urllib.parse import urlencode

from net import http

_SEARCH = "https://freehire.me/api/v1/jobs/search"


async def freehire_jobs(query: str, location: str = "", limit: int = 25) -> list:
    import jobs
    text = " ".join(part for part in (query, location) if part)
    params = urlencode({"q": text, "source_type": "ats", "sort": "posted_at", "limit": 50})  # the title filter below keeps few
    data = (await http(f"{_SEARCH}?{params}", timeout=25)).json()
    rows = [jobs._job("freehire", o.get("title"), o.get("company"), o.get("location") or "",
                      o.get("apply_url") or "", (o.get("posted_at") or "")[:10], bool(o.get("remote")))
            for o in data.get("data") or []]
    return jobs._on_topic(rows, query)[:limit]


SOURCES = {"freehire": freehire_jobs}
