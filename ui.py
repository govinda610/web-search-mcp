"""A search page for people, served by the HTTP server at http://127.0.0.1:8765/.

Unlike the tools, which merge their sources into one answer for an agent, the page shows what
every source returned on its own, as each one finishes, next to the merged list. It calls the same
source functions the tools use, so a fix to a source shows up in both. News, Social and Live call
what news_search, social_fetch and live_data call (datasets, social, sources.reddit_fetch, live).

Only reachable as localhost, and every /ui/api call must carry the X-Requested-With header: a
browser can't add that header cross-site without a CORS preflight, which these routes never
answer, so a web page you visit can't make this server search or download things."""
import asyncio
import itertools
import json
import re
import time
from datetime import date, timedelta
from pathlib import Path

import httpx
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response, StreamingResponse

import accounts
import agent
import datasets
import health
import hostenv
import knowledge
import live
import media
import movies
import papers
import providers
import social
import subtitles as subs
import torrent
from store import trim

PAGE = Path(__file__).with_name("ui.html")
HEADER = ("x-requested-with", "web-search-ui")
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
SEARXNG_CATEGORIES = ["general", "news", "images", "videos", "science", "it", "files", "music", "social media"]
SOURCE_TIMEOUT = 150  # seconds; the page shows each source as it lands, so slow ones only delay their own panel
RECENCY_DAYS = {"day": 1, "week": 7, "month": 31, "year": 366}  # as news_search
LIVE_KINDS = [*live.KINDS, "places", "sec_filings"]  # live_data's kinds: live.KINDS plus two from datasets
_jobs: dict[int, dict] = {}
_job_ids = itertools.count(1)
_agent_stops: dict[str, asyncio.Event] = {}  # running agent runs, so the page's Stop button can end one
_job_tasks: dict[int, asyncio.Task] = {}  # keeps running downloads alive, and lets the page cancel them


def _allowed(request: Request, api: bool) -> bool:
    import httpauth

    # With MCP_AUTH_TOKEN set, the middleware has already checked the token, so any host name may serve the page
    # (a domain behind nginx); without one, only this machine. API calls also need the page's own header (CSRF).
    import profiles

    local = request.url.hostname in LOCAL_HOSTS or bool(httpauth.token())
    profiles.PROFILE.set(request.headers.get(profiles.HEADER) or profiles.OWNER)  # whose page this is (httpauth set it)
    profiles.AGENT.set(request.headers.get(profiles.AGENT_HEADER) == "1")
    if profiles.AGENT.get() and not (api and request.path_params.get("action") in FOR_AGENTS):
        return False
    return local and (not api or request.headers.get(HEADER[0]) == HEADER[1])


FOR_AGENTS = {"files", "driving", "busy"}  # what an agent's token may ask of the page; the rest is the person's own
FILE_MAX = 25_000_000


def _profile_files() -> dict:
    """The caller's folders on this server: files (sent up for forms) and downloads (what its downloads saved)."""
    import profiles

    root = profiles.state_dir()
    return {"files": root / "files", "downloads": root / "downloads"}


async def _files(request: Request) -> Response:
    """GET: list (or ?name=downloads/x.pdf: that file). POST raw bytes with x-file-name: saved under files/."""
    folders = _profile_files()
    if request.method == "POST":
        name = re.sub(r"[^\w.\- ]", "_", Path(request.headers.get("x-file-name", "")).name)[:120]
        if not name or name.startswith("."):
            return JSONResponse({"error": "send the file name in x-file-name"}, status_code=400)
        data = await request.body()
        if not data or len(data) > FILE_MAX:
            return JSONResponse({"error": f"a file of 1 byte to {FILE_MAX // 1_000_000} MB"}, status_code=400)
        folders["files"].mkdir(parents=True, exist_ok=True)
        (folders["files"] / name).write_bytes(data)
        return JSONResponse({"saved": f"files/{name}", "bytes": len(data)})
    wanted = request.query_params.get("name", "")
    if wanted:
        kind, _, rest = wanted.partition("/")
        base = folders.get(kind)
        path = (base / rest).resolve() if base and rest else None
        if not path or not path.is_relative_to(base.resolve()) or not path.is_file():
            return JSONResponse({"error": f"no file {wanted!r}"}, status_code=404)
        return FileResponse(path, filename=path.name)
    listing = [{"name": f"{kind}/{p.relative_to(base).as_posix()}", "bytes": p.stat().st_size,
                "modified": int(p.stat().st_mtime)}
               for kind, base in folders.items() if base.exists() for p in sorted(base.rglob("*")) if p.is_file()]
    return JSONResponse(listing)

