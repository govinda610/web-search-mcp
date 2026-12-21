"""Alerts queue (R-029 section 6: queue first, push second).

watchers: subscriptions the shared HTTP server re-checks on their interval: an RSS/Atom feed, new
Hacker News stories, the month's "Who is hiring" thread, public ATS job boards, a subreddit or Reddit
search, GitHub releases, a page, or a web search. fetch -> diff against what was seen -> insert:
anything new becomes a row in the alerts table (state/alerts.db), unread until an agent reads it.
A watcher's first check only records the baseline, so subscribing never floods the queue.

The same loop watches the services the server depends on (Docker, SearXNG, Tor, the agent
Chrome, the LLM providers in pi's config). One that goes down queues one alert and sends one macOS
notification; nothing repeats while it stays down; its recovery queues another alert. Docker Desktop
is started again with `open -ga Docker`, once per outage, and waited for.

Push is best effort: once the server hands over its SubscriptionBus (set_bus), every new alert also
publishes ResourceUpdated("alerts://latest") for clients holding a `subscriptions/listen` stream. The
queue is the durable path; a push only reaches a client connected at that moment.
"""
import asyncio
import contextlib
import hashlib
import html as htmllib
import json
import logging
import os
import re
import shutil
import sqlite3
import sys
import threading
import time
from datetime import datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import NamedTuple
from urllib.parse import quote, urlparse
from xml.etree import ElementTree

import httpx
from mcp.server.subscriptions import ResourceUpdated

import jobs
import knowledge
import monitor
import providers
import sources
import watch
from net import http
from store import STATE

_UA = "web-search-mcp/1.0 (+https://github.com/govinda610/web-search-mcp)"
log = logging.getLogger(__name__)

KINDS = ("rss", "hn", "hn_hiring", "ats_jobs", "jobs", "reddit", "github_releases", "page", "search")
HEALTH = "health"  # the kind on alerts raised by the service watcher (watcher_id 0: there is no watcher row)
MIN_INTERVAL, MAX_INTERVAL, DEFAULT_INTERVAL = 0.5, 168, 6  # hours
FETCH_LIMIT = 100  # items per check
KEEP_SEEN = 500  # item keys remembered per watcher, newest first
WATCH_TIMEOUT = 120  # seconds per watcher check
RETENTION_DAYS = 90  # alerts older than this are deleted on each tick
HEALTH_INTERVAL = 600  # seconds between service checks
START_DELAY = 120  # seconds before the first service check
PROBE_TIMEOUT = 8  # seconds per service probe
SEARCH_PROBE_TIMEOUT = 15  # a test search: SearXNG waits up to 10 s for its slowest engine
DOCKER_START_WAIT = 120  # seconds `open -ga Docker` gets before we report Docker as still down
CONTAINER_WAIT = 60  # seconds SearXNG then gets to answer before its own probe runs
LATEST = "alerts://latest"

DB = STATE / "alerts.db"
_conn: sqlite3.Connection | None = None  # the owner's queue (DB)
_others: dict[str, sqlite3.Connection] = {}  # other profiles' queues: state/profiles/NAME/alerts.db
_bus = None  # the server's SubscriptionBus (set_bus); None = no push, the queue only

SCHEMA = """
CREATE TABLE IF NOT EXISTS watchers (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,
    query TEXT NOT NULL,
    interval REAL NOT NULL,
    next_run REAL NOT NULL,
    last_seen REAL NOT NULL DEFAULT 0,
    seen TEXT NOT NULL DEFAULT '[]',
    last_status TEXT NOT NULL DEFAULT '',
    created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY,
    watcher_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    created REAL NOT NULL,
    read INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS services (
    name TEXT PRIMARY KEY,
    ok INTEGER NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    checked REAL NOT NULL);
"""


