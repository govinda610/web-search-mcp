"""Search books, comics, manga, anime, movies, TV and games across many sources at once.

Each source is one small async function: query -> list of results. They use the site's
lightest endpoint (JSON API, RSS, or its search page), never its ad-laden detail pages.
Every result is a dict with: source, title, url, and when known size, seeders, year,
info (author/format/quality), magnet, md5.

Politeness: one request per source per search, at most one request per second per host,
and results are cached for an hour. Sites your ISP blocks are retried through Tor
(TOR_PROXY, default socks5h://127.0.0.1:9050) and remembered as Tor-only for the session.
"""
import asyncio
import re
import time

import health
import movies
import quality
import subtitles as subs
import torrent_sites as ts
from media_dl import _md5_names
from media_rank import (
    _availability_rank,
    about_minors,
    apply_filters,
    dedupe_similar,
    flag_subscription_builds,
    on_topic,
    phrase_first,
    search_terms,
)
from media_sources import (
    CACHE_TTL,
    PLATFORM,
    _size_bytes,
    an1,
    anilibria,
    anilist,
    animetosho,
    annas_archive,
    apkmirror,
    archive_org,
    audiobookbay,
    chocolatey,
    eztv,
    fdroid,
    fitgirl,
    fiveplay,
    flathub,
    getcomics,
    goodreads,
    googleplay,
    gutenberg,
    homebrew,
    imdb,
    itunes,
    jackett,
    kisskh,
    knaben,
    kuryana,
    libgen,
    limetorrents,
    mangadex,
    mangaupdates,
    nyaa,
    onlinefix,
    openlibrary,
    piratebay,
    prowlarr,
    snapcraft,
    steam,
    subsplease,
    sukebei,
    torlink,
    torlock,
    torrentgalaxy,
    torrentio,
    torrents_csv,
    tvmaze,
    weebcentral,
    winget,
    x1337,
    xatab,
    yts,
    zlibrary,
)
from store import trim

_cache: dict[tuple, tuple[float, list]] = {}


CATALOGS = {"anilist", "mangadex", "mangaupdates", "tvmaze", "kuryana", "itunes", "imdb", "goodreads", "steam"}
SOURCES = {
    "books": [goodreads, libgen, annas_archive, zlibrary, openlibrary, gutenberg, knaben, x1337, ts.therarbg],
    "comics": [libgen, getcomics, annas_archive, zlibrary],
    "manga": [anilist, mangaupdates, mangadex, weebcentral, zlibrary, annas_archive, nyaa, libgen],
    "anime": [anilist, subsplease, animetosho, nyaa, knaben, torlink, torrentgalaxy, torlock, anilibria,
              ts.nekobt, ts.anirena, ts.tokyotoshokan, ts.therarbg],
    "movies": [imdb, yts, knaben, piratebay, torrents_csv, limetorrents, x1337, torrentio, prowlarr, jackett, torlink,
               torrentgalaxy, torlock, ts.therarbg, ts.rutor],
    "tv": [imdb, tvmaze, kuryana, eztv, kisskh, knaben, piratebay, torrents_csv, limetorrents, x1337, torrentio,
          prowlarr, jackett, torlink, torrentgalaxy, torlock, ts.therarbg, ts.rutor, ts.showrss],
    "subtitles": subs.SOURCES,
    "audiobooks": [itunes, archive_org, audiobookbay, ts.librivox],
    "music": [itunes, archive_org, knaben, limetorrents, torrentgalaxy, torlock, x1337,
              ts.therarbg, ts.rutor],
    "podcasts": [itunes],
    "games": [steam, fitgirl, archive_org, torlink, xatab, onlinefix, knaben, piratebay, torrents_csv, nyaa,
              limetorrents, x1337, torrentgalaxy, torlock, prowlarr, jackett, an1, fiveplay, ts.therarbg, ts.rutor],
    "software": [archive_org, knaben, piratebay, torrents_csv, nyaa, limetorrents, x1337, torrentgalaxy, torlock,
                 prowlarr, jackett, homebrew, winget, chocolatey, fdroid, flathub, snapcraft, itunes, googleplay,
                 apkmirror, an1, fiveplay, ts.therarbg, ts.rutor, ts.linuxtracker, ts.distrowatch],
    "magazines": [libgen, annas_archive],
    "torrents": [knaben, piratebay, torrents_csv, nyaa, limetorrents, x1337, prowlarr, jackett, torrentgalaxy, torlock,
                 *ts.GENERAL, *ts.REGIONAL, ts.linuxtracker],
    "hentai": [knaben, sukebei],
}
SOURCES["all"] = list(dict.fromkeys(f for kind, fns in SOURCES.items() for f in fns
                                    if f not in ts.REGIONAL and (kind != "subtitles" or f is subs.opensubtitles)))