HISTORY_MAX = 300_000_000  # bytes once unpacked: a slim history of a few years is far less


async def _history_push(request: Request) -> Response:
    """POST gzip bytes; x-chrome-profile: a label, x-kind: history (a SQLite file with Chrome's urls table) or bookmarks
    (Chrome's Bookmarks JSON). Saved in the caller's own state/.../chrome-history/LABEL/ for personal's history tools."""
    import gzip
    import sqlite3
    import tempfile

    import profiles

    label = re.sub(r"[^a-z0-9-]+", "-", request.headers.get("x-chrome-profile", "").lower()).strip("-")[:40]
    kind = request.headers.get("x-kind", "")
    if not label or kind not in ("history", "bookmarks"):
        return JSONResponse({"error": "send x-chrome-profile and x-kind: history|bookmarks"}, status_code=400)
    body = await request.body()
    if not body or len(body) > FILE_MAX:
        return JSONResponse({"error": f"1 byte to {FILE_MAX // 1_000_000} MB, gzipped"}, status_code=400)
    try:
        data = gzip.decompress(body)
    except (OSError, EOFError):
        return JSONResponse({"error": "the body must be gzip"}, status_code=400)
    if len(data) > HISTORY_MAX:
        return JSONResponse({"error": "too big once unpacked; push fewer days (--days)"}, status_code=400)
    folder = profiles.state_dir() / "chrome-history" / label
    folder.mkdir(parents=True, exist_ok=True)
    if kind == "bookmarks":
        try:
            if not isinstance(json.loads(data).get("roots"), dict):
                raise ValueError
        except (ValueError, AttributeError):
            return JSONResponse({"error": "not a Chrome Bookmarks file"}, status_code=400)
        target, count = folder / "Bookmarks", 0
    else:
        with tempfile.NamedTemporaryFile(dir=folder, suffix=".tmp", delete=False) as tmp:
            tmp.write(data)
        try:
            db = sqlite3.connect(f"file:{tmp.name}?mode=ro", uri=True)
            try:
                count = db.execute("SELECT count(*) FROM urls WHERE last_visit_time >= 0 AND hidden >= 0 "
                                   "AND url IS NOT NULL AND title IS NOT NULL AND visit_count >= 0").fetchone()[0]
            finally:
                db.close()
        except sqlite3.Error:
            Path(tmp.name).unlink(missing_ok=True)
            return JSONResponse({"error": "not a Chrome history database"}, status_code=400)
        Path(tmp.name).replace(folder / "History")
        return JSONResponse({"saved": f"laptop:{label}", "kind": kind, "pages": count})
    target.write_bytes(data)
    return JSONResponse({"saved": f"laptop:{label}", "kind": kind, "pages": count})

def _json(data) -> str:
    return json.dumps(data, default=lambda o: sorted(o) if isinstance(o, set) else str(o))