def _open(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    return conn


def db() -> sqlite3.Connection:
    """The calling profile's queue, one connection per process; WAL, so stdio sessions can read while the HTTP
    server writes. Each profile (profiles.py) has its own watches and alerts."""
    global _conn
    import profiles

    if not profiles.is_owner():
        name = profiles.current()
        if name not in _others:
            _others[name] = _open(profiles.state_dir(name) / "alerts.db")
        return _others[name]
    if _conn is None:
        _conn = _open(DB)
    return _conn


_db_lock = threading.Lock()


class _Result(NamedTuple):
    rows: list
    lastrowid: int
    rowcount: int


def _x(sql: str, args: tuple = ()) -> _Result:
    """One statement on the shared connection, one thread at a time (async code runs these through
    asyncio.to_thread, so a busy database never stalls the event loop). Rows are read inside the lock."""
    with _db_lock:
        cur = db().execute(sql, args)
        return _Result(cur.fetchall() if cur.description else [], cur.lastrowid, cur.rowcount)


async def _ax(sql: str, args: tuple = ()) -> _Result:
    return await asyncio.to_thread(_x, sql, args)


def set_bus(bus) -> None:
    """The server's SubscriptionBus: with it, every new alert is also pushed to listening clients."""
    global _bus
    _bus = bus


# ---------------------------------------------------------------- watchers

def _check_query(kind: str, query: str) -> None:
    if kind not in KINDS:
        raise ValueError(f"unknown kind {kind!r}; choose from {', '.join(KINDS)}")
    if not query:
        raise ValueError("query is required")
    if kind in ("rss", "page") and not re.match(r"https?://\S+$", query.split()[0]):
        raise ValueError(f"{kind} needs an http(s) URL" + (" (optionally followed by filter words)" if kind == "page" else ""))
    if kind == "jobs":
        _jobs_query(query)
    if kind == "github_releases" and not re.fullmatch(r"[\w.-]+/[\w.-]+", query):
        raise ValueError("github_releases needs a repository as owner/repo")


def subscribe(kind: str, query: str, interval_hours: float = DEFAULT_INTERVAL) -> dict:
    """Add a watcher. Its first check (the baseline) runs on the server's next tick."""
    query = query.strip()
    _check_query(kind, query)
    if not MIN_INTERVAL <= interval_hours <= MAX_INTERVAL:
        raise ValueError(f"interval_hours must be between {MIN_INTERVAL} and {MAX_INTERVAL:g}")
    cur = _x("INSERT INTO watchers (kind, query, interval, next_run, created) VALUES (?, ?, ?, 0, ?)",
             (kind, query, interval_hours, time.time()))
    return watcher(cur.lastrowid)


def watcher(watcher_id: int) -> dict | None:
    rows = _x("SELECT * FROM watchers WHERE id = ?", (watcher_id,)).rows
    return dict(rows[0]) if rows else None


def watchers() -> list[dict]:
    return [dict(r) for r in _x("SELECT * FROM watchers ORDER BY id").rows]


def unsubscribe(watcher_id: int) -> str:
    if _x("DELETE FROM watchers WHERE id = ?", (watcher_id,)).rowcount == 0:
        raise ValueError(f"no watcher {watcher_id}")
    return f"stopped watcher #{watcher_id} (its alerts stay until read and cleared)"


# ---------------------------------------------------------------- fetchers: watcher -> [{key, title, url, summary, date}]

def _plain(fragment: str, limit: int = 300) -> str:
    return re.sub(r"\s+", " ", htmllib.unescape(re.sub(r"<[^>]+>", " ", fragment or ""))).strip()[:limit]


def _local(tag) -> str:
    """An XML tag without its namespace: Atom puts every element in one."""
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _child(el, name):
    return next((c for c in el if _local(c.tag) == name), None)


def _text(el, *names) -> str:
    return next((_child(el, n).text or "" for n in names if _child(el, n) is not None), "")


def _iso(text: str) -> str:
    """RSS pubDate (RFC 822: "Tue, 02 Dec 2026 10:00:00 GMT") or an Atom timestamp -> YYYY-MM-DDTHH:MM
    in the feed's own offset; '' when absent or unparseable."""
    text = (text or "").strip()
    try:
        dt = datetime.fromisoformat(text) if re.match(r"\d{4}-\d\d-\d\dT", text) else parsedate_to_datetime(text)
    except ValueError:
        return ""
    return dt.strftime("%Y-%m-%dT%H:%M")


def feed_items(content: bytes) -> list[dict]:
    """RSS <item>s and Atom <entry>s in feed order (newest first on most feeds)."""
    out = []
    for el in ElementTree.fromstring(content.lstrip(b"\xef\xbb\xbf")).iter():
        if _local(el.tag) not in ("item", "entry"):
            continue
        link = ""
        for c in el:
            if _local(c.tag) == "link":
                if c.get("href") and c.get("rel", "alternate") == "alternate":
                    link = c.get("href")
                elif not link and (c.text or "").strip():
                    link = c.text.strip()
        if not link:
            continue
        out.append({"key": _text(el, "guid", "id").strip() or link, "url": link,
                    "title": _plain(_text(el, "title") or link, 200), "summary": _plain(_text(el, "description", "summary", "content")),
                    "date": _iso(_text(el, "pubDate", "published", "updated"))})
    return out


async def _rss(w: dict) -> list[dict]:
    return feed_items((await http(w["query"], timeout=20, headers={"User-Agent": _UA})).content)


async def _hn(w: dict) -> list[dict]:
    """Stories matching the words, by date. After the baseline, only those created since the last check
    (minus ten minutes, which the seen list covers): a ranking's top results change too slowly to show
    what is new, and are not stable enough to diff against either."""
    params = f"query={quote(w['query'])}&tags=story&hitsPerPage={FETCH_LIMIT}"
    if w["last_seen"]:
        params += f"&hitsPerPage=1000&numericFilters=created_at_i%3E{int(w['last_seen']) - 600}"
    r = await http(f"https://hn.algolia.com/api/v1/search_by_date?{params}")
    return [{"key": h["objectID"], "title": h.get("title") or "",
             "url": h.get("url") or f"https://news.ycombinator.com/item?id={h['objectID']}",
             "summary": f"{h.get('points', 0)} points · {h.get('num_comments', 0)} comments",
             "date": (h.get("created_at") or "")[:10]} for h in r.json().get("hits", []) if h.get("title")]


async def _hn_hiring(w: dict) -> list[dict]:
    return [{"key": j["url"], "title": " | ".join(x for x in (j["company"], j["title"], j["location"]) if x),
             "url": j["url"], "summary": "remote" if j["remote"] else "", "date": j["date"]}
            for j in await jobs.hn_hiring(w["query"], "", FETCH_LIMIT)]


async def _ats_jobs(w: dict) -> list[dict]:
    role, _, location = w["query"].partition(",")
    return [{"key": j["url"], "title": f"{j['title']} · {j['company']}", "url": j["url"],
             "summary": " · ".join(x for x in (j["location"], "remote" if j["remote"] else "", j["date"]) if x),
             "date": j["date"]} for j in await jobs.ats_search(role.strip(), location.strip(), FETCH_LIMIT) if j["url"]]


def _jobs_query(query: str) -> tuple[str, str, list]:
    """'role, place, sources' -> (role, place, board names); sources are boards or groups (india, uk, remote...),
    space or comma separated after the second comma. Default: linkedin, naukri, indeed."""
    role, _, rest = query.partition(",")
    place, _, srcs = rest.partition(",")
    names = re.findall(r"[\w-]+", srcs) or ["linkedin", "naukri", "indeed"]
    boards = list(dict.fromkeys(b for n in names for b in jobs.GROUPS.get(n, [n])))
    unknown = [b for b in boards if b not in jobs.SOURCES]
    if unknown:
        raise ValueError(f"unknown job sources {unknown}; boards: {', '.join(jobs.SOURCES)}; groups: {', '.join(jobs.GROUPS)}")
    return role.strip(), place.strip(), boards


async def _jobs(w: dict) -> list[dict]:
    """Postings from the last 3 days on the chosen boards, newest first; a new one is a job not seen before."""
    role, place, boards = _jobs_query(w["query"])
    opts = {"posted_within": 3, "sort": "date", "page": 1}
    runs = await asyncio.gather(*(jobs.SOURCES[b](role, place, 15, **opts) if b in jobs.OPTIONED
                                  else jobs.SOURCES[b](role, place, 15) for b in boards), return_exceptions=True)
    rows = [j for run in runs if isinstance(run, list) for j in jobs._fresh(run, 3)]
    if not rows and any(isinstance(r, Exception) for r in runs):
        raise next(r for r in runs if isinstance(r, Exception))
    return [{"key": j["url"], "title": f"{j['title']} · {j['company']}", "url": j["url"],
             "summary": " · ".join(x for x in (j["source"], j["location"], j.get("salary", ""), j["date"]) if x),
             "date": j["date"]} for j in rows if j["url"]]


async def _reddit(w: dict) -> list[dict]:
    """A subreddit's new posts (Arctic Shift archive, newest first: no browser needed), or new posts
    matching words (the search routes: agent Chrome, then the archive inside one subreddit)."""
    m = re.match(r"r/([\w+-]+)\s*(.*)", w["query"])
    sub, words = (m[1], m[2].strip()) if m else ("", w["query"])
    if words:
        _, rows = await sources.reddit_search_rows(words, sub, "new", FETCH_LIMIT)
    else:
        rows = await sources._arctic_posts({"subreddit": sub, "sort": "desc"}, FETCH_LIMIT, 15)
    return [{"key": r["url"], "title": r["title"], "url": r["url"], "date": str(r.get("date") or ""),
             "summary": " · ".join(x for x in (f"u/{r.get('author')}", f"score {r.get('score')}",
                                               f"{r.get('comments')} comments") if x)} for r in rows]


async def _github_releases(w: dict) -> list[dict]:
    return [{"key": r["url"], "title": r["title"], "url": r["url"], "summary": r["snippet"], "date": r["date"]}
            for r in await knowledge.github_releases(w["query"], FETCH_LIMIT)]


async def _search(w: dict) -> list[dict]:
    """New pages for a query: the local SearXNG's results from the last week (without a date filter the
    top results barely change, so nothing would ever look new)."""
    found = await providers.search_searxng(w["query"], FETCH_LIMIT, os.environ, 20, {"time_range": "week"})
    return [{"key": r["url"], "title": r["title"], "url": r["url"], "summary": r.get("snippet", ""),
             "date": r.get("published", "")} for r in found]


async def _page(w: dict) -> list[dict]:
    """monitor.check keeps the page's baseline (the same one page_watch uses): a diff becomes one alert."""
    url, _, words = w["query"].partition(" ")
    result = await monitor.check(url, words.strip())
    if result.startswith(("Baseline stored", "unchanged since")):
        return []
    return [{"key": hashlib.sha256(result.encode()).hexdigest(), "title": f"page changed: {url}",
             "url": url, "summary": result[:2000], "date": ""}]


FETCHERS = {"rss": _rss, "hn": _hn, "hn_hiring": _hn_hiring, "ats_jobs": _ats_jobs, "jobs": _jobs, "reddit": _reddit,
            "github_releases": _github_releases, "page": _page, "search": _search}


# ---------------------------------------------------------------- the check: fetch -> diff -> insert

async def add(kind: str, title: str, summary: str = "", url: str = "", watcher_id: int = 0) -> int:
    """Queue one alert and tell listening clients (best effort). Returns its id."""
    cur = await _ax("INSERT INTO alerts (watcher_id, kind, title, summary, url, created) VALUES (?, ?, ?, ?, ?, ?)",
                    (watcher_id, kind, title, summary, url, time.time()))
    if _bus is not None:
        with contextlib.suppress(Exception):  # a listener or transport problem must not lose the alert
            await _bus.publish(ResourceUpdated(uri=LATEST))
    return cur.lastrowid


async def check_watcher(w: dict) -> int:
    """Fetch one watcher, queue what wasn't seen, remember it. The first check only records the baseline.
    Returns the number of alerts queued."""
    now = time.time()
    await _ax("UPDATE watchers SET next_run = ? WHERE id = ?", (now + w["interval"] * 3600, w["id"]))  # first: a crash mid-fetch must not re-run it forever
    try:
        items = await asyncio.wait_for(FETCHERS[w["kind"]](w), WATCH_TIMEOUT)
    except Exception as e:  # noqa: BLE001 - a dead source is recorded, not raised: the loop goes on
        why = str(e).strip() or type(e).__name__
        await _ax("UPDATE watchers SET last_status = ? WHERE id = ?", (f"failed ({why})"[:200], w["id"]))
        return 0
    seen = json.loads(w["seen"])
    fresh = [] if not w["last_seen"] else [it for it in items if it["key"] not in seen]
    for it in fresh:
        await add(w["kind"], it["title"], it["summary"], it["url"], w["id"])
    keys = {it["key"] for it in items}
    seen = [it["key"] for it in items] + [k for k in seen if k not in keys]
    status = (f"baseline: {len(items)} items, alerts start with the next check" if not w["last_seen"]
              else f"{len(fresh)} new of {len(items)}")
    await _ax("UPDATE watchers SET last_seen = ?, seen = ?, last_status = ? WHERE id = ?",
              (now, json.dumps(seen[:KEEP_SEEN]), status, w["id"]))
    return len(fresh)


async def check_due() -> list[str]:
    """Run every watcher whose interval has passed, one at a time (one request at a time per upstream,
    one agent Chrome at a time). Returns one status line per watcher."""
    lines = []
    for w in (w for w in await asyncio.to_thread(watchers) if w["next_run"] <= time.time()):
        queued = await check_watcher(w)
        status = (await asyncio.to_thread(watcher, w["id"]) or {}).get("last_status", "")
        lines.append(f"#{w['id']} {w['kind']} {w['query'][:60]}: {status}"
                     + (f" -> {queued} alert(s)" if queued else ""))
    await _ax("DELETE FROM alerts WHERE created < ?", (time.time() - RETENTION_DAYS * 86400,))
    return lines


async def run_forever(tick_seconds: int = 60) -> None:
    """HTTP mode only (one long-lived process): run the due watchers every tick, the service checks
    every HEALTH_INTERVAL seconds."""
    health_task = asyncio.create_task(_health_forever())
    try:
        import profiles

        while True:
            for name in profiles.names():  # every profile's watches, each with its own Chrome and queue
                mark = profiles.PROFILE.set(name)
                try:
                    for line in await check_due():
                        log.info("alerts (%s): %s", name, line)
                except Exception as e:  # noqa: BLE001 - one profile's broken queue must not stop the others
                    log.warning("alerts (%s): %s", name, e)
                finally:
                    profiles.PROFILE.reset(mark)
            await asyncio.sleep(tick_seconds)
    finally:
        health_task.cancel()


# ---------------------------------------------------------------- the queue

def list_alerts(since_hours: int = 168, limit: int = 50) -> list[dict]:
    """Newest first."""
    rows = _x("SELECT * FROM alerts WHERE created >= ? ORDER BY created DESC, id DESC LIMIT ?",
              (time.time() - since_hours * 3600, limit)).rows
    return [dict(r) for r in rows]


def unread_count() -> int:
    return _x("SELECT count(*) FROM alerts WHERE read = 0").rows[0][0]


def mark_read(since_hours: int = 168) -> int:
    return _x("UPDATE alerts SET read = 1 WHERE read = 0 AND created >= ?", (time.time() - since_hours * 3600,)).rowcount


def clear_read(since_hours: int = 168) -> int:
    return _x("DELETE FROM alerts WHERE read = 1 AND created >= ?", (time.time() - since_hours * 3600,)).rowcount


def _when(epoch: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(epoch))


def render(action: str, since_hours: int = 168) -> str:
    """The alerts tool's text: the queue (unread marked NEW), then the watchers and their last check.
    read marks the alerts in the window read; clear deletes the read ones in the window."""
    if action == "read":
        return f"marked {mark_read(since_hours)} read ({unread_count()} unread left)"
    if action == "clear":
        return f"deleted {clear_read(since_hours)} read alerts ({unread_count()} unread kept)"
    rows = list_alerts(since_hours)
    unread = sum(1 for r in rows if not r["read"])
    older = unread_count() - unread  # server_status counts every unread alert, whatever its age
    out = [f"{unread} unread of {len(rows)} alerts from the last {since_hours} h"
           + (" (newest 50 shown)" if len(rows) == 50 else "") + (f"; {older} more unread older than that" if older > 0 else "")]
    for r in rows:
        out.append(f"#{r['id']} {'NEW' if not r['read'] else '   '} [{r['kind']}] {r['title']}  ({_when(r['created'])})")
        if r["url"]:
            out.append(f"      {r['url']}")
        if r["summary"]:
            out.append("      " + r["summary"].replace("\n", "\n      "))
    subs = watchers()
    out.append("\nWatchers (the shared HTTP server checks them; a first check only records what exists):"
               if subs else "\nNo watchers. watch(action='add', kind, query) adds one.")
    for w in subs:
        state = f"last check {_when(w['last_seen'])}: {w['last_status']}" if w["last_seen"] else "not checked yet"
        out.append(f"#{w['id']} {w['kind']} {w['query'][:80]} every {w['interval']:g} h; {state}; "
                   f"next {_when(w['next_run']) if w['next_run'] else 'on the next tick'}")
    return "\n".join(out)


def latest_text() -> str:
    """alerts://latest: the unread alerts, compactly."""
    rows = [r for r in list_alerts(24 * 30, 20) if not r["read"]]
    if not rows:
        return "No unread alerts."
    return "\n".join(f"[{r['kind']}] {r['title']} ({_when(r['created'])})" + (f"\n  {r['url']}" if r["url"] else "")
                     + (f"\n  {r['summary'][:300]}" if r["summary"] else "") for r in rows)


# ---------------------------------------------------------------- service health

SERVICES = ("docker", "searxng", "tor", "chrome", "llm")
_IMPACT = {
    "docker": "SearXNG runs in it: web/news/image search falls back to the cloud providers "
              "(their quota) and JavaScript pages may not render until it is back.",
    "searxng": "web_search, news_search and image_search fall back to the cloud providers (their quota) or fail.",
    "tor": "sites your ISP blocks (media and mirrors fall back to Tor) can't be reached until it is back.",
    "chrome": "logged-in sites (Reddit, LinkedIn, Instagram...), prices and the browser tool fail "
              "until it is back; the next fetch starts it again.",
    "llm": "deep_research reports, fetch_page extract and web_search answer=True need a model.",
}


async def _docker_version() -> str | None:
    """The daemon's version; None when docker isn't installed; raises when the daemon is down."""
    if not shutil.which("docker"):
        return None
    proc = await asyncio.create_subprocess_exec("docker", "info", "--format", "{{.ServerVersion}}",
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), PROBE_TIMEOUT)
    except TimeoutError:
        proc.kill()
        raise RuntimeError("docker did not answer in time (daemon down or still starting)") from None
    if proc.returncode:
        raise RuntimeError("docker daemon is not running")
    return f"daemon {out.decode().strip()}"


