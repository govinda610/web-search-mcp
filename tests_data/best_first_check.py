"""Offline checks of how media results are ranked, when a search stops waiting, the page's growing list, and debrid.py."""
import asyncio
import functools
import json
import os
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import httpx

import debrid
import media
import media_rank
import torrent
import ui

H = [c * 40 for c in "abcdef"]


def _row(title: str, seeders: int = 5, n: int = 0, **more) -> dict:
    return {"source": "x", "title": title, "url": "https://x.example", "size": "", "seeders": seeders, "hash": H[n],
            "magnet": f"magnet:?xt=urn:btih:{H[n]}", **more}


def _source(name: str, rows: list, seconds: float = 0):
    async def fn(query, limit, category=""):
        await asyncio.sleep(seconds)
        return rows
    fn.__name__ = name
    return fn


def words():
    """a title matches its query however the episode, accents, numerals and joined words are written"""
    def missing(query, title):
        return media_rank.missing_words(media_rank.title_words(query), title)
    for query, title in (("some show s05e14", "Some.Show.5x14.720p"), ("some show season 5 episode 14", "Some Show S05E14"),
                         ("prime time", "Primetime 2020"), ("primetime", "Prime.Time.2020"), ("film part two", "Film Part II"),
                         ("amelie", "Amélie"), ("schindlers list", "Schindler's List"), ("हिंदी किताब", "हिंदी की किताब"),
                         ("進撃の巨人", "[G] 進撃の巨人 01"), ("some show s01e05", "[Group] Some Show - 05 (1080p)"),
                         ("some show s02e05", "[Group] Some Show S2 - 05 (1080p)")):
        assert missing(query, title) == 0, (query, title)
    assert missing("some show s02e05", "[Group] Some Show - 05") == 1 and missing("some show s05e14", "Some Show S05E15") == 1


def order():
    """every word first, then the exact title, then no warning, then seeders; picture quality only breaks ties"""
    rows = [_row("Alien Romulus 2024 2160p BluRay REMUX", 9000), _row("Alien.1979.1080p.WEB-DL", 40), _row("Alien 1979 2160p BluRay", 3),
            _row("Something Else 1080p", 99999), _row("Alien 1979 1080p HDTS", 500, is_cam=True),
            _row("Alien 1979 720p", 800, warnings=["too small"])]
    assert [r["seeders"] for r in media_rank.best_first(rows, "alien", "movies")] == [40, 3, 800, 500, 9000, 99999]
    store, torrents = {"source": "homebrew", "title": "Player", "url": "https://s.example"}, _row("Player 3.0", 50, warnings=["unverified"])
    assert media_rank.best_first([torrents, store], "player", "software")[0] is store  # software: a store's copy before an unverified torrent
    assert media_rank.best_first([store, torrents], "player", "games")[0] is torrents
    shows = [{"source": "k", "title": t, "url": "u"} for t in ("After Hours", "The Some Show")]
    assert media.finish(shows, [], "the some show s02e01", "tv")[0][0]["title"] == "The Some Show"
    books = [_row("Cooking by Ann Other", 300), {"source": "l", "title": "Some Book", "info": "Ann Author", "md5": "1" * 32, "url": "u"}]
    assert media_rank.best_first(books, "some book ann author", "books")[0]["title"] == "Some Book"  # the author is in info
    books.append(_row("Some Book by Ann Author EPUB", 300, 1))
    assert "md5" in media_rank.best_first(books, "some book", "books")[0]  # the library's file before a torrent
    shown = media.format_results([], media_rank.best_first(books, "some book ann author", "books"), [], 5)
    assert shown.index("[l] Some Book") < shown.index("Some Book by") < shown.index("Cooking"), shown


def one_row_per_file():
    """a file on several sites is one row with the best seeder count and every site's name; the cached rows stay as they were"""
    first, second = _row("Film 2024 1080p", 3), _row("Film (2024) [1080p]", 70, source="y")
    for _ in range(2):  # the second time reads the same cached rows
        found = media.finish([], media._merge([(False, [first]), (False, [second])], None)[1], "film", "movies")[1]
        assert len(found) == 1 and found[0]["seeders"] == 70 and found[0]["info"] == "also on y", found
    assert first["seeders"] == 3 and "tier" not in first
    tail = "1080p Web-Dl Hevc Dd5 1 Esub Somegroup"
    names = [f"Some Film {x} {tail}" for x in ("3", "2", "Telugu", "Malayalam", "Malayalam")] + [f"Some Film Malayalam {tail} Tgx"]
    assert len(media_rank.dedupe_similar([_row(t, 5, n, resolution="1080p") for n, t in enumerate(names)])) == 4