async def _run(name: str, make, record: bool = True) -> dict:
    """One source, timed, as a panel event. Sources failing repeatedly are skipped for a while
    (health.py), the same as in the tools."""
    wait = health.skipped(name)
    if wait:
        return {"type": "source", "name": name, "status": "skipped",
                "error": f"failing repeatedly; retried in {int(wait // 60) + 1} min", "results": []}
    start = time.monotonic()
    try:
        results = await asyncio.wait_for(make(), SOURCE_TIMEOUT)
    except Exception as e:  # noqa: BLE001 - shown in the source's panel
        if record:
            health.record(name, False)
        error = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
        return {"type": "source", "name": name, "status": "error", "error": error[:300], "results": [],
                "ms": int((time.monotonic() - start) * 1000)}
    if record:
        health.record(name, True)
    return {"type": "source", "name": name, "status": "ok" if results else "empty", "results": results,
            "ms": int((time.monotonic() - start) * 1000)}


MERGE_EVERY = 0.4  # seconds between two merged lists while sources are still answering


def _media_merged(query: str, category: str, lists: list, platform: str, runtime: int | None) -> dict:
    """The media tool's own merge: quality grades, fake/cinema warnings, fuzzy dedupe, best first."""
    catalog, found, _ = media._merge(lists, runtime)
    catalog, found = media.finish(catalog, found, query, category, platform)  # the same finishing as media_search
    return {"type": "merged", "catalog": catalog, "results": found, "retries": []}


async def _google_news(query: str, recency: str, limit: int) -> list[dict]:
    items = await datasets.google_news(query, recency, limit)
    await datasets.resolve_google_news(items)  # as news_search: the article's own URL, not Google's redirect
    return items


_server = None  # the server module, set by register(): the page calls the same tool functions agents do


async def _tool(body: dict) -> str:
    """The text tabs (Live, Social, the News coverage trend), answered by the server's own tools."""
    query, what = str(body.get("query", "")).strip(), body.get("tool")
    if not query:
        raise ValueError("empty query")
    limit = int(body.get("limit") or 10)
    if what == "live":
        return await _server.live_data(kind=body.get("kind"), query=query)
    if what == "social":
        return await _server.social_fetch(target=query, num_results=max(1, min(limit, 100)),
                                          sort=body.get("sort") or "hot")
    if what == "trends":
        return await _server.news_search(query=query, recency=body.get("recency") or "week", trends=True,
                                         num_results=max(1, min(limit, 20)))
    raise ValueError(f"unknown tool {what!r}")