async def _status(url: str, headers: dict | None = None) -> int:
    """Status code of a local service; 4xx still means it is up (an auth problem is not an outage)."""
    async with httpx.AsyncClient(timeout=PROBE_TIMEOUT) as c:
        r = await c.get(url, headers=headers or {"User-Agent": _UA})
    if r.status_code >= 500:
        raise RuntimeError(f"HTTP {r.status_code}")
    return r.status_code


async def _probe(name: str) -> str | None:
    """A detail line when the service is up, None when this machine doesn't use it; raises when it's down."""
    if name == "docker":
        return await _docker_version()
    if name == "searxng":
        base = os.environ.get("SEARXNG_URL", "").rstrip("/")
        if not base:
            return None
        # Up or down is SearXNG's own /healthz. A real search waits up to max_request_timeout (10 s) for the
        # slowest outside engine, so timing one against PROBE_TIMEOUT reported "down" every time DuckDuckGo
        # or Brave was slow; the search now only describes how the engines are doing.
        async with httpx.AsyncClient(timeout=PROBE_TIMEOUT, headers={"User-Agent": _UA}) as c:
            alive = await c.get(f"{base}/healthz")
        if alive.status_code != 200:
            raise RuntimeError(f"healthz HTTP {alive.status_code}")
        try:
            async with httpx.AsyncClient(timeout=SEARCH_PROBE_TIMEOUT, headers={"User-Agent": _UA}) as c:
                data = (await c.get(f"{base}/search", params={"q": "test", "format": "json"})).json()
        except Exception as e:  # noqa: BLE001 - running, the engines are just slow or refusing
            return f"running; a test search did not finish ({type(e).__name__})"
        down = [e[0] for e in data.get("unresponsive_engines", [])]
        return (f"running, {len(data.get('results', []))} results"
                + (f"; engines not answering: {', '.join(down[:6])}" if down else ""))
    if name == "tor":
        if os.environ.get("TOR_PROXY") == "":  # set to empty: Tor is off on purpose
            return None
        u = urlparse(os.environ.get("TOR_PROXY") or "socks5h://127.0.0.1:9050")
        _, writer = await asyncio.wait_for(asyncio.open_connection(u.hostname, u.port or 9050), PROBE_TIMEOUT)
        writer.close()
        return f"SOCKS port {u.port or 9050} open"
    if name == "chrome":
        url = os.environ.get("CHROME_CDP_URL", "").rstrip("/")
        return f"CDP HTTP {await _status(url + '/json/version')}" if url else None
    if name == "llm":
        import llm

        found = [f"{n} ({m})" for n, m, *_ in await asyncio.to_thread(llm._providers)]  # a Keychain lookup can block
        if not found:
            raise RuntimeError("no coding-plan model is configured in pi (~/.pi/agent/models-store.json + auth.json)")
        return "configured: " + ", ".join(found)
    raise ValueError(f"unknown service {name!r}")