async def stops_when_enough():
    """a search ends early once it has enough live matches, waits when it doesn't, and always waits for named sites and books"""
    good = [_row(f"Some Film {n} 1080p", 5, n) for n in range(3)]
    old = dict(media.SOURCES), dict(media.QUICK), set(media.TORRENT_SITES)
    try:
        media.QUICK.update(games=0.1)
        for rows, category, only, waits in ((good, "games", None, False), ([_row("Other", 9)], "games", None, True),
                                            ([dict(r, seeders=0) for r in good], "games", None, True),
                                            (good, "games", ["t_fast", "t_slow"], True), (good, "books", None, True)):
            media._cache.clear()
            media.SOURCES[category] = [_source("t_fast", rows), _source("t_slow", [_row("Some Film slow", 1, 5)], 0.6)]
            media.EVERY[:] = [*media.SOURCES[category], *(f for f in media.EVERY if not f.__name__.startswith("t_"))]
            start = time.monotonic()
            notes = (await media.search("some film", category, 3, only))[2]
            took = time.monotonic() - start
            assert (took > 0.5) == waits and ("left out" in notes[1]) != waits, (category, only, took, notes)
            await asyncio.sleep(0.6)
        popular = _source("t_popular", [_row("Blockbuster", 9999), _row("Some Film", 1, 1)])
        media.TORRENT_SITES.add(popular)
        assert [r["title"] for r in await media._cached(popular, "some film", 5, "games")] == ["Some Film"]  # what shares no word is dropped
    finally:
        media.SOURCES.update(old[0])
        media.QUICK.clear()
        media.QUICK.update(old[1])
        media.TORRENT_SITES.clear()
        media.TORRENT_SITES.update(old[2])
        media.EVERY[:] = [f for f in media.EVERY if not f.__name__.startswith("t_")]
        media._cache.clear()


async def page_grows():
    """the page gets a merged list while slow sites are still answering, and the regional sites when nothing was found"""
    routes = {}
    mcp = SimpleNamespace(custom_route=lambda path, **kw: lambda fn: routes.setdefault(path, fn))
    ui.register(mcp, {}, None, None, None)
    old = media.SOURCES["torrents"], media.MORE_SOURCES["torrents"], ui._allowed
    ui._allowed = lambda request, api: True

    async def events() -> list[dict]:
        media._cache.clear()
        request = SimpleNamespace(query_params={"q": "some film", "tab": "media", "category": "torrents"}, path_params={"action": "search"}, method="GET")
        return [json.loads(x) async for x in (await routes["/ui/api/{action}"](request)).body_iterator]
    try:
        media.SOURCES["torrents"] = [_source("t_fast", [_row("Some Film 1", 2)]), _source("t_slow", [_row("Some Film 2", 8, 1)], 0.9)]
        got = [(e["type"], len(e.get("results", []))) for e in await events()]
        assert got == [("start", 0), ("source", 1), ("merged", 1), ("source", 1), ("merged", 2), ("done", 0)], got
        media.SOURCES["torrents"], media.MORE_SOURCES["torrents"] = [_source("t_none", [])], [_source("t_more", [_row("Some Film")])]
        got = [(e["type"], len(e.get("results", []))) for e in await events()]
        assert got == [("start", 0), ("source", 0), ("source", 1), ("merged", 1), ("done", 0)], got
    finally:
        media.SOURCES["torrents"], media.MORE_SOURCES["torrents"], ui._allowed = old
        media._cache.clear()