def register(mcp, env: dict, fetch_page, media_download, book_download, server=None) -> None:
    global _server
    _server = server
    searxng_url = env.get("SEARXNG_URL", "").rstrip("/")

    async def searxng(query: str, category: str, engines: list[str], params: dict) -> list[dict]:
        """One SearXNG request, split into a panel per engine (a result several engines found
        appears in each of their panels), plus a panel for each engine that failed and why."""
        q = {"q": query, "format": "json", **params}
        q.update({"engines": ",".join(engines)} if engines else {"categories": category})
        try:
            async with httpx.AsyncClient(timeout=30) as c:
                data = (await c.get(f"{searxng_url}/search", params=q)).raise_for_status().json()
        except Exception as e:  # noqa: BLE001
            return [{"type": "source", "name": "searxng", "status": "error", "results": [],
                     "error": f"SearXNG at {searxng_url or '(SEARXNG_URL not set)'}: {e}"[:300]}]
        panels: dict[str, list] = {e: [] for e in engines}
        rows = await providers._resolve_brave(  # Brave's cloaked /go/v1/ links get their real addresses
            [{**x, "title": x.get("title", ""), "url": x.get("url", "")} for x in data.get("results", [])], 20)
        for rank, x in enumerate(rows):
            r = {"title": x.get("title", ""), "url": x.get("url", ""), "snippet": (x.get("content") or "")[:400],
                 "date": (x.get("publishedDate") or "")[:10], "rank": rank, "engines": x.get("engines", []),
                 "thumbnail": x.get("thumbnail_src") or x.get("thumbnail") or "", "img_src": x.get("img_src", ""),
                 "magnet": x.get("magnetlink", ""), "seeders": int(x.get("seed") or 0) or None,
                 "size": x.get("filesize", ""), "authors": x.get("authors") or [], "doi": x.get("doi", ""),
                 "pdf": x.get("pdf_url", ""), "venue": x.get("journal", "")}
            for e in r["engines"] or [x.get("engine", "searxng")]:
                panels.setdefault(e, []).append(r)
        down = {e: why for e, why in data.get("unresponsive_engines", [])}
        # SearXNG doesn't time engines separately, so these panels carry no ms; the page shows the total
        events = [{"type": "source", "name": e, "status": "ok" if rs else "empty", "results": rs}
                  for e, rs in panels.items() if e not in down or rs]
        events += [{"type": "source", "name": e, "status": "error", "error": why, "results": []}
                   for e, why in down.items() if not panels.get(e)]
        return events

    async def stream(request: Request):
        p = request.query_params
        query, tab, limit = p.get("q", "").strip(), p.get("tab", "web"), min(int(p.get("limit") or 10), 50)
        category, chosen = p.get("category", ""), [s for s in p.get("sources", "").split(",") if s]
        params = {k: p[k] for k in ("time_range", "language", "safesearch", "pageno") if p.get(k)}
        platform = p.get("platform", "") if p.get("platform", "") in media.PLATFORMS else ""

        jobs: list = []  # coroutines each returning one panel event, or a list of them
        extra = {f.__name__: f for f in papers.EXTRA_SOURCES} if tab == "papers" else {}
        if tab in ("web", "papers"):
            engines = [s for s in chosen if s not in extra]
            if engines or not chosen:  # nothing chosen = the category's default engines
                jobs.append(searxng(query, "science" if tab == "papers" else category or "general", engines, params))
        if tab == "news":
            recency = p.get("recency") if p.get("recency") in RECENCY_DAYS else "week"
            since = str(date.today() - timedelta(days=RECENCY_DAYS[recency]))
            engines = [s for s in chosen if s != "google_news"]

            async def news_engines() -> list[dict]:
                # as news_search: SearXNG drops dated news engines when time_range is set, so ask
                # unfiltered and keep the articles dated inside the window
                events = await searxng(query, "news", engines, {})
                for ev in events:
                    ev["results"] = [r for r in ev["results"] if r["date"] >= since]
                    if ev["status"] == "ok" and not ev["results"]:
                        ev["status"] = "empty"
                return events
            if engines or not chosen:
                jobs.append(news_engines())
            if not chosen or "google_news" in chosen:
                jobs.append(_run("google_news", lambda: _google_news(query, recency, limit)))
        if tab == "papers":
            names = [s for s in chosen if s in extra] if chosen else list(extra)
            jobs += [_run(n, lambda f=extra[n]: f(query, limit, 20)) for n in names]
        if tab == "knowledge":
            names = [s for s in chosen if s in knowledge.SOURCES] or knowledge.DEFAULT
            jobs += [_run(n, lambda n=n: knowledge.SOURCES[n](query, limit)) for n in names]
        wanted = media.download_category(query) if tab in ("web", "media") else ""
        async def downloads(kind: str) -> dict:  # the media sources for what the query asks for, above the web results
            try:
                catalog, found, _ = await media.search(query, kind, 5)
            except Exception as e:  # noqa: BLE001 - the web results still stand
                return {"type": "downloads", "category": kind, "catalog": [], "results": [], "error": str(e)[:160]}
            return {"type": "downloads", "category": kind, "catalog": catalog[:3], "results": found[:8], "total": len(found)}
        if tab == "web" and wanted not in ("", "all"):
            jobs.append(downloads(wanted))
        media_fns = []
        if tab == "media":
            category = category if category in media.SOURCES else "all"
            every = {f.__name__ for f in media.SOURCES["all"]}  # the page sends every name when none was picked
            if category == "all" and wanted not in ("", "all") and (not chosen or set(chosen) >= every):
                category = wanted  # "... epub" under Everything: the book sources, not all 51
            if media.about_minors(query, category in ("adult", "hentai")):
                return JSONResponse({"error": "this search looks for sexual content involving minors; it is refused"}, status_code=400)
            subs.LANGUAGE.set(params.get("language") or "en")
            media_fns = [f for f in media.SOURCES[category] if not chosen or f.__name__ in chosen]
            # media._cached records health and caches each source's results for the tools too
            def ask(fns: list) -> list:
                n = limit if p.get("limit") else 0  # the page names a number only when the person typed one
                return [_run(f.__name__, lambda f=f: media._cached(f, query, n, category, platform), record=False) for f in fns]
            jobs += ask(media_fns)

        async def events():
            yield _json({"type": "start", "query": query, **({"category": category} if tab == "media" else {})}) + "\n"
            if tab == "web" and wanted:
                yield _json({"type": "hint", "tab": "media", "category": wanted, "query": query}) + "\n"
            lists, urls, merged_at, news = [], [], 0.0, False
            runtime = asyncio.ensure_future(movies.runtime_min(query, category) if media_fns and category in ("movies", "tv")
                                            else asyncio.sleep(0))
            pending, merged = {asyncio.ensure_future(j) for j in jobs}, None
            more = media.MORE_SOURCES.get(category, []) if media_fns and len(media_fns) == len(media.SOURCES[category]) else []
            while pending:
                finished, pending = await asyncio.wait(pending, timeout=MERGE_EVERY if news else None, return_when=asyncio.FIRST_COMPLETED)
                for out in (t.result() for t in finished):
                    for ev in out if isinstance(out, list) else [out]:
                        if ev.get("type") == "source":  # each engine's top five: what the query is mostly about
                            urls.extend(r.get("url", "") for r in (ev.get("results") or [])[:5])
                        if media_fns and ev.get("status") == "ok":
                            lists.append((ev["name"] in media.CATALOGS, ev["results"]))
                            news = True
                        yield _json(ev) + "\n"
                if news and time.monotonic() - merged_at >= MERGE_EVERY or media_fns and not pending:
                    merged = _media_merged(query, category, lists, platform, await runtime if not pending else runtime.result() if runtime.done() else None)
                    merged_at, news = time.monotonic(), False
                    if pending:
                        yield _json(merged) + "\n"
                    elif more and not merged["results"]:  # nothing: the regional and hard-to-reach sites, as media_search does
                        pending, more = {asyncio.ensure_future(j) for j in ask(more)}, []
            if merged:
                if category in ("movies", "tv") and not merged["results"]:  # offered as buttons
                    merged["retries"] = [{"why": why, "query": q} for why, q in await media._retry_queries(query, category)]
                yield _json(merged) + "\n"
            if tab == "web" and not wanted:  # no format word: what the result sites are (Goodreads = a book, ...)
                kind = media.category_from_urls(urls, need=3) or ("torrents" if category == "files" else "")
                if kind:
                    yield _json({"type": "hint", "tab": "media", "category": kind, "query": query}) + "\n"
                    yield _json(await downloads(kind)) + "\n"
            yield _json({"type": "done"}) + "\n"

        if not query:
            return JSONResponse({"error": "empty query"}, status_code=400)
        return StreamingResponse(events(), media_type="application/x-ndjson")

    @mcp.custom_route("/", methods=["GET"], include_in_schema=False)
    async def page(request: Request) -> Response:
        if not _allowed(request, api=False):
            return Response("Open this page as http://127.0.0.1 or http://localhost.", status_code=403)
        return FileResponse(PAGE)

    @mcp.custom_route("/signin", methods=["GET"], include_in_schema=False)
    async def signin_page(request: Request) -> Response:
        if not _allowed(request, api=False):
            return Response("Open this page with your token: /signin?token=...", status_code=403)
        return FileResponse(PAGE.with_name("signin.html"))

    @mcp.custom_route("/ui/api/{action}", methods=["GET", "POST"], include_in_schema=False)
    async def api(request: Request) -> Response:
        if not _allowed(request, api=True):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        action = request.path_params["action"]
        if action == "search":
            return await stream(request)
        if action == "sources":
            return JSONResponse(await _sources())
        if action == "jobs":
            return JSONResponse(sorted(_jobs.values(), key=lambda j: -j["id"]))
        if action == "approvals":  # consequential browser actions waiting for a yes/no (servers have no dialog)
            if request.method == "POST":
                body = await request.json()
                return JSONResponse({"ok": hostenv.answer(str(body.get("id", "")), bool(body.get("allow")))})
            return JSONResponse(hostenv.pending())
        if action == "door":  # what the agents' tabs want to send, for whoever answers in the person's name (door.py); ?wait=SECONDS holds the line
            import door
            import profiles

            if (shut := door.DOORS.get(profiles.current())) is None:
                return JSONResponse({"up": False, "questions": [], "news": []})
            if request.method == "POST":
                body = await request.json()
                return JSONResponse({"ok": shut.answer(str(body.get("id", "")), body.get("allow") is True, str(body.get("why") or ""), bool(body.get("final")), bool(body.get("watch")))})
            until = time.time() + min(float(request.query_params.get("wait") or 0), 25)
            while not (found := shut.asked())["questions"] and not found["news"] and time.time() < until:
                await asyncio.sleep(0.05)
            return JSONResponse({"up": shut.up, **found})
        if action == "driving":  # who has this profile's browser now: the agent or the person
            import signin
            return JSONResponse(signin.driving())
        if action == "signin":  # the sign-in page: this profile's own Chrome, as pictures, with clicks and typing
            import signin
            try:
                if request.method == "POST":
                    return JSONResponse(await signin.act(await request.json()))
                jpeg, info = await signin.frame()
                return Response(jpeg, media_type="image/jpeg",
                                headers={"x-info": json.dumps(info, ensure_ascii=True), "cache-control": "no-store"})
            except Exception as e:  # noqa: BLE001 - shown on the page
                return JSONResponse({"error": f"{type(e).__name__}: {str(e)[:200]}"}, status_code=502)
        if action == "history" and request.method == "POST":  # ws history push: the caller's own Chrome history
            return await _history_push(request)
        if action == "files":  # the caller's own files on this server: a resume to upload in, downloads to take out
            return await _files(request)
        if action == "busy":  # deploy/restart.sh waits until this says idle, so a restart never cuts work off
            calls = {k: v for k, v in getattr(_server, "IN_FLIGHT", {}).items() if k not in ("server_status",)}
            downloads = [j["label"] for j in _jobs.values() if j["status"] == "running"]
            runs = list(_agent_stops)
            return JSONResponse({"busy": bool(calls or downloads or runs), "agent_runs": runs,
                                 "downloads": downloads, "tool_calls": calls})
        if action == "accounts" and request.method == "GET":
            q = request.query_params
            return JSONResponse(await accounts.status(q.get("group", ""), refresh=q.get("refresh") == "1",
                                                      deep=q.get("deep") == "1"))
        if request.method != "POST":
            return JSONResponse({"error": f"unknown action {action}"}, status_code=404)
        body = await request.json()
        if action == "accounts":
            op, source = body.get("op"), body.get("source", "")
            try:
                if op == "set_key":  # the value comes from a password input and is never echoed back
                    return JSONResponse(accounts.set_key(body["env"], body["value"]))
                if op == "connect":
                    return JSONResponse(await accounts.begin_connect(source))
                if op == "test":
                    return JSONResponse(await accounts.test(source))
            except (ValueError, KeyError) as e:
                return JSONResponse({"error": str(e)}, status_code=400)
            return JSONResponse({"error": f"unknown op {op}"}, status_code=400)
        if action == "read":
            try:
                text = await fetch_page(url=body["url"], max_chars=int(body.get("max_chars") or 60000),
                                        query=body.get("query", ""))
            except Exception as e:  # noqa: BLE001
                return JSONResponse({"error": str(e)}, status_code=502)
            return JSONResponse({"text": text})
        if action == "tool":
            start = time.monotonic()
            try:
                text = await asyncio.wait_for(_tool(body), SOURCE_TIMEOUT)
            except Exception as e:  # noqa: BLE001 - shown on the page
                error = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
                return JSONResponse({"error": error[:600]}, status_code=502)
            return JSONResponse({"text": text, "ms": int((time.monotonic() - start) * 1000)})
        if action == "download":
            return JSONResponse(start_download(body, media_download, book_download))
        if action == "cancel":
            task = _job_tasks.get(int(body.get("id") or 0))
            if task:
                task.cancel()
            return JSONResponse({"cancelled": bool(task)})
        return JSONResponse({"error": f"unknown action {action}"}, status_code=404)

    @mcp.custom_route("/ui/api/agent/{op}", methods=["GET", "POST"], include_in_schema=False)
    async def agent_api(request: Request) -> Response:
        """The Agent tab: config + presets, a streamed run (NDJSON), stop, run history, replay of one run."""
        if not _allowed(request, api=True):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        op = request.path_params["op"]
        import profiles

        person = profiles.current()  # _allowed set it from the request's token
        runs_dir = agent.DEFAULTS["runs_dir"] if profiles.is_owner(person) else str(profiles.state_dir(person) / "agent-runs")
        if op == "config":  # in a thread: listing the plans' models is a few HTTP calls the first time
            return JSONResponse(await asyncio.to_thread(agent.panel_config))
        if op == "runs":
            return JSONResponse(agent.history(runs_dir))
        if op == "replay":
            events = agent.replay(request.query_params.get("id", ""), runs_dir)
            return JSONResponse(events) if events else JSONResponse({"error": "no such run"}, status_code=404)
        if request.method != "POST":
            return JSONResponse({"error": f"unknown action {op}"}, status_code=404)
        body = await request.json()
        if op == "stop":
            stop = _agent_stops.get(body.get("run_id", ""))
            if stop:
                stop.set()
            return JSONResponse({"stopped": bool(stop)})
        retry = str(body.get("retry") or "")
        if op == "run" and retry:  # the same question again, from the same point: the old answer is deleted
            if retry in _agent_stops:
                return JSONResponse({"error": "that run is still going: stop it first"}, status_code=400)
            try:
                body = {**body, **agent.retry_of(retry, runs_dir)}
            except ValueError as e:
                return JSONResponse({"error": str(e)}, status_code=400)
        if op != "run" or not str(body.get("question", "")).strip():
            return JSONResponse({"error": "send a question to run"}, status_code=400)
        cfg = agent.load_config(None, **agent.panel_overrides(body.get("config") or {}),
                                server_url=f"{request.url.scheme}://{request.url.netloc}")
        if not profiles.is_owner(person):  # someone else's run: their access only, ws commands only, their history
            cfg = {**cfg, "token": profiles.run_token(person), "shell": "ws", "runs_dir": runs_dir}

        async def events():
            stop = asyncio.Event()
            run_id = ""
            try:
                async for ev in agent.run(str(body["question"]).strip(), cfg, stop, str(body.get("parent") or "")):
                    if ev["type"] == "start":
                        run_id = ev["run_id"]
                        _agent_stops[run_id] = stop
                        if retry:  # only once the new run has started, so a failed retry keeps the old answer
                            agent.forget(retry, runs_dir)
                    yield _json(ev) + "\n"
            finally:
                stop.set()  # the page went away: stop the model call
                _agent_stops.pop(run_id, None)
        return StreamingResponse(events(), media_type="application/x-ndjson")

    async def _sources() -> dict:
        engines: dict[str, list] = {}
        try:
            async with httpx.AsyncClient(timeout=10) as c:
                cfg = (await c.get(f"{searxng_url}/config")).json()
            for e in cfg.get("engines", []):
                if e.get("enabled"):
                    for cat in e.get("categories", []):
                        if cat in SEARXNG_CATEGORIES:
                            engines.setdefault(cat, []).append(e["name"])
        except Exception:  # noqa: BLE001, S110 - the page still works for the non-SearXNG tabs
            pass
        names = {f.__name__ for f in media.EVERY} | set(knowledge.SOURCES) \
            | {f.__name__ for f in papers.EXTRA_SOURCES}
        return {"searxng": engines, "papers": [f.__name__ for f in papers.EXTRA_SOURCES],
                "news": [*engines.get("news", []), "google_news"], "live": LIVE_KINDS,
                "social": sorted({*social._HOSTS.values(), "reddit", "mastodon", "tumblr"}),
                "knowledge": {"all": list(knowledge.SOURCES), "default": knowledge.DEFAULT},
                "media": {cat: [f.__name__ for f in fns] for cat, fns in media.SOURCES.items()},
                "catalogs": sorted(media.CATALOGS), "trackers": torrent.TRACKERS,
                "skipped": {n: int(health.skipped(n)) for n in names if health.skipped(n)}}