async def _docker_up() -> str | None:
    try:
        return await _docker_version()
    except Exception:  # noqa: BLE001 - not up yet
        return None


async def _searxng_up() -> bool:
    try:
        await _probe("searxng")
        return True
    except Exception:  # noqa: BLE001 - containers still starting
        return False


async def _restart_docker(app: str = "Docker") -> str | None:
    """`open -ga Docker` (Docker Desktop, no window in front), then wait for the daemon and for SearXNG.
    None at once when there is no such app (OrbStack, colima...), and on Linux, where Docker is a system
    service this server has no right to start."""
    if sys.platform != "darwin":
        return None
    proc = await asyncio.create_subprocess_exec("open", "-ga", app, stdout=asyncio.subprocess.DEVNULL,
                                                stderr=asyncio.subprocess.DEVNULL)
    if await proc.wait():  # no Docker Desktop app (OrbStack, colima...): nothing to start
        return None
    deadline = time.monotonic() + DOCKER_START_WAIT
    while time.monotonic() < deadline:
        await asyncio.sleep(5)
        if version := await _docker_up():
            deadline = time.monotonic() + CONTAINER_WAIT
            while time.monotonic() < deadline and not await _searxng_up():
                await asyncio.sleep(5)
            return f"{version}, started again by the health watcher"
    return None