SOURCES["adult"] = [sukebei, *ts.ADULT]  # never part of "all"
# Asked when a category's own sources find nothing to download: sites in another language and ones that are hard to reach.
MORE_SOURCES = {
    "books": [ts.epublibre, *ts.REGIONAL, *ts.HARD], "comics": [ts.therarbg, *ts.HARD], "magazines": [ts.therarbg, *ts.REGIONAL],
    "manga": [ts.anirena, ts.tokyotoshokan, ts.dmhy], "anime": [*ts.CHINESE_ANIME, ts.rutor, *ts.HARD],
    "movies": [ts.filemood, *ts.REGIONAL, *ts.HARD], "tv": [ts.filemood, *ts.REGIONAL, *ts.HARD],
    "music": [ts.filemood, *ts.REGIONAL, *ts.HARD], "games": [ts.blueroms, ts.filemood, *ts.REGIONAL, *ts.HARD],
    "software": [ts.filemood, *ts.REGIONAL, *ts.HARD], "torrents": ts.HARD, "audiobooks": [ts.filemood, ts.btsow],
    "all": [ts.epublibre, *ts.REGIONAL, *ts.HARD]}
EVERY = list(dict.fromkeys(f for group in (*SOURCES.values(), *MORE_SOURCES.values()) for f in group))  # what `sites` can name


EPISODE_RE = re.compile(r"[\s\-_.]*(s\d{1,2}\s?e\d{1,3}|\d{1,2}x\d{1,3}|season\s*\d+\s*episode\s*\d+|episode\s*\d+)\b", re.IGNORECASE)

SEARCH_DEADLINE = 45  # seconds; a still-running source is left running for the cache, not cancelled
_pending: set[asyncio.Task] = set()  # keeps background tasks alive past search()'s return


async def _cached(fn, query: str, limit: int, category: str, platform: str = ""):
    key = (fn.__name__, query.lower(), limit, category, platform, subs.LANGUAGE.get())
    PLATFORM.set(platform)  # this task's own context: knaben and piratebay read it
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < CACHE_TTL:
        health.record(fn.__name__, True)
        return hit[1]
    try:
        results = await asyncio.wait_for(fn(search_terms(query, category), limit, category), timeout=150)
    except Exception:
        health.record(fn.__name__, False)
        raise
    health.record(fn.__name__, True)
    for old in [k for k, (at, _) in _cache.items() if time.time() - at > CACHE_TTL]:
        del _cache[old]
    _cache[key] = (time.time(), results)
    for r in results:  # a book found here is saved later under its title, when the server sends no file name
        key = (r.get("md5") or r.get("zlib") or "").lower()  # md5, or a Z-Library row's id/hash
        if key and r.get("title"):
            author = (r.get("info") or "").split(" · ")[0].strip()
            ok = author and not re.search(r"\d|\[|english|book|pdf|epub", author, re.IGNORECASE) and len(author) < 60
            _md5_names[key] = f"{r['title']} - {author}".strip() if ok else r["title"].strip()
    trim(_md5_names, 500)
    return results


def _settled(task: asyncio.Task) -> None:
    """A finished source task: forget it, and read its error so a source that failed after the
    deadline (nobody awaits it then) is not logged as "Task exception was never retrieved"."""
    _pending.discard(task)
    if not task.cancelled():
        task.exception()