def start_download(body: dict, media_download, book_download) -> dict:
    """Downloads run in the background; the page polls /ui/api/jobs for progress. The download tools use these
    jobs too, so an agent's downloads show on the page. A running job for the same md5/url is reused."""
    # mp3 and mp4 of one video differ, and so do two files of one torrent
    key = body.get("md5") or f"{body.get('url')}|{body.get('format') or 'mp4'}|{body.get('files') or ''}"
    running = next((j for j in _jobs.values() if j["status"] == "running" and j.get("key") == key), None)
    if running:
        return running
    job = {"id": next(_job_ids), "key": key, "label": body.get("label") or body.get("md5") or body.get("url"),
           "folder": body.get("save_dir") or ("~/Downloads/books" if body.get("md5") else "~/Downloads/media"),
           "status": "running", "progress": "", "fraction": None, "result": "", "started": time.time()}
    _jobs[job["id"]] = job
    trim(_jobs, 50)

    class Progress:  # stands in for the MCP Context: the tools report progress through it
        async def report_progress(self, done, total, message):
            job["progress"] = message
            # the tools report "name: 38/120 MB" or "45.2%"; turn either into a fraction for the page's bar
            part = re.search(r"(\d+(?:\.\d+)?)/(\d+(?:\.\d+)?) [KMG]B", message or "")
            pct = re.search(r"(\d+(?:\.\d+)?)%", message or "")
            if total:
                job["fraction"] = done / total
            elif part and float(part.group(2)):
                job["fraction"] = min(1.0, float(part.group(1)) / float(part.group(2)))
            elif pct:
                job["fraction"] = float(pct.group(1)) / 100

    async def work():
        try:
            if body.get("md5"):
                job["result"] = await book_download(md5=body["md5"], save_dir=job["folder"])
            else:
                job["result"] = await media_download(
                    url=body["url"], format=body.get("format") or "mp4", max_height=int(body.get("max_height") or 1080),
                    save_dir=job["folder"], playlist=bool(body.get("playlist")), subtitles=bool(body.get("subtitles")),
                    language=body.get("language") or "en", files=body.get("files") or "", ctx=Progress())
            job["status"] = "done"
        except asyncio.CancelledError:
            job["status"], job["result"] = "cancelled", "Cancelled. A partial file may be left in the folder."
        except Exception as e:  # noqa: BLE001
            job["status"], job["result"] = "failed", str(e)

    task = asyncio.ensure_future(work())
    _job_tasks[job["id"]] = task
    task.add_done_callback(lambda _: _job_tasks.pop(job["id"], None))
    return job