async def _notify(title: str, message: str) -> None:
    if os.environ.get("ALERTS_NOTIFY", "1") != "0":
        await asyncio.to_thread(watch.notify, title, message)  # Mac: Notification Center; anywhere: Telegram if set


async def _transition(name: str, ok: bool, detail: str) -> str:
    """Record the service's state. A new outage queues one alert and one notification, a recovery
    queues one alert; nothing is queued while a service stays down or stays up."""
    rows = (await _ax("SELECT ok FROM services WHERE name = ?", (name,))).rows
    was = rows[0][0] if rows else None
    await _ax("INSERT OR REPLACE INTO services (name, ok, detail, checked) VALUES (?, ?, ?, ?)",
              (name, ok, detail, time.time()))
    if not ok and was != 0:  # it was up, or had never been seen
        await add(HEALTH, f"{name} is down: {detail}", _IMPACT.get(name, ""))
        await _notify(f"web-search: {name} is down", detail)
        return f"{name}: DOWN ({detail})"
    if ok and was == 0:
        await add(HEALTH, f"{name} is back", detail)
        return f"{name}: recovered ({detail})"
    return f"{name}: {'up' if ok else 'still down'} ({detail})"


async def _checked(name: str) -> tuple[bool, str] | None:
    """(ok, detail) for one service, or None when this machine doesn't use it."""
    try:
        detail = await asyncio.wait_for(_probe(name), PROBE_TIMEOUT + SEARCH_PROBE_TIMEOUT + 2)
    except Exception as e:  # noqa: BLE001 - any failure is the probe's answer
        return False, (str(e).strip() or type(e).__name__)[:200]
    return (True, detail) if detail is not None else None