async def _fan_out(fns: list, query: str, limit: int, category: str, platform: str = ""
                   ) -> tuple[list[tuple[bool, list]], list[str]]:
    """Run every source in fns for one query, waiting up to SEARCH_DEADLINE. A source still
    running after that keeps running in the background (its result lands in the cache for the
    next call) rather than being cancelled. A source failing twice in a row is skipped for a
    while (health.py) instead of being retried every call.
    Returns each source's (is_catalog, results) plus a status note per source."""
    notes, tasks = [], {}
    for f in fns:
        wait = health.skipped(f.__name__)
        if wait:
            notes.append(f"{f.__name__}: skipped, failing (retry in {int(wait // 60) + 1} min)")
            continue
        task = asyncio.ensure_future(_cached(f, query, limit, category, platform))
        _pending.add(task)
        task.add_done_callback(_settled)
        tasks[task] = f
    if tasks:
        _, still_running = await asyncio.wait(tasks, timeout=SEARCH_DEADLINE)
    else:
        still_running = set()
    lists = []
    for task, fn in tasks.items():
        if task in still_running:
            notes.append(f"{fn.__name__}: still loading, try again shortly")
            continue
        try:
            res = task.result()
        except Exception as e:  # noqa: BLE001 - one source's failure doesn't stop the others
            notes.append(f"{fn.__name__}: failed ({type(e).__name__}: {e})"[:200])
            continue
        notes.append(f"{fn.__name__}: {len(res)}")
        lists.append((fn.__name__ in CATALOGS, res))
    return lists, notes


def _merge(lists: list[tuple[bool, list]], runtime: int | None, seen: set | None = None
          ) -> tuple[list[dict], list[dict], set]:
    """Take each source's best, then each one's second best, ... so every source is represented.
    seen carries over across retry rounds so a re-run with a different query doesn't re-add
    something the first round already found."""
    catalog, found, seen = [], [], set() if seen is None else seen
    for rank in range(max((len(res) for _, res in lists), default=0)):
        for is_catalog, res in lists:
            if rank >= len(res):
                continue
            r = res[rank]
            key = r.get("hash") or r.get("md5") or r.get("download") or r["url"] or r["title"]
            if key not in seen:
                seen.add(key)
                # a torrent: with its magnet, or with a page that has it (its peers are known)
                if not is_catalog and (r.get("magnet") or r.get("download") and (r.get("seeders") or r.get("leechers") is not None)):
                    q = quality.classify(r.get("title", ""), _size_bytes(r.get("size", "")), runtime)
                    r["tier"], r["resolution"], r["is_cam"] = q["tier"], q["resolution"], q["is_cam"]
                    r["quality_label"] = q["label"]
                    r["warnings"] = r.get("warnings", []) + q["warnings"]
                (catalog if is_catalog else found).append(r)
    return catalog, found, seen


ADULT_NAMES = {"sukebei", *(f.__name__ for f in ts.ADULT)}
YEAR_RE = re.compile(r"\b(19|20)\d{2}\b")


async def _retry_queries(query: str, category: str) -> list[tuple[str, str]]:
    """Retry candidates for a zero-result movies/tv search, tried in order until one hits:
    the query with its year dropped, then a cheap alternate title (movies.alt_titles)."""
    out = []
    if category in ("torrents", "anime", "music"):
        stripped_ep = EPISODE_RE.sub("", query).strip(" -.")
        if stripped_ep and stripped_ep.lower() != query.lower():
            out.append(("episode stripped", stripped_ep))
    stripped = YEAR_RE.sub("", query).strip()
    if stripped and stripped != query:
        out.append(("year dropped", stripped))
    for alt in await movies.alt_titles(query, category):
        if alt.lower() not in (query.lower(), stripped.lower()):
            out.append(("alt title", alt))
    return out[:3]