def _service(name: str, asked: list):
    """A made-up debrid server: not ready at the first question, ready at the second."""
    def answer(request: httpx.Request) -> httpx.Response:
        path, body = request.url.path, request.content.decode()
        asked.append((request.method, path, body))
        assert request.headers["authorization"] == "Bearer KEY123"
        again = sum(1 for _, p, _ in asked if p == path) > 1
        tb = {"success": True, "data": {"download_present": again, "progress": 0.5, "files": [
            {"id": 7, "name": "Show/e1.mkv", "size": 5}, {"id": 8, "name": "Show/../e2.mkv", "size": 6}]}}
        rd = {"status": "waiting_files_selection" if not any("selectFiles" in p for _, p, _ in asked) else "downloaded", "links": ["https://h.example/2"],
              "files": [{"id": 1, "path": "/Show/e1.mkv", "bytes": 5, "selected": 0}, {"id": 2, "path": "/Show/e2.mkv", "bytes": 6, "selected": 1}]}
        ad = {"/v4/magnet/upload": {"magnets": [{"id": 3, "ready": False}]}, "/v4.1/magnet/status": {"magnets": {"statusCode": 4 if again else 1}},
              "/v4/magnet/files": {"magnets": [{"files": [{"n": "Show", "e": [{"n": "e1.mkv", "s": 5, "l": "https://h.example/1"}, {"n": "e2.mkv", "s": 6, "l": "https://h.example/2"}]}]}]},
              "/v4/link/unlock": {"link": "https://cdn.example/e2"}}
        pm = {"/api/transfer/directdl": {"status": "success", "content": [{"path": f"Show/e{n}.mkv", "size": 4 + n, "link": f"https://cdn.example/e{n}"} for n in (1, 2)]}
              if again else {"status": "error"}, "/api/transfer/create": {"status": "success", "id": "t"},
              "/api/transfer/list": {"transfers": [{"id": "t", "status": "finished" if again else "running", "progress": 0.2}]}}
        oc = {"/api/cloud": {"requestId": "r1"}, "/api/cloud/history": [{"requestId": "r1", "status": "downloaded" if again else "created"}],
              "/api/cloud/explore/r1": [f"https://s.example/cloud/download/r1/Show/e{n}.mkv" for n in (1, 2)]}
        data = {"torbox": {"/v1/api/torrents/createtorrent": {"success": True, "data": {"torrent_id": 9}}, "/v1/api/torrents/mylist": tb,
                           "/v1/api/torrents/requestdl": {"success": True, "data": "https://cdn.example/e2"}},
                "realdebrid": {"/rest/1.0/torrents/addMagnet": {"id": "N"}, "/rest/1.0/torrents/info/N": rd, "/rest/1.0/torrents/selectFiles/N": {},
                               "/rest/1.0/torrents/delete/N": {}, "/rest/1.0/unrestrict/link": {"download": "https://cdn.example/e2"}},
                "alldebrid": {p: {"status": "success", "data": d} for p, d in ad.items()}, "premiumize": pm, "offcloud": oc}[name][path]
        return httpx.Response(200, json=data)
    return httpx.MockTransport(answer)


async def debrid_services():
    """each debrid service lists a torrent and saves the chosen file under its own name inside the folder; its key stays out of errors"""
    magnet, old_env = f"magnet:?xt=urn:btih:{H[0]}", {k: os.environ.pop(k, None) for k in debrid.SERVICES}
    old = debrid.httpx, debrid.direct.save, debrid.PAUSE
    links = []

    async def save(link, folder, on_progress=None):
        links.append(link)
        (folder / "server-name").write_bytes(b"123456")
        return "file", folder / "server-name"
    try:
        assert debrid.service() == (None, "")
        debrid.direct.save, debrid.PAUSE = save, 0
        for env, fn in debrid.SERVICES.items():
            os.environ[env] = "KEY123"
            asked = []
            debrid.httpx = SimpleNamespace(AsyncClient=functools.partial(httpx.AsyncClient, transport=_service(fn.__name__, asked)))
            with tempfile.TemporaryDirectory() as tmp:
                assert "2. Show/" in (listed := await debrid.download(magnet, Path(tmp), None, "list")) and not links, (fn.__name__, listed)
                asked.clear()
                await debrid.download(magnet, Path(tmp), None, "e2")
                files = [f.relative_to(tmp).as_posix() for f in Path(tmp).rglob("*") if f.is_file()]
                assert files == ["Show/e2.mkv"] and len(links) == 1 and "e2" in links.pop(), (fn.__name__, files, links)
            if fn is debrid.realdebrid:
                assert any("selectFiles" in p and b == "files=2" for _, p, b in asked), asked  # only the chosen file is fetched
            debrid.httpx = SimpleNamespace(AsyncClient=functools.partial(httpx.AsyncClient, transport=httpx.MockTransport(
                lambda r: httpx.Response(401, json={"message": "bad key KEY123"}))))
            try:
                await debrid.download(magnet, Path("/nonexistent"))
                raise AssertionError("no error")
            except RuntimeError as e:
                assert fn.__name__ in str(e) and "KEY123" not in str(e) and "plan paid" in str(e), e
            del os.environ[env]
    finally:
        debrid.httpx, debrid.direct.save, debrid.PAUSE = old
        os.environ.update({k: v for k, v in old_env.items() if v is not None})


def torrent_file_to_magnet():
    """a .torrent file's magnet carries the hash of its own info part"""
    with tempfile.TemporaryDirectory() as tmp:
        info = b"d6:lengthi5e4:name1:x12:piece lengthi16384e6:pieces0:e"
        (path := Path(tmp) / "x.torrent").write_bytes(b"d8:announce3:udp4:info" + info + b"e")
        import hashlib
        assert torrent.magnet_of(path) == f"magnet:?xt=urn:btih:{hashlib.sha1(info).hexdigest()}"


CHECKS = [words, order, one_row_per_file, stops_when_enough, page_grows, debrid_services, torrent_file_to_magnet]
