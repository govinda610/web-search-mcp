"""freehire (freehire.me, MIT): tech jobs crawled from company career boards, read from its keyless public search API.

`source_type=ats` keeps only the postings from companies' own boards (not the job-board aggregators it also indexes).
Public reads carry no original link, so a row's URL is freehire's redirect to the posting. Its cities are spelled its
own way ("Bengaluru"), and the location is matched as a word of the full-text search.
"""

import asyncio
import re
from urllib.parse import urlencode, urljoin

from curl_cffi.requests import AsyncSession

from net import http

_SEARCH = "https://freehire.me/api/v1/jobs/search"


async def posting_behind(url: str) -> str:
    """The posting itself behind one of freehire's redirects, or behind Workable's short link (apply.workable.com/j/ID);
    any other URL, or a redirect that doesn't answer, as it is. A Workable posting that is gone raises LookupError."""
    async with AsyncSession(impersonate="chrome", timeout=15) as session:
        for _ in range(2):  # freehire's own redirect, then Workable's
            if not re.match(r"https://(?:freehire\.me/api/v1/go/|apply\.workable\.com/j/)", url):
                break
            try:
                target = urljoin(url, (await session.get(url, allow_redirects=False)).headers.get("location") or "")
            except Exception:  # noqa: BLE001 - the redirect itself still opens the posting
                break
            if target.startswith("https://apply.workable.com/oops"):
                raise LookupError("this posting is no longer on the company's board (closed or filled)")
            if not target.startswith("https://") or target == url:
                break
            url = re.sub(r"[?&]utm_source=freehire\.me$", "", target)
    return url


async def _still_there(row: dict) -> dict | None:
    try:
        return {**row, "url": await posting_behind(row["url"])}
    except LookupError:
        return None


async def freehire_jobs(query: str, location: str = "", limit: int = 25) -> list:
    import jobs
    text = " ".join(part for part in (query, location) if part)
    params = urlencode({"q": text, "source_type": "ats", "sort": "posted_at", "limit": 50})  # the title filter below keeps few
    data = (await http(f"{_SEARCH}?{params}", timeout=25)).json()
    rows = [jobs._job("freehire", o.get("title"), o.get("company"), o.get("location") or "",
                      o.get("apply_url") or "", (o.get("posted_at") or "")[:10], bool(o.get("remote")))
            for o in data.get("data") or []]
    rows = await asyncio.gather(*(_still_there(row) for row in jobs._on_topic(rows, query)[:limit]))
    return [row for row in rows if row]


SOURCES = {"freehire": freehire_jobs}