async def search(query: str, category: str = "all", limit: int = 10, only: list[str] | None = None,
                 platform: str = "", fmt: str = "", min_mb: float = 0, max_mb: float = 0, language: str = "en"
                 ) -> tuple[list[dict], list[dict], list[str]]:
    """Fan out to every source for the category in parallel. If a movies/tv search comes back
    with nothing downloadable, retry with the year dropped and then an alternate title before
    giving up. Returns (catalog entries, downloadable results deduped, per-source notes)."""
    adult = category in ("adult", "hentai")
    if about_minors(query, adult):
        raise ValueError("this search looks for sexual content involving minors; it is refused")
    subs.LANGUAGE.set(language or "en")
    fns = [f for f in EVERY if f.__name__ in only] if only else SOURCES.get(category, SOURCES["all"])
    lists, notes = await _fan_out(fns, query, limit, category, platform)
    runtime = await movies.runtime_min(query, category) if category in ("movies", "tv") else None
    catalog, found, seen = _merge(lists, runtime)

    if category in ("movies", "tv", "torrents", "anime", "music") and not found:
        retry_fns = [f for f in fns if f.__name__ not in CATALOGS]
        for why, retry_query in await _retry_queries(query, category):
            retry_lists, _ = await _fan_out(retry_fns, retry_query, limit, category, platform)
            _, retry_found, seen = _merge(retry_lists, runtime, seen)
            notes.append(f"retried as {why} ({retry_query!r}): {len(retry_found)} results")
            if retry_found:
                found = retry_found
                break
    if not found and not only and category in MORE_SOURCES:
        more_lists, more_notes = await _fan_out(MORE_SOURCES[category], query, limit, category, platform)
        more_catalog, found, seen = _merge(more_lists, runtime, seen)
        catalog, notes = catalog + more_catalog, notes + more_notes

    catalog, found = finish(catalog, found, query, category, platform, fmt, min_mb, max_mb)
    return catalog, found, notes


def finish(catalog: list[dict], found: list[dict], query: str, category: str, platform: str = "", fmt: str = "",
           min_mb: float = 0, max_mb: float = 0) -> tuple[list[dict], list[dict]]:
    """Merged rows made ready to show (media_search and the search page share it): off-topic rows dropped,
    warnings added, filters applied, near-duplicates collapsed, downloadable rows first."""
    if category in ("games", "software"):
        for row in found:
            if "tier" in row and row["source"].split("/")[0] not in {"fitgirl", "xatab", "onlinefix", "linuxtracker"}:
                row["warnings"] = row.get("warnings", []) + [
                    "unverified game/software torrent — scan it and prefer an official/store download"]
    adult = category in ("adult", "hentai")
    found = [r for r in found if not about_minors(f"{r.get('title', '')} {r.get('info', '')}", adult or r["source"] in ADULT_NAMES)]
    found, catalog = flag_subscription_builds(on_topic(found, query, category)), on_topic(catalog, query, category)
    # Keep useful page/package/store URLs, but rank them below magnets, seeded rows and files.
    # Only truly empty rows are noise; dedicated metadata sources stay in the catalog section.
    found = [r for r in found
             if r.get("magnet") or r.get("download") or r.get("md5") or r.get("zlib") or (r.get("seeders") or 0) > 0
             or (isinstance(r.get("url"), str) and r["url"].startswith(("http://", "https://")))]
    found = sorted(dedupe_similar(apply_filters(found, platform, fmt, min_mb, max_mb)), key=_availability_rank)
    if category in ("books", "comics", "magazines", "audiobooks"):
        found = phrase_first(found, query, category)
    if category == "subtitles":
        found = subs.rank(found, query)
    return catalog, found