async def check_services(start_docker: bool = True) -> list[str]:
    """One pass over the services, Docker first: when its daemon is down, Docker Desktop is started once
    and re-checked (the containers that depend on it get time to answer before their own probes).
    Returns "name: up | DOWN | recovered | still down (detail)" per service."""
    lines, state = [], await _checked("docker")
    if state and not state[0]:
        lines.append(await _transition("docker", *state))
        if start_docker and (version := await _restart_docker()):
            state = True, version
    if state:
        lines.append(await _transition("docker", *state))
    for name in SERVICES[1:]:
        if state := await _checked(name):
            lines.append(await _transition(name, *state))
    return lines


async def _health_forever() -> None:
    await asyncio.sleep(START_DELAY)  # at login the server and Docker Desktop start together: let Docker win
    while True:
        try:
            for line in await check_services():
                log.info("health: %s", line)
        except Exception as e:  # noqa: BLE001 - the watcher must survive anything
            log.warning("service check failed: %s", e)
        await asyncio.sleep(HEALTH_INTERVAL)


if __name__ == "__main__":
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).parent / ".env")  # the server does this before importing; a bare run needs it too
    args = sys.argv[1:]
    cmd = args[0] if args else "list"
    hours = int(args[1]) if len(args) > 1 and args[1].isdigit() else 168
    if cmd == "list":
        print(render("list", hours))
    elif cmd == "read":
        print(render("read", hours))
    elif cmd == "subscribe" and len(args) >= 3:
        print(json.dumps(subscribe(args[1], args[2], float(args[3]) if len(args) > 3 else DEFAULT_INTERVAL), indent=1))
    elif cmd == "unsubscribe" and len(args) > 1:
        print(unsubscribe(int(args[1])))
    elif cmd == "check":
        for line in asyncio.run(check_due()):
            print(line)
    elif cmd == "health":
        for line in asyncio.run(check_services()):
            print(line)
    elif cmd == "run":
        asyncio.run(run_forever())
    else:
        print("usage: alerts.py list|read [hours] | subscribe KIND QUERY [hours] | unsubscribe ID | check | health | run")