def format_results(catalog: list[dict], found: list[dict], notes: list[str], limit: int) -> str:
    def line(r):
        head = f"[{r['source']}] {r['title']}"
        meta = " | ".join(x for x in (r.get("year"), r.get("size"), r.get("quality_label"),
                                      (f"{r['seeders']}S/{r['leechers']}L" if r.get("leechers") is not None and r.get("seeders") is not None else (f"{r['seeders']} seeders" if r.get("seeders") else "")), r.get("info")) if x)
        kind = " ".join(x for x in ("/".join(r.get("platforms") or []), (r.get("format") or "").upper()) if x)
        meta = " | ".join(x for x in (meta, kind) if x)
        out = f"{head}\n  {meta}" if meta else head
        if r.get("url"):
            out += f"\n  {r['url']}"
        if r.get("magnet"):  # the hash is enough for download(target=...); the title is already above
            out += f"\n  {r['magnet'].split('&')[0]}"
        if r.get("download"):
            out += f"\n  download: {r['download']}"
        if r.get("md5"):
            out += f"\n  md5: {r['md5']} (download it with download)"
        if r.get("zlib"):
            out += f"\n  md5: {r['zlib']} (download it with download; a Z-Library key, pass it as is)"
        for w in r.get("warnings") or []:
            if w not in common:
                out += f"\n  ⚠ {w}"
        return out

    def quality_sort(r):
        # Flagged (fake/suspicious) results sink to the bottom regardless of quality; among the
        # rest, best tier/resolution/seeders first.
        res = (r.get("resolution") or "").rstrip("p")
        return (bool(r.get("warnings")), -r.get("tier", 3), -int(res) if res.isdigit() else 0, -r.get("seeders", 0))

    # A magnet-bearing row is a downloadable torrent; a catalog page without one is not.
    # Rank magnet rows first, then quality/health — agents read the top of this list.
    found = sorted(found, key=_availability_rank)
    torrents = [r for r in found if "tier" in r]
    other = [r for r in found if "tier" not in r]
    where = sorted((r for r in torrents if not r["is_cam"]), key=quality_sort) + other
    cinema = sorted((r for r in torrents if r["is_cam"]), key=quality_sort)

    # a warning every torrent row carries is said once, not on each row
    tor_warnings = [set(r.get("warnings") or []) for r in where if r.get("magnet")]
    common = set.intersection(*tor_warnings) if len(tor_warnings) > 1 else set()
    parts = [f"sources: {', '.join(notes)}"]
    if catalog:
        parts.append("WHAT IT IS:\n" + "\n".join(line(r) for r in catalog[:limit]))
    if where:
        # A large torrent set must not consume the whole budget before install/direct/page links.
        primary = [r for r in where if _availability_rank(r)[0] == 0]
        secondary = [r for r in where if _availability_rank(r)[0] != 0]
        if primary:
            head = "TORRENTS AND FILES" + (f" (every torrent: {'; '.join(sorted(common))})" if common else "")
            more = f"\n({len(primary) - limit} more; raise num_results to see them)" if len(primary) > limit else ""
            parts.append(f"{head}:\n" + "\n".join(line(r) for r in primary[:limit]) + more)
            if any(r.get("magnet") for r in primary[:limit]):
                parts.append('(To save a torrent: download(target="magnet:?xt=...") with its magnet line as shown.)')
        if secondary:
            more = f"\n({len(secondary) - limit} more)" if len(secondary) > limit else ""
            head = ('SUBTITLES (save one: download(target="sub:...") with its download line as shown)' if all("lang" in r for r in secondary)
                    else "STORES, APK AND DOWNLOAD PAGES")
            parts.append(f"{head}:\n" + "\n".join(line(r) for r in secondary[:limit]) + more)
    if cinema:
        parts.append("Cinema recordings (low quality, filmed in a theatre):\n"
                      + "\n".join(line(r) for r in cinema[:limit]))
    return "\n\n".join(parts)


def __getattr__(name: str):
    """media.<name> for anything that moved to media_sources, media_rank, media_dl or net in the split, so older
    callers (and media.annas_archive-style references) keep working. New code imports from those modules."""
    import media_dl
    import media_rank
    import media_sources
    import net
    import subtitles

    for module in (media_sources, media_rank, media_dl, net, subtitles, ts):
        if hasattr(module, name):
            return getattr(module, name)
    raise AttributeError(f"module 'media' has no attribute {name!r}")
