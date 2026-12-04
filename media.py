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
import base64
import contextvars
import hashlib
import html as htmllib
import json
import os
import re
import signal
import time
from email.message import Message
from pathlib import Path
from urllib.parse import quote, unquote, urlparse

from curl_cffi import AsyncSession
from rapidfuzz import fuzz

import fetch
import health
import mirrors
import movies
import providers
import quality
import solver
from store import trim

TOR = os.environ.get("TOR_PROXY", "socks5h://127.0.0.1:9050")
CACHE_TTL = 3600
_cache: dict[tuple, tuple[float, list]] = {}
_via_tor: set[str] = set()
_last_hit: dict[str, float] = {}
_host_locks: dict[str, asyncio.Lock] = {}
_index_cache: dict[str, tuple[float, dict | list]] = {}
_index_locks: dict[str, asyncio.Lock] = {}


# ---------------------------------------------------------------- HTTP

async def _polite(host: str) -> None:
    """At most one request per second per host."""
    lock = _host_locks.setdefault(host, asyncio.Lock())
    async with lock:
        wait = _last_hit.get(host, 0) + 1 - time.time()
        if wait > 0:
            await asyncio.sleep(wait)
        _last_hit[host] = time.time()


class Download:
    """A file streamed to disk: the parts of a response save_download reads, without the body in memory."""
    def __init__(self, status_code: int, headers, path: Path, size: int = 0, md5: str = ""):
        self.status_code, self.headers, self.path, self.size, self.md5 = status_code, headers, path, size, md5


async def _stream_to_file(s, url: str, path: Path, **kwargs) -> Download:
    digest, size = hashlib.md5(), 0  # noqa: S324 - matching the md5 id of the file, not a security hash
    async with s.stream("GET", url, **kwargs) as r:
        if r.status_code >= 400 or "text/html" in r.headers.get("content-type", "").lower():
            return Download(r.status_code, r.headers, path)  # an error or login page: nothing to save
        with path.open("wb") as f:
            async for chunk in r.aiter_content():
                size += len(chunk)
                if size > MAX_DOWNLOAD_BYTES:
                    raise RuntimeError(f"download exceeds the {MAX_DOWNLOAD_BYTES:,} byte cap")
                digest.update(chunk)
                f.write(chunk)
        return Download(r.status_code, r.headers, path, size, digest.hexdigest())


async def http(url: str, json_body: dict | None = None, timeout: int = 12, form: dict | None = None,
               cookies: dict | None = None, headers: dict | None = None, impersonate: str = "chrome",
               save_to: Path | None = None):
    """GET (or POST json_body) with a Chrome fingerprint (or `impersonate`). Falls back to Tor when the
    connection itself fails, which is what an ISP block looks like; a slow site is not retried.
    save_to streams the body into that file and returns a Download instead of a response."""
    host = urlparse(url).hostname or ""
    await _polite(host)
    routes = [TOR] if host in _via_tor else [None, TOR]
    error = None
    for proxy in routes:
        try:
            jar = solver.entry(url) if not proxy else None  # cookies a browser earned here earlier
            async with AsyncSession() as s:
                sent = {**(cookies or {}), **(jar[0] if jar else {})}
                hdrs = dict(headers or {})
                if jar and jar[1] and "User-Agent" not in hdrs:
                    hdrs["User-Agent"] = jar[1]  # a replayed cf_clearance only works with the UA that earned it
                if save_to:
                    r = await _stream_to_file(s, url, save_to, cookies=sent, headers=hdrs, impersonate=impersonate,
                                              proxy=proxy, timeout=timeout * 2 if proxy else timeout)
                else:
                    r = await s.request("POST" if json_body or form else "GET", url, json=json_body, data=form,
                                        cookies=sent, headers=hdrs, impersonate=impersonate, proxy=proxy,
                                        timeout=timeout * 2 if proxy else timeout)
        except Exception as e:
            if not fetch.is_unreachable(e):
                raise
            error = e  # connection cut before any HTTP: try the next route
            continue
        if proxy:
            _via_tor.add(host)
        if r.status_code >= 400 or fetch.is_challenge(r.content):
            # a bot wall (Cloudflare 403, DDoS-Guard 200): solve it once in the agent Chrome, retry plain
            if (not proxy and impersonate and solver.enabled() and not (headers or {}).get("x-solver-retry")
                    and await solver.solve(url)):
                return await http(url, json_body, timeout, form, cookies, {**(headers or {}), "x-solver-retry": "1"},
                                  impersonate, save_to)
            if r.status_code >= 400:
                raise RuntimeError(f"HTTP {r.status_code}")
        return r
    raise RuntimeError(f"unreachable directly and via Tor: {error}"[:200])


async def browser_text(url: str, settle: float = 4.0, timeout: int = 40, render_js: str = "") -> str:
    """A page's HTML (or the text render_js returns) read in the agent Chrome, which passes the browser
    checks (Cloudflare, DDoS-Guard, proof-of-work) that answer plain clients with a wall. For sources
    known to sit behind one; needs CHROME_CDP_URL."""
    import chrome

    if not os.environ.get("CHROME_CDP_URL"):
        raise RuntimeError("needs the agent Chrome (CHROME_CDP_URL)")
    async with chrome.session(url, settle=settle, timeout=timeout) as page:
        end = time.monotonic() + 25
        while time.monotonic() < end:  # let a challenge page reload itself into real content
            text = await page.evaluate("document.documentElement.innerHTML.slice(0, 400000)")
            if not fetch.is_challenge(text.encode()) and len(await page.evaluate("document.body ? document.body.innerText : ''")) > 200:
                break
            await asyncio.sleep(2)
        return await page.evaluate(render_js) if render_js else await page.content()


async def _json_index(url: str, timeout: int = 40) -> dict | list:
    """Cache large package catalogs; concurrent queries share one download per index."""
    hit = _index_cache.get(url)
    if hit and time.time() - hit[0] < CACHE_TTL:
        return hit[1]
    async with _index_locks.setdefault(url, asyncio.Lock()):
        hit = _index_cache.get(url)
        if hit and time.time() - hit[0] < CACHE_TTL:
            return hit[1]
        data = (await http(url, timeout=timeout)).json()
        _index_cache[url] = (time.time(), data)
        return data


def _text(fragment: str) -> str:
    return re.sub(r"\s+", " ", htmllib.unescape(re.sub(r"<[^>]+>", " ", fragment))).strip()


def _size(n) -> str:
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024:
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} PB"


def _size_bytes(size: str) -> int | None:
    """Inverse of _size(): recovers raw bytes from a result's formatted "4.3 GB" string, for
    quality.classify's undersized-file check. None if the string doesn't parse."""
    m = re.match(r"([\d.]+)\s*([KMGTP]?B)", size or "", re.IGNORECASE)
    if not m:
        return None
    scale = {"B": 1, "KB": 1024, "MB": 1024**2, "GB": 1024**3, "TB": 1024**4, "PB": 1024**5}
    return int(float(m.group(1)) * scale[m.group(2).upper()])


def _hex_hash(infohash: str) -> str:
    """Infohashes come as 40 hex chars or 32 base32 chars; use hex so duplicates match.
    Raises binascii.Error on a malformed hash; use _try_hex_hash to drop just that item."""
    if len(infohash) == 32:
        return base64.b32decode(infohash.upper()).hex()
    return infohash.lower()


def _try_hex_hash(infohash: str) -> str | None:
    """None on a malformed hash, so the caller drops that one item, not the source's whole list."""
    try:
        return _hex_hash(infohash)
    except Exception:  # noqa: BLE001 - any decode failure means this one item is unusable
        return None


def _magnet(hexhash: str, name: str) -> str:
    return f"magnet:?xt=urn:btih:{hexhash}&dn={quote(name)}"


# ---------------------------------------------------------------- torrents

PLATFORMS = ("windows", "mac", "linux", "android", "ios", "playstation", "xbox", "switch")
_PLATFORM_WORDS = [  # (platform, title/category pattern); a row can be several (a "PC / Mac" pack)
    ("android", r"\bandroid\b|\bapks?\b|\bxapk\b|mobile / android|\bobb\b"),
    ("ios", r"\bios\b|\bipa\b|\biphone\b|\bipad\b|mobile / ios"),
    ("mac", r"\bmac ?os\b|\bmacos\b|\bos ?x\b|\bdmg\b|\bmac\b|pc / mac|apple silicon|\bm[1-4]\b"),
    ("linux", r"\blinux\b|\bubuntu\b|\bdebian\b|\bfedora\b|\barch\b|\bappimage\b|\.deb\b|\bflatpak\b|pc / unix"),
    ("playstation", r"\bps[1-5]\b|\bpsx\b|\bpsp\b|\bvita\b|playstation|console / ps"),
    ("xbox", r"\bxbox\b|\bx360\b|console / xbox"),
    ("switch", r"\bswitch\b|\bnsp\b|\bxci\b|\bnsz\b"),
    ("windows", (r"\bwin(?:dows)?\s?(?:7|8|10|11|xp)?\b|\bx64\b|\bx86\b|\bexe\b|\bmsi\b|\brepack\b|\bfitgirl\b|"
                 r"\bdodi\b|\belamigos\b|pc / software|pc / games|\bpc\b")),
]
_SOURCE_PLATFORM = {"apkmirror": "android", "an1": "android", "5play": "android", "fdroid": "android",
                    "googleplay": "android", "homebrew": "mac", "winget": "windows", "chocolatey": "windows",
                    "flathub": "linux", "snapcraft": "linux", "steam": "windows", "fitgirl": "windows",
                    "xatab": "windows", "onlinefix": "windows", "apple-app-store": "ios", "mac-app-store": "mac"}
# The Pirate Bay's numeric categories (apibay "category")
_TPB_PLATFORM = {301: "windows", 302: "mac", 303: "linux", 305: "ios", 306: "android", 401: "windows",
                 402: "mac", 403: "playstation", 404: "xbox", 407: "ios", 408: "android"}


FORMATS = ("epub", "pdf", "mobi", "azw3", "djvu", "cbz", "cbr", "m4b", "mp3", "flac", "mkv", "mp4", "avi",
           "iso", "apk", "dmg", "exe")


def row_platforms(r: dict) -> list[str]:
    """Which systems a result is for, from its source, its index category and its title ([] = unknown)."""
    found = set()
    src = (r.get("source") or "").split("/")[0]
    if src in _SOURCE_PLATFORM:
        found.add(_SOURCE_PLATFORM[src])
    m = re.match(r"cat (\d+)", r.get("info") or "")
    if m and int(m.group(1)) in _TPB_PLATFORM:
        found.add(_TPB_PLATFORM[int(m.group(1))])
    text = f"{r.get('title', '')} {r.get('info', '')}".lower()
    for name, pattern in _PLATFORM_WORDS:
        if (name != "windows" or not found) and re.search(pattern, text):
            found.add(name)  # "pc" means Windows only when nothing more specific was found
    return [p for p in PLATFORMS if p in found]


def row_format(r: dict) -> str:
    """The file format a result names (EPUB, PDF, CBZ, MKV, FLAC, ...), or ""."""
    text = f"{r.get('title', '')} {r.get('info', '')}".lower()
    return next((f for f in FORMATS if re.search(rf"(?:\b|\.){f}\b", text)), "")


def annotate(rows: list[dict]) -> list[dict]:
    for r in rows:
        r["platforms"], r["format"] = row_platforms(r), row_format(r)
    return rows


def apply_filters(rows: list[dict], platform: str = "", fmt: str = "", min_mb: float = 0, max_mb: float = 0) -> list[dict]:
    """Keep rows for that platform / of that format / in that size range. Rows of unknown size pass a size
    filter only when no minimum is set (store pages and catalogs have no size)."""
    out = []
    for r in annotate(rows):
        if platform and platform not in r["platforms"]:
            continue
        if fmt and r["format"] != fmt:
            continue
        size = _size_bytes(r.get("size") or "")
        mb = size / 1024**2 if size else None
        if (min_mb and (mb is None or mb < min_mb)) or (max_mb and mb is not None and mb > max_mb):
            continue
        out.append(r)
    return out


PLATFORM = contextvars.ContextVar("media_platform", default="")  # set by _cached for the sources that can filter
_KNABEN_CATEGORY = {  # leaf ids too: Knaben's parent ids do not always reach their children (9000000 finds 1 ebook of 10)
    "movies": [3000000, 3001000, 3004000], "tv": [2000000, 2001000, 2008000],
    "anime": [6000000, 6001000, 6008000], "manga": [9002000, 6000000],
    "games": [4001000, 7000000, 7001000, 7007000, 7008000, 7015000, 8001000, 8002000],
    "books": [9000000, 9001000, 9005000], "comics": [9002000], "music": [1000000, 1001000, 1002000],
    "audiobooks": [1003000], "software": [4000000, 4002000, 4003000, 4004000, 8001000, 8002000]}
_KNABEN_PLATFORM = {"windows": {"games": [4001000], "": [4002000, 4001000]}, "mac": {"": [4003000]},
                    "linux": {"": [4004000]}, "android": {"": [8001000]}, "ios": {"": [8002000]},
                    "playstation": {"": [7000000]}, "xbox": {"": [7007000, 7008000]}, "switch": {"": [7000000]}}
_TPB_CODE = {"software": {"windows": 301, "mac": 302, "linux": 303, "ios": 305, "android": 306},
             "games": {"windows": 401, "mac": 402, "playstation": 403, "xbox": 404, "ios": 407, "android": 408}}


def _knaben_categories(category: str, platform: str) -> list[int]:
    if platform in _KNABEN_PLATFORM:
        by = _KNABEN_PLATFORM[platform]
        return by.get(category, by.get("software" if category == "software" else "", []) or by[""])
    return _KNABEN_CATEGORY.get(category, [])


def _tpb_code(category: str, platform: str) -> int | None:
    if not platform:
        return None
    return _TPB_CODE.get(category, _TPB_CODE["software"]).get(platform) or _TPB_CODE["games"].get(platform)


async def knaben(query: str, limit: int, category: str = "") -> list[dict]:
    """Knaben: a meta-index over The Pirate Bay, 1337x, Nyaa, RuTracker and others."""
    cats = _knaben_categories(category, PLATFORM.get())  # Knaben filters by its own category ids
    r = await http("https://api.knaben.org/v1", {
        "query": query, "size": limit * 3, "order_by": "seeders", "order_direction": "desc",
        "hide_unsafe": True, **({"categories": cats} if cats else {})})
    hits = r.json()["hits"]
    out = []
    for h in hits:
        if not h.get("hash"):
            continue
        hexhash = _try_hex_hash(h["hash"])
        if not hexhash:
            continue
        out.append({"source": f"knaben/{h.get('cachedOrigin') or '?'}", "title": h["title"],
                    "size": _size(h.get("bytes")), "seeders": h.get("seeders") or 0,
                    "leechers": h.get("leechers") or 0,
                    "year": (h.get("date") or "")[:4], "info": h.get("category") or "",
                    "magnet": _magnet(hexhash, h["title"]), "hash": hexhash, "url": h.get("details") or ""})
        if len(out) >= limit:
            break
    return out


APIBAY_GROUPS = {"movies": {201, 202, 207, 209}, "tv": {205, 208},
                 "games": set(range(400, 500)), "software": set(range(300, 400)),
                 "books": {601}, "comics": {602}, "anime": {201, 205, 207, 208}}


PIRATEBAY_ENRICH = 5  # fetch uploader status + file list for at most this many, and only the top ones


async def _piratebay_extra(tid: str) -> tuple[str, list[str]]:
    """Uploader trust status and any executable/script bundled inside the torrent's own file
    list — apibay exposes both for free, but only fetch it for a torrent we're about to show."""
    status, warnings = "", []
    try:
        t = (await http(f"https://apibay.org/t.php?id={tid}")).json()
        if t.get("status") in ("trusted", "vip"):
            status = t["status"]
    except Exception:  # noqa: BLE001, S110 - best-effort enrichment, never blocks the result
        pass
    try:
        files = (await http(f"https://apibay.org/f.php?id={tid}")).json()
        bad = [f["name"][0] for f in files if f.get("name")
               and f["name"][0].lower().endswith((".exe", ".scr", ".bat", ".cmd", ".msi", ".lnk", ".vbs"))]
        if bad:
            warnings.append(f"contains {', '.join(bad[:3])}")
    except Exception:  # noqa: BLE001, S110 - best-effort enrichment, never blocks the result
        pass
    return status, warnings


async def piratebay(query: str, limit: int, category: str = "") -> list[dict]:
    code = _tpb_code(category, PLATFORM.get())  # e.g. 306 = Applications / Android
    r = await http(f"https://apibay.org/q.php?q={quote(query)}" + (f"&cat={code}" if code else ""))
    wanted = None if code else APIBAY_GROUPS.get(category)
    out = []
    for it in r.json():
        if it.get("id") == "0" or not it.get("info_hash"):
            continue  # apibay's "no results" row
        if wanted and int(it.get("category", 0)) not in wanted:
            continue
        hexhash = _try_hex_hash(it["info_hash"])
        if not hexhash:
            continue
        out.append({"source": "piratebay", "title": it["name"], "size": _size(it.get("size")),
                    "seeders": int(it.get("seeders", 0)), "year": time.strftime("%Y", time.gmtime(int(it.get("added", 0)))),
                    "info": f"cat {it.get('category')}", "magnet": _magnet(hexhash, it["name"]),
                    "hash": hexhash, "url": f"https://thepiratebay.org/description.php?id={it['id']}",
                    "_id": it["id"]})
    out = sorted(out, key=lambda x: -x["seeders"])[:limit]
    try:
        extras = await asyncio.wait_for(asyncio.gather(
            *(_piratebay_extra(r["_id"]) for r in out[:PIRATEBAY_ENRICH]), return_exceptions=True), 8)
    except TimeoutError:
        extras = []
    for r, extra in zip(out, extras):
        if isinstance(extra, Exception):
            continue
        status, warnings = extra
        if status:
            r["info"] = f"{r['info']} · {status} uploader" if r["info"] else f"{status} uploader"
        if warnings:
            r["warnings"] = warnings
    for r in out:
        r.pop("_id", None)
    return out


async def torrents_csv(query: str, limit: int, category: str = "") -> list[dict]:
    """Torrents-CSV: an open index built by crawling the DHT, so it has no domain to seize."""
    r = await http(f"https://torrents-csv.com/service/search?q={quote(query)}&size={limit}")
    out = []
    for t in r.json().get("torrents", []):
        hexhash = _try_hex_hash(t["infohash"])
        if not hexhash:
            continue
        out.append({"source": "torrents-csv", "title": t["name"], "size": _size(t.get("size_bytes")),
                    "seeders": t.get("seeders", 0), "year": time.strftime("%Y", time.gmtime(t.get("created_unix", 0))),
                    "magnet": _magnet(hexhash, t["name"]), "hash": hexhash, "url": ""})
    return out


async def yts(query: str, limit: int, category: str = "") -> list[dict]:
    """YTS movies: small, good-quality encodes. Its domain changes often, so mirrors apply."""
    async def attempt(base):
        r = await http(f"{base}/api/v2/list_movies.json?query_term={quote(query)}&limit={limit}")
        return r.json()["data"].get("movies") or []
    listings = await mirrors.call("yts", ["https://movies-api.accel.li", "https://yts.gg"],
                                  {"prowlarr": "yts"}, attempt)
    out = []
    for m in listings:
        for t in m.get("torrents", []):
            hexhash = _try_hex_hash(t["hash"])
            if not hexhash:
                continue
            name = f"{m['title_long']} [{t['quality']} {t.get('type', '')}]".strip()
            out.append({"source": "yts", "title": name, "size": _size(t.get("size_bytes")),
                        "seeders": t.get("seeds", 0), "year": str(m.get("year", "")),
                        "info": f"IMDb {m.get('imdb_code', '')} rating {m.get('rating', '')}",
                        "magnet": _magnet(hexhash, name), "hash": hexhash, "url": m.get("url", "")})
    return out


def _rss_tag(item: str, name: str) -> str:
    m = re.search(rf"<{name}>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</{name}>", item, re.DOTALL)
    return htmllib.unescape(m.group(1).strip()) if m else ""


async def nyaa(query: str, limit: int, category: str = "") -> list[dict]:
    """Nyaa: the main anime torrent tracker (also manga scans, J-drama, live action)."""
    cat = {"anime": "1_0", "manga": "3_0", "books": "3_0", "software": "6_0",
           "games": "6_2"}.get(category, "0_0")  # 3_0 = literature; 6 = applications/games

    async def attempt(base):
        r = await http(f"{base}/?page=rss&q={quote(query)}&c={cat}&f=0")
        if "<rss" not in r.text:
            raise RuntimeError("not a Nyaa RSS feed")
        if "<item>" in r.text and not re.search(r"<nyaa:infoHash>\s*[0-9a-fA-F]{40}", r.text):
            raise RuntimeError("clone feed without info hashes")  # e.g. nyaa.mom: listings copied, hashes blanked
        return r.text
    xml = await mirrors.call("nyaa", ["https://nyaa.si"], {"prowlarr": "nyaasi"}, attempt)
    out = []
    for item in xml.split("<item>")[1:limit + 1]:
        infohash, title = _rss_tag(item, "nyaa:infoHash"), _rss_tag(item, "title")
        hexhash = _try_hex_hash(infohash)
        if not hexhash:
            continue
        out.append({"source": "nyaa", "title": title, "size": _rss_tag(item, "nyaa:size"),
                    "seeders": int(_rss_tag(item, "nyaa:seeders") or 0),
                    "year": _rss_tag(item, "pubDate")[12:16], "info": _rss_tag(item, "nyaa:category"),
                    "magnet": _magnet(hexhash, title), "hash": hexhash, "url": _rss_tag(item, "guid")})
    return out

async def torlink(query: str, limit: int, category: str = "") -> list[dict]:
    """torlink (baairon/torlink via npx): merged multi-source search (TPB/1337x/EZTV/YTS/BitTorrented)
    with leecher counts and tracker-merged magnets. Only serves movies/tv/anime/games."""
    tcat = {"movies": "movies", "tv": "tv", "anime": "anime", "games": "games"}.get(category)
    if not tcat:
        return []
    try:
        proc = await asyncio.create_subprocess_exec(
            "npx", "-y", "torlnk@1.11.1", "search", query, "--category", tcat, "--timeout", "20s",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, start_new_session=True)
    except FileNotFoundError as e:
        raise RuntimeError("npx is required for torlink; install Node.js") from e
    timeout_error = None
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=40)
    except TimeoutError as e:
        timeout_error = e
        out, err = b"", b""
    finally:
        if proc.returncode is None:  # timed out or cancelled: npx's node child dies with the process group
            try: os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError: pass
            await proc.wait()
    if timeout_error:
        raise RuntimeError("torlink timed out after 40 seconds") from timeout_error
    if proc.returncode:
        detail = err.decode("utf-8", "replace").strip()[:200]
        raise RuntimeError(f"torlink exited with status {proc.returncode}: {detail}")
    try:
        data = json.loads(out.decode("utf-8", "replace"))
        if not isinstance(data, dict) or not isinstance(data.get("results"), list):
            raise TypeError("missing results list")
    except (ValueError, TypeError, json.JSONDecodeError) as e:
        detail = (err or out).decode("utf-8", "replace").strip()[:200]
        raise RuntimeError(f"torlink returned unparseable output: {detail}") from e
    out_rows = []
    for t in (data.get("results") or [])[:limit]:
        ih = t.get("infoHash", "")
        if not ih:
            continue
        out_rows.append({"source": f"torlink/{t.get('source','?')}", "title": t.get("name", ""),
                         "size": _size(t.get("sizeBytes")), "seeders": t.get("seeders") or 0,
                         "leechers": t.get("leechers") or 0,
                         "year": "", "info": f"files: {t.get('numFiles', '?')}",
                         "magnet": t.get("magnet", ""), "hash": ih, "url": ""})
    return out_rows

async def sukebei(query: str, limit: int, category: str = "") -> list[dict]:
    """Sukebei Nyaa: Nyaa's adult segment (hentai anime/manga/games torrents)."""
    async def attempt(base):
        r = await http(f"{base}/?page=rss&q={quote(query)}&c=0_0&f=0")
        if "<rss" not in r.text:
            raise RuntimeError("not a Nyaa RSS feed")
        return r.text
    xml = await mirrors.call("sukebei", ["https://sukebei.nyaa.si"], {}, attempt)
    out = []
    for item in xml.split("<item>")[1:limit + 1]:
        infohash, title = _rss_tag(item, "nyaa:infoHash"), _rss_tag(item, "title")
        hexhash = _try_hex_hash(infohash)
        if not hexhash:
            continue
        out.append({"source": "sukebei", "title": title, "size": _rss_tag(item, "nyaa:size"),
                    "seeders": int(_rss_tag(item, "nyaa:seeders") or 0),
                    "year": _rss_tag(item, "pubDate")[12:16], "info": _rss_tag(item, "nyaa:category"),
                    "magnet": _magnet(hexhash, title), "hash": hexhash, "url": _rss_tag(item, "guid")})
    return out


async def subsplease(query: str, limit: int, category: str = "") -> list[dict]:
    """SubsPlease: simulcast anime episodes, one clean release per episode."""
    r = await http(f"https://subsplease.org/api/?f=search&tz=UTC&s={quote(query)}")
    data = r.json()
    if not isinstance(data, dict):
        return []
    out = []
    for entry in data.values():
        best = next((d for res in ("1080", "720", "480") for d in entry.get("downloads", [])
                     if d.get("res") == res), None)
        if not best:
            continue
        title = f"{entry.get('show')} - {entry.get('episode')} [{best['res']}p]"
        infohash = re.search(r"btih:(\w+)", best["magnet"]).group(1)
        hexhash = _try_hex_hash(infohash)
        if not hexhash:
            continue
        out.append({"source": "subsplease", "title": title, "size": "", "seeders": 0,
                    "year": (entry.get("release_date") or "")[-4:], "magnet": _magnet(hexhash, title),
                    "hash": hexhash, "url": f"https://subsplease.org/shows/{entry.get('page', '')}"})
    return out[:limit]


async def animetosho(query: str, limit: int, category: str = "") -> list[dict]:
    """AnimeTosho: mirrors Nyaa, AniDex and nekoBT, with direct-download links too."""
    r = await http(f"https://animetosho.org/feed/json?q={quote(query)}")
    out = []
    for t in r.json()[:limit]:
        if not t.get("info_hash"):
            continue
        hexhash = _try_hex_hash(t["info_hash"])
        if not hexhash:
            continue
        out.append({"source": "animetosho", "title": t["title"], "size": _size(t.get("total_size")),
                    "seeders": t.get("seeders") or 0, "year": time.strftime("%Y", time.gmtime(t.get("timestamp", 0))),
                    "magnet": _magnet(hexhash, t["title"]), "hash": hexhash, "url": t.get("link", "")})
    return out


async def fitgirl(query: str, limit: int, category: str = "") -> list[dict]:
    """FitGirl repacks: PC game downloads come only from here because games are the one
    category that runs code on your machine. fitgirl-repacks.site is the only official domain."""
    r = await http(f"https://fitgirl-repacks.site/search/{quote(query)}/feed/rss2/")
    out = []
    for item in r.text.split("<item>")[1:]:
        magnet = re.search(r'(magnet:\?xt=urn:btih:[^"<\s]+)', htmllib.unescape(item))
        title = _rss_tag(item, "title")
        if not magnet or not all(w in title.lower() for w in query.lower().split()):
            continue  # site news ("Updates Digest") or WordPress's loose matches on other games
        out.append({"source": "fitgirl", "title": title, "size": "", "seeders": 0,
                    "year": _rss_tag(item, "pubDate")[12:16], "url": _rss_tag(item, "link"),
                    "magnet": magnet.group(1).split("&tr=")[0]})
    return out[:limit]


async def eztv(query: str, limit: int, category: str = "") -> list[dict]:
    """EZTV: TV episode torrents. Its API is keyed by IMDb id, so the show is looked up on
    TVmaze first. Add S01 or S01E02 to the query for one season/episode."""
    words = re.sub(r"\bs\d{1,2}(e\d{1,3})?\b", "", query, flags=re.IGNORECASE).strip()
    show = (await http(f"https://api.tvmaze.com/singlesearch/shows?q={quote(words)}")).json()
    imdb = ((show.get("externals") or {}).get("imdb") or "").removeprefix("tt")
    if not imdb:
        return []
    episode = re.search(r"\bs\d{1,2}(e\d{1,3})?\b", query, re.IGNORECASE)

    async def attempt(base):
        return (await http(f"{base}/api/get-torrents?imdb_id={imdb}&limit=100&page=1")).json()
    data = await mirrors.call("eztv", ["https://eztvx.to", "https://eztv.wf", "https://eztv.tf"],
                              {"prowlarr": "eztv"}, attempt)
    out = []
    for t in data.get("torrents") or []:
        if episode and episode.group(0).lower() not in t["filename"].lower():
            continue
        hexhash = _try_hex_hash(t["hash"])
        if not hexhash:
            continue
        out.append({"source": "eztv", "title": t["filename"], "size": _size(t.get("size_bytes")),
                    "seeders": t.get("seeds", 0), "year": time.strftime("%Y", time.gmtime(t.get("date_released_unix", 0))),
                    "info": f"{show['name']} S{t.get('season')}E{t.get('episode')}",
                    "magnet": _magnet(hexhash, t["filename"]), "hash": hexhash,
                    "url": t.get("episode_url", "")})
    return sorted(out, key=lambda x: -x["seeders"])[:limit]


LIME_GROUPS = {"movies": "Movies", "tv": "TV", "anime": "Anime", "games": "Games",
               "software": "Applications", "books": "Other - E-books", "music": "Music"}


async def limetorrents(query: str, limit: int, category: str = "") -> list[dict]:
    """LimeTorrents: a general torrent index, read through its search RSS feed."""
    async def attempt(base):
        r = await http(f"{base}/searchrss/{quote(query)}/")
        if "<rss" not in r.text:
            raise RuntimeError("not a LimeTorrents RSS feed")
        return r.text
    xml = await mirrors.call("limetorrents", ["https://www.limetorrents.fun"], {"prowlarr": "limetorrents"}, attempt)
    wanted = LIME_GROUPS.get(category)
    out = []
    for item in xml.split("<item>")[1:]:
        infohash = re.search(r"/torrent/([0-9A-Fa-f]{40})\.torrent", item)
        kind = _rss_tag(item, "category")
        if not infohash or (wanted and not kind.startswith(wanted)):
            continue
        hexhash = _try_hex_hash(infohash.group(1))
        if not hexhash:
            continue
        title = _rss_tag(item, "title")
        seeds = re.search(r"Seeds: (\d+)", item)
        out.append({"source": "limetorrents", "title": title, "size": _size(_rss_tag(item, "size")),
                    "seeders": int(seeds.group(1)) if seeds else 0, "year": _rss_tag(item, "pubDate")[7:11],
                    "info": kind, "magnet": _magnet(hexhash, title), "hash": hexhash,
                    "url": _rss_tag(item, "link")})
    return sorted(out, key=lambda x: -x["seeders"])[:limit]


X1337_CATEGORY = {"movies": "Movies", "tv": "TV", "software": "Apps", "games": "Games",
                  "music": "Music", "documentaries": "Documentaries", "anime": "Anime",
                  "books": "Other", "comics": "Other", "magazines": "Other"}
X1337_DETAILS = 6  # fetch the magnet from at most this many top-seeded rows


async def _x1337_detail(base: str, path: str) -> str | None:
    """The listing page carries no magnet, only a link to the torrent's own page."""
    try:
        page = await http(f"{base}{path}")
    except Exception:  # noqa: BLE001 - best-effort; that one row just won't have a magnet
        return None
    m = re.search(r'magnet:\?xt=urn:btih:[^"\'<>\s]+', page.text)
    return htmllib.unescape(m.group(0)) if m else None


async def x1337(query: str, limit: int, category: str = "") -> list[dict]:
    """1337x: a large general torrent index. Its main domains sit behind Cloudflare, so this
    only works through the 1337xx.to mirror, and (per http()) usually needs Tor."""
    cat = X1337_CATEGORY.get(category)

    async def attempt(base):
        path = f"category-search/{quote(query)}/{cat}/1/" if cat else f"search/{quote(query)}/1/"
        r = await http(f"{base}/{path}")
        if "table-list" not in r.text:
            raise RuntimeError("not a 1337x results page")
        return base, r.text
    base, page = await mirrors.call("1337x", ["https://1337xx.to", "https://1337x.to"],
                                    {"prowlarr": "1337x"}, attempt)
    rows = []
    for tr in page[page.find("table-list"):].split("<tr")[1:]:
        link = re.search(r'href="(/torrent/[^"]+)"[^>]*>([^<]+)<', tr)
        if not link:
            continue
        size = re.search(r'coll-4[^"]*">\s*([\d.]+\s*[KMGT]i?B)', tr)
        seeds = re.search(r'coll-2[^"]*">\s*(\d+)', tr)
        rows.append({"path": link.group(1), "title": _text(link.group(2)),
                    "size": (size.group(1) if size else "").replace("iB", "B"),
                    "seeders": int(seeds.group(1)) if seeds else 0})
    rows = sorted(rows, key=lambda x: -x["seeders"])[:X1337_DETAILS]
    magnets = await asyncio.gather(*(_x1337_detail(base, r["path"]) for r in rows))
    out = []
    for row, magnet in zip(rows, magnets):
        if not magnet:
            continue
        infohash = re.search(r"urn:btih:([a-zA-Z0-9]+)", magnet)
        hexhash = _try_hex_hash(infohash.group(1)) if infohash else None
        if not hexhash:
            continue
        out.append({"source": "1337x", "title": row["title"], "size": row["size"],
                    "seeders": row["seeders"], "year": "", "magnet": magnet, "hash": hexhash,
                    "url": f"{base}{row['path']}"})
    return out[:limit]


TGX_CATEGORY = {"movies": "Movies", "tv": "TV", "anime": "Anime", "games": "Games",
                "software": "Software", "books": "Books", "music": "Music"}


async def torrentgalaxy(query: str, limit: int, category: str = "") -> list[dict]:
    """TorrentGalaxy: a general torrent index with the magnet in each listing row. Its domains
    change often and some sit behind Cloudflare; only one that serves real results is kept."""
    cat = TGX_CATEGORY.get(category)
    path = f"keywords:{quote(query)}" + (f":category:{cat}" if cat else "")

    async def attempt(base):
        r = await http(f"{base}/get-posts/{path}/")
        if "tgxtablerow" not in r.text:
            raise RuntimeError("not a TorrentGalaxy results page")
        return base, r.text
    base, page = await mirrors.call("torrentgalaxy", ["https://torrentgalaxy.info", "https://torrentgalaxy.space",
                                                "https://torrentgalaxy.hair"], {}, attempt)
    out = []
    for row in page.split('<div class="tgxtablerow')[1:]:
        link = re.search(r'<a class="txlight"\s+title="([^"]+)"\s+href="(/post-detail/[^"]+)"', row)
        magnet = re.search(r'href="magnet:\?xt=urn:btih:([0-9A-Za-z]+)', row)
        hexhash = _try_hex_hash(magnet.group(1)) if magnet else None
        if not link or not hexhash:
            continue
        title = htmllib.unescape(link.group(1))
        size = re.search(r'border-radius:4px;">([^<]+)</span>', row)
        peers = re.search(r'Seeders/Leechers">\[<font color="green"><b>(\d+)</b></font>/<font color="#ff0000"><b>(\d+)', row)
        out.append({"source": "torrentgalaxy", "title": title, "size": _text(size.group(1)) if size else "",
                    "seeders": int(peers.group(1)) if peers else 0, "leechers": int(peers.group(2)) if peers else 0,
                    "year": "", "magnet": _magnet(hexhash, title), "hash": hexhash,
                    "url": base + link.group(2)})
    return sorted(out, key=lambda x: -x["seeders"])[:limit]


TORLOCK_CATEGORY = {"movies": "2000", "tv": "5000", "anime": "5070", "games": "4050", "software": "4000",
                    "music": "3000", "audiobooks": "3030", "books": "7020"}


async def torlock(query: str, limit: int, category: str = "") -> list[dict]:
    """Torlock: a verified-torrents index, read through the Torznab API the site publishes
    (www.torlock.com/apis.html). Its web pages need a browser check; the API does not."""
    cat = TORLOCK_CATEGORY.get(category)

    async def attempt(base):
        r = await http(f"{base}/torznab/api?t=search&q={quote(query)}&limit={limit * 2}" + (f"&cat={cat}" if cat else ""))
        if "<rss" not in r.text:
            raise RuntimeError("not a Torznab feed")
        return r.text
    xml = await mirrors.call("torlock", ["https://www.torlock.com"], {}, attempt)
    out = []
    for item in xml.split("<item>")[1:]:
        attrs = dict(re.findall(r'<torznab:attr name="(\w+)" value="([^"]*)"', item))
        hexhash = _try_hex_hash(attrs.get("infohash", ""))
        if not hexhash:
            continue
        title = _rss_tag(item, "title")
        out.append({"source": "torlock", "title": title, "size": _size(_rss_tag(item, "size")),
                    "seeders": int(attrs.get("seeders") or 0), "year": _rss_tag(item, "pubDate")[12:16],
                    "magnet": _magnet(hexhash, title), "hash": hexhash, "url": _rss_tag(item, "guid")})
    return sorted(out, key=lambda x: -x["seeders"])[:limit]


XATAB_DETAILS = 4  # open the page of at most this many rows to find the .torrent link


async def _xatab_torrent(url: str) -> str:
    try:
        page = await http(url)
    except Exception:  # noqa: BLE001 - best-effort; that one row just won't have the link
        return ""
    m = re.search(r'href="(https://byxatab\.com/index\.php\?do=download&(?:amp;)?id=\d+)"', page.text)
    return htmllib.unescape(m.group(1)) if m else ""


async def xatab(query: str, limit: int, category: str = "") -> list[dict]:
    """Xatab: Russian PC game repacks. The site gives a .torrent file, not a magnet, so a row
    carries the repack page and the .torrent link (found on the page, for the first few rows)."""
    r = await http(f"https://byxatab.com/search/?q={quote(query)}")
    words = query.lower().split()
    rows = []
    for url, block in re.findall(r'<a href="(https://byxatab\.com/[^"]+)" class="release [^>]*>(.*?)</a>', r.text, re.DOTALL):
        title = _text(re.search(r'release__title[^>]*>(.*?)</div>', block, re.DOTALL).group(1))
        if not all(w in title.lower() for w in words):
            continue  # the site's search also returns loosely related games
        meta = re.findall(r"<span>([^<]+)</span>", block)
        rows.append({"url": url, "title": title, "year": meta[0] if meta else "",
                     "size": (meta[1] if len(meta) > 1 else "").replace("Гб", "GB").replace("Мб", "MB").replace(",", ".")})
    rows = rows[:limit]
    links = await asyncio.gather(*(_xatab_torrent(r["url"]) for r in rows[:XATAB_DETAILS]))
    return [{"source": "xatab", "seeders": 0, "magnet": "", "download": link, **row}
            for row, link in zip(rows, list(links) + [""] * len(rows))]


async def onlinefix(query: str, limit: int, category: str = "") -> list[dict]:
    """Online-Fix: PC games patched for online play (Steam-less LAN/online). A release page links
    a public folder holding the .torrent file, so rows carry the page and that folder, no magnet."""
    r = await http(f"https://online-fix.me/index.php?do=search&subaction=search&story={quote(query)}")
    words = query.lower().split()
    rows = []
    for url, title in re.findall(r'<a href="(https://online-fix\.me/games/[^"#]+)"><h2 class="title">\s*([^<]+?)\s*</h2>', r.text):
        if all(w in title.lower() for w in words):
            rows.append({"source": "onlinefix", "title": htmllib.unescape(title), "size": "", "seeders": 0,
                         "year": "", "url": url, "magnet": ""})
    rows = rows[:limit]

    async def folder(url: str) -> str:
        try:
            page = await http(url)
        except Exception:  # noqa: BLE001 - best-effort
            return ""
        m = re.search(r'href="(https://uploads\.online-fix\.me:\d+/torrents/[^"]+)"', page.content.decode("cp1251", "replace"))
        return m.group(1) if m else ""
    folders = await asyncio.gather(*(folder(r["url"]) for r in rows[:XATAB_DETAILS]))
    for row, link in zip(rows, folders):
        row["download"] = link
    return rows


async def anilibria(query: str, limit: int, category: str = "") -> list[dict]:
    """AniLibria (AniLiberty): Russian-dub anime releases, with the torrent list of each through
    its public API (anilibria.top/api/docs/v1)."""
    releases = (await http(f"https://anilibria.top/api/v1/app/search/releases?query={quote(query)}")).json()[:3]

    async def torrents(release: dict) -> list[dict]:
        try:
            data = (await http(f"https://anilibria.top/api/v1/anime/torrents/release/{release['id']}")).json()
        except Exception:  # noqa: BLE001 - one release without torrents doesn't sink the others
            return []
        out = []
        for t in data:
            hexhash = _try_hex_hash(t.get("hash", ""))
            if hexhash:
                out.append({"source": "anilibria", "title": t["label"], "size": _size(t.get("size")),
                            "seeders": t.get("seeders") or 0, "leechers": t.get("leechers") or 0,
                            "year": str(release.get("year") or ""), "info": t.get("description") or "",
                            "magnet": _magnet(hexhash, t["label"]), "hash": hexhash,
                            "url": f"https://anilibria.top/anime/releases/release/{release['alias']}"})
        return out
    found = [row for rows in await asyncio.gather(*(torrents(r) for r in releases)) for row in rows]
    return sorted(found, key=lambda x: -x["seeders"])[:limit]


async def torrentio(query: str, limit: int, category: str = "") -> list[dict]:
    """Torrentio: a keyless aggregator over public trackers, keyed by IMDb id (movies.imdb_id).
    For TV it needs one specific episode, so it only runs when the query has "s01e02"."""
    episode = re.search(r"\bs(\d{1,2})e(\d{1,3})\b", query, re.IGNORECASE)
    if category == "tv" and not episode:
        return []
    words = re.sub(r"\bs\d{1,2}(e\d{1,3})?\b", "", query, flags=re.IGNORECASE).strip() if episode else query
    tt = await movies.imdb_id(words, "tv" if episode else category)
    if not tt:
        return []
    kind = f"series/{tt}:{int(episode.group(1))}:{int(episode.group(2))}" if episode else f"movie/{tt}"
    r = await http(f"https://torrentio.strem.fun/stream/{kind}.json", timeout=20)
    out = []
    for s in (r.json().get("streams") or [])[:limit]:
        if not s.get("infoHash"):
            continue
        hexhash = _try_hex_hash(s["infoHash"])
        if not hexhash:
            continue
        name = (s.get("behaviorHints") or {}).get("filename") or s["title"].split("\n")[0]
        seeders = re.search(r"👤 ?(\d+)", s["title"])
        size = re.search(r"💾 ?([\d.]+ ?\w+)", s["title"])
        tracker = re.search(r"⚙️ ?(\S+)", s["title"])
        out.append({"source": "torrentio", "title": name, "size": size.group(1) if size else "",
                    "seeders": int(seeders.group(1)) if seeders else 0, "year": "",
                    "info": f"via {tracker.group(1)}" if tracker else "",
                    "magnet": _magnet(hexhash, name), "hash": hexhash, "url": ""})
    return out


NEWZNAB_CATEGORY = {"software": "4000", "games": "4050"}


async def prowlarr(query: str, limit: int, category: str = "") -> list[dict]:
    """Your own Prowlarr instance, if configured (PROWLARR_URL + PROWLARR_API_KEY): every
    indexer you've added there, searched at once. A no-op (empty list) when not configured."""
    base, key = os.environ.get("PROWLARR_URL"), os.environ.get("PROWLARR_API_KEY")
    if not base or not key:
        return []
    cat = NEWZNAB_CATEGORY.get(category)
    r = await http(f"{base.rstrip('/')}/api/v1/search?query={quote(query)}&type=search&apikey={key}"
                   + (f"&categories={cat}" if cat else ""))
    out = []
    for it in r.json()[:limit]:
        link = it.get("magnetUrl") or it.get("downloadUrl") or ""
        entry = {"source": f"prowlarr/{it.get('indexer', '?')}", "title": it.get("title", ""),
                "size": _size(it.get("size")), "seeders": it.get("seeders") or 0,
                "year": str(it.get("publishDate") or "")[:4],
                "magnet": link if link.startswith("magnet:") else "",
                "url": it.get("infoUrl") or (link if not link.startswith("magnet:") else "")}
        if it.get("infoHash") and (hexhash := _try_hex_hash(it["infoHash"])):
            entry["hash"] = hexhash
        out.append(entry)
    return out


async def jackett(query: str, limit: int, category: str = "") -> list[dict]:
    """Your own Jackett instance, if configured (JACKETT_URL + JACKETT_API_KEY): every indexer
    you've added there, searched at once. A no-op (empty list) when not configured."""
    base, key = os.environ.get("JACKETT_URL"), os.environ.get("JACKETT_API_KEY")
    if not base or not key:
        return []
    cat = NEWZNAB_CATEGORY.get(category)
    r = await http(f"{base.rstrip('/')}/api/v2.0/indexers/all/results?apikey={key}&Query={quote(query)}"
                   + (f"&Category[]={cat}" if cat else ""))
    out = []
    for it in r.json().get("Results", [])[:limit]:
        link = it.get("MagnetUri") or it.get("Link") or ""
        entry = {"source": f"jackett/{it.get('Tracker', '?')}", "title": it.get("Title", ""),
                "size": _size(it.get("Size")), "seeders": it.get("Seeders") or 0,
                "year": str(it.get("PublishDate") or "")[:4],
                "magnet": link if link.startswith("magnet:") else "",
                "url": it.get("Details") or (link if not link.startswith("magnet:") else "")}
        if it.get("InfoHash") and (hexhash := _try_hex_hash(it["InfoHash"])):
            entry["hash"] = hexhash
        out.append(entry)
    return out


# ---------------------------------------------------------------- books, comics

LIBGEN_TOPICS = {"books": "&topics[]=l&topics[]=f", "comics": "&topics[]=c", "papers": "&topics[]=a",
                 "magazines": "&topics[]=m"}


async def libgen(query: str, limit: int, category: str = "") -> list[dict]:
    """Library Genesis: books, fiction, comics, magazines and papers. Results carry the md5
    that Anna's Archive, Z-Library and every LibGen mirror share."""
    topics = LIBGEN_TOPICS.get(category, "")

    async def attempt(base):
        r = await http(f"{base}/index.php?req={quote(query)}&res=50{topics}")
        if 'id="tablelibgen"' not in r.text:
            raise RuntimeError("not a LibGen results page")
        return base, r.text
    base, page = await mirrors.call("libgen", ["https://libgen.li", "https://libgen.bz", "https://libgen.vg"],
                                    {"slum": "libgen"}, attempt)
    body = page[page.find("<tbody"):]
    out = []
    for row in body.split("<tr")[1:]:
        cells = re.findall(r"(?s)<td[^>]*>(.*?)</td>", row)
        md5 = re.search(r"md5=([0-9a-f]{32})", row)
        if len(cells) < 9 or not md5:
            continue
        titles = [_text(t) for t in re.findall(r'(?s)href="edition\.php\?id=\d+">(.*?)</a>', cells[0])]
        series = re.search(r'(?s)href="series\.php\?id=\d+">(.*?)</a>', cells[0])
        title = titles[0] if titles else ""
        if series and (not title or title.startswith("#")):
            title = f"{_text(series.group(1))} {title}".strip()
        kind = re.search(r'title="([^"]+)">\w</a></span>', cells[0])
        out.append({"source": "libgen", "title": title or "(untitled)", "size": _text(cells[6]),
                    "seeders": 0, "year": _text(cells[3])[:4],
                    "info": " · ".join(x for x in (_text(cells[1])[:60], _text(cells[4]), _text(cells[7]),
                                                   kind.group(1) if kind else "") if x),
                    "md5": md5.group(1), "url": f"{base}/ads.php?md5={md5.group(1)}"})
        if len(out) >= limit:
            break
    return out


async def annas_archive(query: str, limit: int, category: str = "") -> list[dict]:
    """Anna's Archive: the largest shadow-library index (LibGen, Z-Library, Sci-Hub, IA).
    It sits behind DDoS-Guard, so this goes through the browser stage; interactive=False so a
    search never blocks on a visible window. Run fetch_page on an annas-archive URL once to
    solve the check yourself and save the cookies this then reuses."""
    content = {"books": "&content=book_nonfiction&content=book_fiction&content=book_unknown",
               "comics": "&content=book_comic", "papers": "&content=journal_article",
               "magazines": "&content=magazine"}.get(category, "")

    async def attempt(base):
        url = f"{base}/search?q={quote(query)}{content}"
        try:
            text = (await fetch.fetch(url, 20, interactive=False)).body.decode("utf-8", "replace")
        except fetch.FetchError:
            text = ""
        if "js-vim-focus" not in text and os.environ.get("CHROME_CDP_URL"):  # DDoS-Guard: a real browser passes
            import chrome
            _, text, _ = await chrome.render(url, 30, settle=5)
        if "js-vim-focus" not in text:
            raise RuntimeError("not an Anna's Archive results page")
        return base, text
    base, page = await mirrors.call("annas-archive", ANNAS_DOMAINS,
                                    {"slum": "annas-archive", "annas_info": "annas-archive"}, attempt)
    starts = [m.start() for m in re.finditer(r'<a href="/md5/[0-9a-f]{32}" class="line-clamp-\[3\]', page)]
    out = []
    for i, start in enumerate(starts[:limit]):
        card = page[start:starts[i + 1] if i + 1 < len(starts) else start + 20000]
        md5 = re.search(r"/md5/([0-9a-f]{32})", card).group(1)
        title = _text(re.search(r"(?s)>(.*?)</a>", card).group(1))
        author = re.search(r'(?s)icon-\[mdi--user-edit\][^>]*></span>(.*?)</a>', card)
        facts = re.search(r"[^<>]*\[[a-z]{2,3}\] · [^<>]*", card)
        facts = htmllib.unescape(facts.group(0)).strip() if facts else ""
        size = re.search(r"· ([\d.]+[KMG]B) ·", facts)
        year = re.search(r"· ((?:1[5-9]|20)\d\d) ·", facts)
        out.append({"source": "annas-archive", "title": title, "size": size.group(1) if size else "",
                    "seeders": 0, "year": year.group(1) if year else "",
                    "info": " · ".join(x for x in (_text(author.group(1)) if author else "", facts) if x),
                    "md5": md5, "url": f"{base}/md5/{md5}"})
    return out


async def getcomics(query: str, limit: int, category: str = "") -> list[dict]:
    """GetComics: western comics (Marvel, DC, indie) as direct downloads. Behind Cloudflare: the search
    page is read in the agent Chrome, then parsed; SearXNG's site: search is the fallback."""
    try:
        page = await browser_text(f"https://getcomics.org/?s={quote(query)}")
        posts = re.findall(r'<h1 class="post-title">\s*<a href="([^"]+)"[^>]*>(.*?)</a>', page, re.S)
        out = [{"source": "getcomics", "title": _text(t), "size": "", "seeders": 0, "year": "", "url": u,
                **_getcomics_size(page, u)} for u, t in posts]
        if out:
            return out[:limit]
    except Exception:  # noqa: BLE001 - Chrome unavailable: fall through to the site: search
        pass
    hits = await providers.search_searxng(f"{query} site:getcomics.org", limit * 4, os.environ, 15)
    return [{"source": "getcomics", "title": h["title"].replace(" – GetComics", "").replace(" - GetComics", ""),
             "size": h.get("size", ""), "seeders": 0, "year": "", "url": h["url"]}
            for h in hits if urlparse(h["url"]).hostname == "getcomics.org"][:limit]


def _getcomics_size(page: str, url: str) -> dict:
    i = page.find(url)
    m = re.search(r"(?:size|Size)[:\s]*([\d.]+\s?[KMG]B)", page[i:i + 6000]) if i >= 0 else None
    return {"size": m.group(1).replace(" ", "") if m else ""}


_ZLIB_MAX = 400 * 1024 * 1024  # bytes a book may have when it comes back through the browser tab

ZLIB_SEEDS = ["https://z-library.sk", "https://z-library.ec"]


_ZLIB_CARDS = """() => [...document.querySelectorAll('z-bookcard[id]')].slice(0, 40).map(c => ({
    id: c.id, hash: c.getAttribute('termshash'), href: c.getAttribute('href'), dl: c.getAttribute('download'),
    title: (c.querySelector('[slot=title]') || {}).innerText || '', author: (c.querySelector('[slot=author]') || {}).innerText || '',
    year: c.getAttribute('year'), language: c.getAttribute('language'), ext: c.getAttribute('extension'),
    size: c.getAttribute('filesize'), publisher: c.getAttribute('publisher')}))"""
async def _zlib_dom(base: str, query: str, limit: int) -> list[dict]:
    """Search in the agent Chrome. Z-Library sits behind DiamWall (a Cloudflare-like browser check), so a
    plain client gets HTTP 513 whatever cookies it replays; the results are <z-bookcard> elements whose
    attributes carry everything. Rows carry a "zlib" key (book id + hash) for book_download."""
    import chrome

    async with chrome.session(f"{base}/s/{quote(query)}?language=english", settle=4, timeout=40) as page:
        for _ in range(6):  # results render after the page's own scripts
            cards = await page.evaluate(_ZLIB_CARDS)
            if cards:
                break
            await asyncio.sleep(1.5)
    out = []
    for c in cards:
        if not (c.get("id") and c.get("hash") and c.get("href")):
            continue
        out.append({"source": "zlibrary", "title": c["title"].strip(), "size": c["size"] or "", "seeders": 0,
                    "year": c["year"] or "", "zlib": f"{c['id']}/{c['hash']}/{urlhash(c['href'])}",
                    "url": base.rstrip("/") + c["href"],
                    "info": " · ".join(x for x in (c["author"].strip(), c["language"], (c["ext"] or "").upper(),
                                                   c["publisher"]) if x)})
        if len(out) >= limit:
            break
    return out


async def zlibrary(query: str, limit: int, category: str = "") -> list[dict]:
    """Z-Library: large ebook library. Read through the agent Chrome (DiamWall). Downloading
    (book_download) uses the free account in ZLIB_EMAIL / ZLIB_PASSWORD."""
    if not os.environ.get("CHROME_CDP_URL"):
        raise RuntimeError("Z-Library needs the agent Chrome (CHROME_CDP_URL)")
    return await mirrors.call("zlibrary", ZLIB_SEEDS, {"slum": "z-lib"},
                              lambda base: _zlib_dom(base if base.startswith("http") else "https://" + base,
                                                     query, limit))


async def openlibrary(query: str, limit: int, category: str = "") -> list[dict]:
    """Open Library: book records, with a link to read or borrow a scan on the Internet Archive."""
    r = await http(f"https://openlibrary.org/search.json?q={quote(query)}&limit={limit}"
                   "&fields=title,key,author_name,first_publish_year,ia,ebook_access")
    out = []
    for d in r.json().get("docs", []):
        access = d.get("ebook_access", "no_ebook")
        out.append({"source": "openlibrary", "title": d["title"], "size": "", "seeders": 0,
                    "year": str(d.get("first_publish_year") or ""),
                    "info": " · ".join(x for x in (", ".join(d.get("author_name", [])[:2]), access.replace("_", " ")) if x),
                    "url": f"https://archive.org/details/{d['ia'][0]}" if d.get("ia") and access != "no_ebook"
                    else f"https://openlibrary.org{d['key']}"})
    return out


async def goodreads(query: str, limit: int, category: str = "") -> list[dict]:
    """Goodreads public search: title, author, community rating and rating count."""
    url = f"https://www.goodreads.com/search?q={quote(query)}"
    text = (await http(url, timeout=20)).text
    if 'data-testid="book-item-content">' not in text and os.environ.get("CHROME_CDP_URL"):
        import chrome  # Goodreads answers bots with an AWS WAF page (HTTP 202); a real browser passes
        _, text, _ = await chrome.render(url, 30, settle=3)
    if 'data-testid="book-item-content">' not in text and "No results" not in text:
        raise RuntimeError("Goodreads returned a bot-check page instead of results")
    out = []
    for card in text.split('data-testid="book-item-content">')[1:limit + 1]:
        title = re.search(r'data-testid="book-item-title"><a href="([^"]+)">(.*?)</a>', card)
        if not title:
            continue
        author = re.search(r'data-testid="book-item-contributors">(.*?)</span>', card, re.DOTALL)
        rating = re.search(r'aria-label="Rating ([\d.]+) out of 5"', card)
        count = re.search(r'data-testid="book-item-ratings-count">(.*?)</span>', card, re.DOTALL)
        year = re.search(r'data-testid="book-item-publication-year">Published (\d{4})', card)
        url = title.group(1)
        out.append({"source": "goodreads", "title": _text(title.group(2)), "size": "", "seeders": 0,
                    "year": year.group(1) if year else "",
                    "info": " · ".join(x for x in (_text(author.group(1)) if author else "",
                                                   f"rating {rating.group(1)}" if rating else "",
                                                   _text(count.group(1)) if count else "") if x),
                    "url": url if url.startswith("http") else "https://www.goodreads.com" + url})
    return out


async def gutenberg(query: str, limit: int, category: str = "") -> list[dict]:
    """Project Gutenberg's own OPDS catalog: free public-domain ebooks with direct EPUB links."""
    r = await http(f"https://www.gutenberg.org/ebooks/search.opds/?query={quote(query)}", timeout=20)
    out = []
    for entry in re.findall(r"<entry>(.*?)</entry>", r.text, re.DOTALL):
        book = re.search(r"/ebooks/(\d+)\.opds", entry)
        if not book:
            continue  # the feed also lists "sort by" and author links
        out.append({"source": "gutenberg", "title": _rss_tag(entry, "title"), "size": "", "seeders": 0, "year": "",
                    "info": _rss_tag(re.sub(r"<content[^>]*>", "<content>", entry), "content"),
                    "url": f"https://www.gutenberg.org/ebooks/{book.group(1)}",
                    "download": f"https://www.gutenberg.org/ebooks/{book.group(1)}.epub3.images"})
    return out[:limit]


# ---------------------------------------------------------------- manga, drama, subtitles

async def weebcentral(query: str, limit: int, category: str = "") -> list[dict]:
    """WeebCentral: manga/manhwa reader with most series in English (Comick's successor)."""
    r = await http(f"https://weebcentral.com/search/data?text={quote(query)}&display_mode=Minimal%20Display"
                   f"&limit={limit}&sort=Best%20Match&order=Descending", headers={"HX-Request": "true"})
    out = []
    for card in r.text.split("<article")[1:limit + 1]:
        link = re.search(r'href="(https://weebcentral\.com/series/[^"]+)"', card)
        if not link:
            continue
        facts = [_text(x) for x in re.findall(r"(?s)<div>(.*?)</div>", card)]
        out.append({"source": "weebcentral", "title": _text(re.search(r"(?s)<h2[^>]*>(.*?)</h2>", card).group(1)),
                    "size": "", "seeders": 0, "year": next((f for f in facts if re.fullmatch(r"\d{4}", f)), ""),
                    "info": " · ".join(f for f in facts if not re.fullmatch(r"\d{4}", f)), "url": link.group(1)})
    return out


async def mangaupdates(query: str, limit: int, category: str = "") -> list[dict]:
    """MangaUpdates: the reference catalog for manga/manhwa/manhua: type, year, rating, status."""
    r = await http("https://api.mangaupdates.com/v1/series/search", {"search": query, "perpage": limit})
    out = []
    for hit in r.json().get("results", [])[:limit]:
        rec = hit["record"]
        out.append({"source": "mangaupdates", "title": _text(rec["title"]), "size": "", "seeders": 0,
                    "year": str(rec.get("year") or ""),
                    "info": " · ".join(str(x) for x in (rec.get("type"), rec.get("bayesian_rating") and
                                                        f"rating {rec['bayesian_rating']}") if x),
                    "url": rec.get("url", "")})
    return out


async def kuryana(query: str, limit: int, category: str = "") -> list[dict]:
    """MyDramaList (via the Kuryana API): Asian dramas: country, episodes, rating, rank."""
    r = await http(f"https://kuryana.tbdh.app/search/q/{quote(query)}", timeout=20)
    return [{"source": "mydramalist", "title": d["title"], "size": "", "seeders": 0, "year": str(d.get("year") or ""),
             "info": " · ".join(str(x) for x in (d.get("type"), d.get("series"), d.get("rating") and f"rating {d['rating']}",
                                                 d.get("ranking") and f"rank {d['ranking']}") if x),
             "url": f"https://mydramalist.com/{d['slug'].split('-', 1)[0]}"}
            for d in r.json().get("results", {}).get("dramas", [])[:limit]]


async def kisskh(query: str, limit: int, category: str = "") -> list[dict]:
    """Kisskh: streams most Asian dramas with English subtitles. Usually reached through Tor."""
    r = await http(f"https://kisskh.co/api/DramaList/Search?q={quote(query)}&type=0", timeout=20)
    return [{"source": "kisskh", "title": d["title"], "size": "", "seeders": 0, "year": "",
             "info": " · ".join(x for x in (f"{d.get('episodesCount')} episodes", d.get("label")) if x),
             "url": f"https://kisskh.co/Drama/{quote(d['title'].replace(' ', '-'))}?id={d['id']}"}
            for d in r.json()[:limit]]


async def opensubtitles(query: str, limit: int, category: str = "") -> list[dict]:
    """OpenSubtitles: English subtitles (.srt in a zip) for films and TV, K-drama included."""
    r = await http(f"https://www.opensubtitles.org/en/search/sublanguageid-eng/moviename-{quote(query)}/rss_2_00")
    out = []
    for item in r.text.split("<item>")[1:limit + 1]:
        zip_url = re.search(r'url="([^"]+)"[^>]*type="application/zip"|type="application/zip" url="([^"]+)"', item)
        released = re.search(r"Released as: ([^;]+);", item)
        out.append({"source": "opensubtitles", "title": _rss_tag(item, "title").removesuffix(" - subtitles"),
                    "size": "", "seeders": 0, "year": _rss_tag(item, "pubDate")[12:16],
                    "info": f"released as {released.group(1).strip()}" if released else "",
                    "url": _rss_tag(item, "link"), "download": (zip_url.group(1) or zip_url.group(2)) if zip_url else ""})
    return out


# ---------------------------------------------------------------- audio, software

ITUNES_MEDIA = {"audiobooks": "audiobook", "podcasts": "podcast", "music": "music"}


async def _itunes_software(query: str, limit: int, entity: str) -> list[dict]:
    r = await http(f"https://itunes.apple.com/search?term={quote(query)}&media=software&entity={entity}&limit={limit}")
    source = "mac-app-store" if entity == "macSoftware" else "apple-app-store"
    out = []
    for x in r.json().get("results", []):
        rating = x.get("averageUserRating")
        out.append({"source": source, "title": x.get("trackName", ""), "size": _size(x.get("fileSizeBytes")),
                    "seeders": 0, "year": (x.get("releaseDate") or "")[:4],
                    "info": " · ".join(str(v) for v in (x.get("sellerName"), x.get("formattedPrice"),
                                                        rating and f"rating {rating:.1f}",
                                                        f"Install from {source.replace('-', ' ')}") if v),
                    "url": x.get("trackViewUrl", "")})
    return out


async def itunes(query: str, limit: int, category: str = "") -> list[dict]:
    """Apple's catalog: audiobooks, podcasts, albums, iOS apps and Mac apps."""
    if category == "software":
        groups = await asyncio.gather(*(_itunes_software(query, limit, entity)
                                        for entity in ("software", "macSoftware")))
        return [group[i] for i in range(limit) for group in groups if i < len(group)]
    media_type = ITUNES_MEDIA.get(category, "all")
    entity = "&entity=album" if media_type == "music" else ""
    r = await http(f"https://itunes.apple.com/search?term={quote(query)}&media={media_type}{entity}&limit={limit}")
    out = []
    for x in r.json().get("results", []):
        out.append({"source": "itunes", "title": x.get("collectionName") or x.get("trackName", ""), "size": "",
                    "seeders": 0, "year": (x.get("releaseDate") or "")[:4],
                    "info": " · ".join(str(v) for v in (x.get("artistName"), x.get("primaryGenreName"),
                                                        x.get("trackCount") and f"{x['trackCount']} tracks") if v),
                    "url": x.get("feedUrl") or x.get("collectionViewUrl") or x.get("trackViewUrl", "")})
    return out


AUDIOBOOKBAY_DETAILS = 4


async def _audiobookbay_detail(url: str) -> tuple[str, str]:
    try:
        page = (await http(url)).text
    except Exception:  # noqa: BLE001 - retain the useful result page when enrichment fails
        return "", ""
    magnet = re.search(r'magnet:\?xt=urn:btih:[^"\'<>\s]+', htmllib.unescape(page))
    if magnet:
        link = magnet.group(0)
        match = re.search(r"urn:btih:([0-9A-Za-z]+)", link)
        return link, _try_hex_hash(match.group(1)) or "" if match else ""
    match = re.search(r"(?i)info\s*hash[^0-9a-z]{0,100}([0-9a-f]{40})", page)
    return (_magnet(match.group(1), "audiobook"), match.group(1).lower()) if match else ("", "")


async def audiobookbay(query: str, limit: int, category: str = "") -> list[dict]:
    """AudioBookBay: audiobook torrents; the magnet is on each result's page."""
    async def attempt(base):
        r = await http(f"{base}/?s={quote(query)}")
        if 'class="post"' not in r.text and "Nothing was found" not in r.text:
            raise RuntimeError("not an AudioBookBay results page")
        return base, r.text
    base, page = await mirrors.call("audiobookbay", ["https://audiobookbay.lu", "https://audiobookbay.is"], {}, attempt)
    out = []
    for post in page.split('<div class="post">')[1:limit + 1]:
        link = re.search(r'(?s)class="postTitle"><h2><a href="([^"]+)"[^>]*>(.*?)</a>', post)
        if not link:
            continue
        posted = re.search(r"Posted: [^<]*?(\d{4})", post)
        fmt = re.search(r"Format: <span[^>]*>([^<]+)", post)
        size = re.search(r"File Size: <span[^>]*>([^<]+)</span>\s*(\w+)", post)
        language = re.search(r"Language: ([^<]+)", post)
        out.append({"source": "audiobookbay", "title": _text(link.group(2)), "seeders": 0,
                    "size": f"{size.group(1)} {size.group(2)}" if size else "", "year": posted.group(1) if posted else "",
                    "info": " · ".join(x.group(1).strip() for x in (fmt, language) if x),
                    "url": link.group(1) if link.group(1).startswith("http") else base + link.group(1)})
    details = await asyncio.gather(*(_audiobookbay_detail(r["url"]) for r in out[:AUDIOBOOKBAY_DETAILS]))
    for row, (magnet, hexhash) in zip(out, details):
        row["magnet"], row["hash"] = magnet, hexhash
    return out


ARCHIVE_FILTERS = {"audiobooks": "mediatype:audio AND (subject:audiobook OR collection:librivoxaudio)",
                   "music": "mediatype:audio",
                   "software": "mediatype:software", "games": "mediatype:software", "books": "mediatype:texts"}


async def archive_org(query: str, limit: int, category: str = "") -> list[dict]:
    """Internet Archive: public-domain and preserved books, audio, live concerts and old
    software/DOS games, most popular first."""
    kind = ARCHIVE_FILTERS.get(category, "")
    q = f"title:({query})" + (f" AND {kind}" if kind else "")
    r = await http(f"https://archive.org/advancedsearch.php?q={quote(q)}&fl[]=identifier&fl[]=title&fl[]=year"
                   f"&fl[]=creator&fl[]=mediatype&fl[]=downloads&sort[]=downloads+desc&rows={limit}&output=json")
    out = []
    for d in r.json()["response"]["docs"]:
        creator = d.get("creator")
        out.append({"source": "archive.org", "title": str(d.get("title", d["identifier"])), "size": "", "seeders": 0,
                    "year": str(d.get("year") or ""),
                    "info": " · ".join(str(x) for x in (creator[0] if isinstance(creator, list) else creator,
                                                        d.get("mediatype"), f"{d.get('downloads', 0)} downloads") if x),
                    "url": f"https://archive.org/details/{d['identifier']}"})
    return out


async def homebrew(query: str, limit: int, category: str = "") -> list[dict]:
    """Homebrew's formula and cask indexes, with copyable install commands."""
    formula, cask = await asyncio.gather(
        _json_index("https://formulae.brew.sh/api/formula.json"),
        _json_index("https://formulae.brew.sh/api/cask.json"))
    words = query.lower().split()
    ranked = []
    for data, is_cask in ((formula, False), (cask, True)):
        for item in data:
            token = item.get("token") if is_cask else item.get("name")
            if not token:
                continue
            names = item.get("name") if is_cask else [item.get("full_name") or token]
            title = names[0] if isinstance(names, list) and names else token
            aliases = item.get("old_tokens" if is_cask else "aliases") or []
            haystack = " ".join([token, title, *aliases, item.get("desc") or ""]).lower()
            if not all(word in haystack for word in words):
                continue
            command = f"brew install {'--cask ' if is_cask else ''}{token}"
            kind = "cask" if is_cask else "formula"
            version = item.get("version")
            version = version.get("stable") if isinstance(version, dict) else version
            row = {"source": f"homebrew/{kind}", "title": title, "size": "", "seeders": 0,
                   "year": "", "info": " · ".join(x for x in (item.get("desc"), version, command) if x),
                   "url": f"https://formulae.brew.sh/{kind}/{token}"}
            ranked.append(((token.lower() != query.lower(), not token.lower().startswith(query.lower()), token), row))
    return [row for _, row in sorted(ranked, key=lambda pair: pair[0])[:limit]]


async def winget(query: str, limit: int, category: str = "") -> list[dict]:
    """The keyless winget.run index of microsoft/winget-pkgs manifests."""
    r = await http(f"https://api.winget.run/v2/packages?query={quote(query)}&limit={limit}")
    out = []
    for p in r.json().get("Packages", [])[:limit]:
        latest = p.get("Latest") or {}
        versions = p.get("Versions") or []
        out.append({"source": "winget", "title": latest.get("Name") or p["Id"], "size": "", "seeders": 0,
                    "year": (p.get("UpdatedAt") or "")[:4],
                    "info": " · ".join(str(x) for x in (latest.get("Publisher"), latest.get("Description"),
                                                        versions and f"version {versions[0]}",
                                                        f"winget install --id {p['Id']}") if x),
                    "url": f"https://winget.run/pkg/{p['Id'].replace('.', '/')}"})
    return out


async def chocolatey(query: str, limit: int, category: str = "") -> list[dict]:
    """Chocolatey community packages through its public OData search feed."""
    url = ("https://community.chocolatey.org/api/v2/Search()?$filter=IsLatestVersion&"
           f"searchTerm='{quote(query)}'&targetFramework=''&includePrerelease=false&$skip=0&$top={limit}")
    r = await http(url)
    out = []
    for entry in re.findall(r"<entry>(.*?)</entry>", r.text, re.DOTALL):
        title = re.search(r"<title[^>]*>(.*?)</title>", entry, re.DOTALL)
        summary = re.search(r"<summary[^>]*>(.*?)</summary>", entry, re.DOTALL)
        package = _text(title.group(1)) if title else ""
        version = re.search(r"<d:Version>([^<]+)", entry)
        if not package:
            continue
        out.append({"source": "chocolatey", "title": package, "size": "", "seeders": 0,
                    "year": _rss_tag(entry, "updated")[:4],
                    "info": " · ".join(x for x in (_text(summary.group(1)) if summary else "",
                                                   version.group(1) if version else "",
                                                   f"choco install {package}") if x),
                    "url": f"https://community.chocolatey.org/packages/{package}"})
    return out


async def fdroid(query: str, limit: int, category: str = "") -> list[dict]:
    """F-Droid's signed-repository JSON index of free Android applications."""
    data = await _json_index("https://f-droid.org/repo/index-v2.json", timeout=45)
    words = query.lower().split()
    ranked = []
    for package, item in data.get("packages", {}).items():
        metadata = item.get("metadata") or {}
        names, summaries = metadata.get("name") or {}, metadata.get("summary") or {}
        title = names.get("en-US") or names.get("en-GB") or next(iter(names.values()), package)
        summary = summaries.get("en-US") or summaries.get("en-GB") or next(iter(summaries.values()), "")
        haystack = f"{package} {title} {summary}".lower()
        if not all(word in haystack for word in words):
            continue
        row = {"source": "fdroid", "title": title, "size": "", "seeders": 0,
               "year": time.strftime("%Y", time.gmtime((metadata.get("lastUpdated") or 0) / 1000)),
               "info": " · ".join(x for x in (summary, package, f"Install {package} with F-Droid") if x),
               "url": f"https://f-droid.org/packages/{package}/"}
        ranked.append(((title.lower() != query.lower(), not title.lower().startswith(query.lower()), title), row))
    return [row for _, row in sorted(ranked, key=lambda pair: pair[0])[:limit]]


async def flathub(query: str, limit: int, category: str = "") -> list[dict]:
    """Flathub's public application search API."""
    r = await http("https://flathub.org/api/v2/search", {"query": query, "filters": []})
    out = []
    for app in r.json().get("hits", [])[:limit]:
        package = app.get("app_id") or app.get("id", "").replace("_", ".")
        out.append({"source": "flathub", "title": app.get("name") or package, "size": "", "seeders": 0,
                    "year": "", "info": " · ".join(x for x in (app.get("summary"), app.get("developer_name"),
                                                               f"flatpak install flathub {package}") if x),
                    "url": f"https://flathub.org/apps/{package}"})
    return out


async def snapcraft(query: str, limit: int, category: str = "") -> list[dict]:
    """Snapcraft's public find API (the device-series header is required)."""
    r = await http(f"https://api.snapcraft.io/v2/snaps/find?q={quote(query)}",
                   headers={"Snap-Device-Series": "16"})
    out = []
    for snap in r.json().get("results", [])[:limit]:
        name = snap.get("name", "")
        meta = snap.get("snap") or {}
        out.append({"source": "snapcraft", "title": meta.get("title") or name, "size": "", "seeders": 0,
                    "year": "", "info": " · ".join(x for x in (meta.get("summary"),
                                                               f"snap install {name}") if x),
                    "url": f"https://snapcraft.io/{name}"})
    return out


async def googleplay(query: str, limit: int, category: str = "") -> list[dict]:
    """Google Play's public Android-app search and details links."""
    r = await http(f"https://play.google.com/store/search?q={quote(query)}&c=apps&hl=en&gl=US", timeout=20)
    out = []
    for card in r.text.split('<a href="/store/apps/details?id=')[1:]:
        package = re.match(r"([^&\"]+)", card)
        title = re.search(r'aria-label="([^"]+)"', card)
        if not package or not title:
            continue
        package = package.group(1)
        developer = re.search(r'class="LbQbAe">(.*?)</div>', card, re.DOTALL)
        summary = re.search(r'class="omXQ6c">(.*?)</div>', card, re.DOTALL)
        price = re.search(r'itemprop="price" content="([^"]+)"', card)
        out.append({"source": "googleplay", "title": htmllib.unescape(title.group(1)), "size": "", "seeders": 0,
                    "year": "", "info": " · ".join(x for x in (_text(developer.group(1)) if developer else "",
                                                               _text(summary.group(1)) if summary else "",
                                                               price.group(1) if price else "",
                                                               "Install from Google Play") if x),
                    "url": f"https://play.google.com/store/apps/details?id={package}"})
        if len(out) >= limit:
            break
    return out


async def apkmirror(query: str, limit: int, category: str = "") -> list[dict]:
    """APKMirror's public search; nocorrect avoids silently substituting an unrelated query."""
    r = await http(f"https://www.apkmirror.com/?post_type=app_release&searchtype=apk&s={quote(query)}&nocorrect=true",
                   timeout=20)
    out = []
    for card in r.text.split('class="appRow"')[1:]:
        link = re.search(r'class="appRowTitle[^"]*">\s*<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', card, re.DOTALL)
        if not link:
            continue
        developer = re.search(r'class="byDeveloper[^"]*">(.*?)</a>', card, re.DOTALL)
        url = htmllib.unescape(link.group(1))
        out.append({"source": "apkmirror", "title": _text(link.group(2)), "size": "", "seeders": 0,
                    "year": "", "info": " · ".join(x for x in (_text(developer.group(1)) if developer else "",
                                                               "Download APK from APKMirror") if x),
                    "url": url if url.startswith("http") else "https://www.apkmirror.com" + url})
        if len(out) >= limit:
            break
    return out


MOD_SITES = {"an1", "5play"}  # Android sites that mostly host modified builds (Netflix/licence checks removed)
MOD_APK_WARNING = "modified APK from a third-party site, not the publisher: it may be altered; scan it before installing"


async def an1(query: str, limit: int, category: str = "") -> list[dict]:
    """AN1: Android games and apps, often modified ("MOD, Unlocked") versions of paid or subscription titles."""
    r = await http(f"https://an1.com/index.php?do=search&subaction=search&story={quote(query)}", timeout=20)
    out = []
    for url, title in re.findall(r'<div class="name"><a href="(https://an1\.com/[^"]+)" title="([^"]+)"', r.text)[:limit]:
        title = htmllib.unescape(title)
        out.append({"source": "an1", "title": title, "size": "", "seeders": 0, "year": "", "url": url,
                    "info": "Android APK page on AN1",
                    **({"warnings": [MOD_APK_WARNING]} if re.search(r"\bmod\b|unlocked|premium", title, re.I) else {})})
    return out


async def fiveplay(query: str, limit: int, category: str = "") -> list[dict]:
    """5play: Android games and apps with original and modified APKs, newest versions."""
    r = await http(f"https://5play.org/index.php?do=search&subaction=search&story={quote(query)}", timeout=20)
    rows = re.findall(r'nx-app__title[^>]*><a href="(https://5play\.org/[^"]+)">([^<]+)</a>'
                      r'.*?nx-app__ver" title="([^"]*)"', r.text, re.DOTALL)
    return [{"source": "5play", "title": htmllib.unescape(title).strip(), "size": "", "seeders": 0, "year": "",
             "url": url, "info": " · ".join(x for x in (version, "Android APK page on 5play") if x),
             "warnings": [MOD_APK_WARNING]} for url, title, version in rows[:limit]]


STEAM_DETAILS = 5


async def _steam_price(appid: int) -> str:
    try:
        r = await http(f"https://store.steampowered.com/api/appdetails?appids={appid}&l=en&cc=US")
        data = r.json().get(str(appid), {})
    except Exception:  # noqa: BLE001 - search still has price and store metadata
        return ""
    game = data.get("data") or {} if data.get("success") else {}
    price = (game.get("price_overview") or {}).get("final_formatted", "")
    return "Free" if not price and game.get("is_free") else price


async def steam(query: str, limit: int, category: str = "") -> list[dict]:
    """Steam store search, enriched with appdetails prices and public review summaries."""
    listing, page = await asyncio.gather(
        http(f"https://store.steampowered.com/api/storesearch/?term={quote(query)}&l=en&cc=US"),
        http(f"https://store.steampowered.com/search/?term={quote(query)}&l=en&cc=US"), return_exceptions=True)
    if isinstance(listing, Exception):
        raise listing
    items = listing.json().get("items", [])[:limit]
    prices = await asyncio.gather(*(_steam_price(item["id"]) for item in items[:STEAM_DETAILS]))
    page_text = page.text if not isinstance(page, Exception) else ""
    out = []
    for i, item in enumerate(items):
        price = prices[i] if i < len(prices) else ""
        listed = item.get("price") or {}
        if not price and listed:
            price = f"{listed.get('currency', '')} {(listed.get('final') or 0) / 100:.2f}"
        parts = page_text.split(f'data-ds-appid="{item["id"]}"', 1)
        review = re.search(r'data-tooltip-html="([^"]+)"', parts[1][:5000]) if len(parts) > 1 else None
        reviews = _text(htmllib.unescape(review.group(1))).split("The review score")[0].strip() if review else ""
        out.append({"source": "steam", "title": item.get("name", ""), "size": "", "seeders": 0,
                    "year": "", "info": " · ".join(x for x in (price, reviews,
                                                               "Buy/install from the Steam store") if x),
                    "url": f"https://store.steampowered.com/app/{item['id']}/"})
    return out


# ---------------------------------------------------------------- catalogs

async def mangadex(query: str, limit: int, category: str = "") -> list[dict]:
    """MangaDex: manga, manhwa and manhua with free, legal chapter reading."""
    url = (f"https://api.mangadex.org/manga?title={quote(query)}&limit={limit}"
           "&order[relevance]=desc&contentRating[]=safe&contentRating[]=suggestive")
    try:  # a proof-of-work browser check: plain clients get an HTML wall, so read it in the agent Chrome
        text = await browser_text(url, settle=3, render_js="document.body.innerText")
        data = json.loads(text)
    except Exception as e:  # noqa: BLE001
        try:
            data = (await http(url)).json()
        except Exception:
            raise RuntimeError(f"MangaDex: {e}"[:160]) from e
    out = []
    for m in data.get("data", []):
        a = m["attributes"]
        title = a["title"].get("en") or next(iter(a["title"].values()), "")
        out.append({"source": "mangadex", "title": title, "size": "", "seeders": 0,
                    "year": str(a.get("year") or ""),
                    "info": f"{a.get('originalLanguage', '')} · {a.get('status', '')} · last ch. {a.get('lastChapter') or '?'}",
                    "url": f"https://mangadex.org/title/{m['id']}"})
    return out


ANILIST_QUERY = """query($q:String,$type:MediaType){Page(perPage:8){media(search:$q,type:$type,sort:SEARCH_MATCH){
  title{romaji english} format status startDate{year} episodes chapters averageScore siteUrl countryOfOrigin}}}"""


async def anilist(query: str, limit: int, category: str = "") -> list[dict]:
    """AniList: what an anime/manga/manhwa is called, how many episodes/chapters, status."""
    media_type = {"anime": "ANIME", "manga": "MANGA"}.get(category)
    r = await http("https://graphql.anilist.co", {"query": ANILIST_QUERY,
                                                   "variables": {"q": query, "type": media_type}})
    return [{"source": "anilist", "title": m["title"]["english"] or m["title"]["romaji"],
             "size": "", "seeders": 0, "year": str(m["startDate"]["year"] or ""),
             "info": " · ".join(str(x) for x in (m["title"]["romaji"], m["format"], m["countryOfOrigin"], m["status"],
                                                 f"{m['episodes']} eps" if m["episodes"] else "",
                                                 f"{m['chapters']} ch" if m["chapters"] else "",
                                                 f"score {m['averageScore']}" if m["averageScore"] else "") if x),
             "url": m["siteUrl"]}
            for m in r.json()["data"]["Page"]["media"][:limit]]


async def tvmaze(query: str, limit: int, category: str = "") -> list[dict]:
    """TVmaze: TV shows including K-dramas and other Asian dramas: network, status, where to watch."""
    r = await http(f"https://api.tvmaze.com/search/shows?q={quote(query)}")
    out = []
    for hit in r.json()[:limit]:
        s = hit["show"]
        network = (s.get("network") or s.get("webChannel") or {})
        out.append({"source": "tvmaze", "title": s["name"], "size": "", "seeders": 0,
                    "year": (s.get("premiered") or "")[:4],
                    "info": " · ".join(x for x in (s.get("language"), network.get("name"), s.get("status"),
                                                   ", ".join(s.get("genres", []))) if x),
                    "url": s.get("url", "")})
    return out


# ---------------------------------------------------------------- routing

# What a title is; everything else is where to get it.
async def imdb(query: str, limit: int, category: str = "") -> list[dict]:
    """movies.imdb, referenced at call time: movies imports media, so either can be imported first."""
    return await movies.imdb(query, limit, category)


CATALOGS = {"anilist", "mangadex", "mangaupdates", "tvmaze", "kuryana", "itunes", "imdb", "goodreads", "steam"}
SOURCES = {
    "books": [goodreads, libgen, annas_archive, zlibrary, openlibrary, gutenberg, knaben, x1337],
    "comics": [libgen, getcomics, annas_archive, zlibrary],
    "manga": [anilist, mangaupdates, mangadex, weebcentral, nyaa, libgen],
    "anime": [anilist, subsplease, animetosho, nyaa, knaben, torlink, torrentgalaxy, torlock, anilibria],
    "movies": [imdb, yts, knaben, piratebay, torrents_csv, limetorrents, x1337, torrentio, prowlarr, jackett, torlink,
               torrentgalaxy, torlock],
    "tv": [imdb, tvmaze, kuryana, eztv, kisskh, knaben, piratebay, torrents_csv, limetorrents, x1337, torrentio,
          prowlarr, jackett, torlink, torrentgalaxy, torlock],
    "subtitles": [opensubtitles],
    "audiobooks": [itunes, archive_org, audiobookbay],
    "music": [itunes, archive_org, knaben, limetorrents, torrentgalaxy, torlock, x1337],
    "podcasts": [itunes],
    "games": [steam, fitgirl, archive_org, torlink, xatab, onlinefix, knaben, piratebay, torrents_csv, nyaa,
              limetorrents, x1337, torrentgalaxy, torlock, prowlarr, jackett, an1, fiveplay],
    "software": [archive_org, knaben, piratebay, torrents_csv, nyaa, limetorrents, x1337, torrentgalaxy, torlock,
                 prowlarr, jackett, homebrew, winget, chocolatey, fdroid, flathub, snapcraft, itunes, googleplay,
                 apkmirror, an1, fiveplay],
    "magazines": [libgen, annas_archive],
    "torrents": [knaben, piratebay, torrents_csv, nyaa, limetorrents, x1337, prowlarr, jackett, torrentgalaxy, torlock],
    "hentai": [knaben, sukebei],
}
SOURCES["all"] = list(dict.fromkeys(f for fns in SOURCES.values() for f in fns))

_INTENT = [  # (pattern, category): the first match wins, most specific first
    (r"\bs\d{1,2}\s?e\d{1,3}\b|\bseason \d+ (?:complete|episode)", "tv"),
    (r"\b(?:epub|mobi|azw3?|djvu)\b", "books"),
    ((r"\b(?:repack|fitgirl|dodi|elamigos|kaoskrew|skidrow|codex|pc game|gog|ps[1-5]|psp|vita|xbox|x360|nsp|xci|"
      r"nintendo switch|wii)\b"), "games"),
    (r"\b(?:x?apks?|mod apk|ipa|exe|dmg|msi|iso|crack(?:ed)?|keygen|portable|activator)\b", "software"),
    (r"\b(?:1080p|720p|2160p|4k|blu-?ray|web-?dl|webrip|x26[45]|hevc|yify|yts)\b", "movies"),
    (r"\b(?:torrents?|magnet|seeders?)\b", "torrents"),
    (r"\b(?:free download|download free|download)\b", "all"),
]


_FORMAT_WORDS = r"\b(?:x?apks?|mod apk|free download|download free|for free|download|torrents?|magnet|latest version|full version)\b"
_CRACK_WORDS = r"\b(?:crack(?:ed)?|keygen|activator|setup|installer)\b"
_STOP = {"the", "and", "for", "with", "from", "of", "a", "an", "to", "in", "on", "by", "version", "pc", "android", "mod"}


def search_terms(query: str, category: str) -> str:
    """The query as sources should see it: words describing the file rather than naming it ("apk",
    "torrent", "free download"; "crack"/"setup" for software and games) removed, never down to nothing."""
    q = re.sub(_FORMAT_WORDS, " ", query, flags=re.I)
    if category in ("software", "games", "all", "torrents"):
        q = re.sub(_CRACK_WORDS, " ", q, flags=re.I)
    if category in ("books", "comics", "magazines", "manga", "audiobooks", "all"):
        q = re.sub(r"\b(?:e-?books?|epub|mobi|azw3?|pdf|djvu|fb2|cbz|cbr|kindle|audiobook|m4b)\b", " ", q, flags=re.I)
    q = re.sub(r"\s+", " ", q).strip(" -:|")
    return q or query


_ROMAN = {"ii": "2", "iii": "3", "iv": "4", "vi": "6", "vii": "7", "viii": "8", "ix": "9"}


def _words(text: str) -> set[str]:
    """Significant words: no stop words, Roman numerals as digits ("Part II" matches "part 2")."""
    words = (_ROMAN.get(w, w) for w in re.findall(r"\w+", text.lower()))
    return {w for w in words if (len(w) > 2 or w.isdigit()) and w not in _STOP}


def on_topic(rows: list[dict], query: str, category: str) -> list[dict]:
    """For software, games and torrents: only rows whose title carries the query's significant words
    (all of them for up to three, else 60%). Store searches and torrent indexes answer a
    query they can't match with unrelated popular items; films, shows and books keep alternate titles."""
    if category not in ("software", "games", "torrents"):
        return rows
    want = {w for w in _words(search_terms(query, category)) if not w.isdigit()}  # a sequel number alone matches anything
    if not want:
        return rows
    need = len(want) if len(want) <= 3 else max(3, -(-len(want) * 3 // 5))  # short names: every word; long: 60%
    return [r for r in rows if len(want & _words(r.get("title", ""))) >= need]


def flag_subscription_builds(rows: list[dict]) -> list[dict]:
    """Warn on Netflix Games builds (title "... NETFLIX", package com.netflix.NGP.*): they check for a Netflix
    membership at launch and stop working once the game leaves Netflix's catalogue."""
    for r in rows:
        text = f"{r.get('title', '')} {r.get('url', '')} {r.get('download', '')}"
        if r.get("source") in MOD_SITES or re.search(r"\bmod\b|unlocked", r.get("title", ""), re.I):
            continue  # mod sites repackage these builds with the Netflix check removed
        if re.search(r"\bnetflix\b|com\.netflix\.ngp", text, re.I) and "netflix" not in r.get("source", "").lower():
            r["warnings"] = [*r.get("warnings", []), ("Netflix Games build: needs an active Netflix membership and "
                                                      "stops working once the game leaves Netflix; prefer the "
                                                      "standalone store version")]
    return rows


def _plain(text: str) -> str:
    return " ".join(re.findall(r"\w+", text.lower()))


def phrase_first(rows: list[dict], query: str, category: str) -> list[dict]:
    """Rows whose title contains the searched name as a phrase first (stable otherwise): "the end of everything"
    puts "The End of Everything by Katie Mack" above "Don't Believe Everything You Think ... End of"."""
    phrase = _plain(search_terms(query, category))
    return sorted(rows, key=lambda r: phrase not in _plain(r.get("title", ""))) if phrase else rows


_SITE_KIND = [  # (url pattern, media category): pages that exist only for one kind of title
    ((r"goodreads\.com/(?:en/)?book/|openlibrary\.org/(?:works|books)/|kobo\.com/.*/ebook/|books\.google\.|"
     r"bookshop\.org/(?:p/)?books?/|thestorygraph\.com/books/|amazon\.[a-z.]+/.*(?:kindle|ebook)|"
     r"penguinrandomhouse\.com/books/|harpercollins\.|macmillan\.com/books|waterstones\.com/book/|"
     r"barnesandnoble\.com/w/|annas-archive\.|libgen\.|z-lib|thebookerprizes\.com/|theguardian\.com/books/|"
     r"nytimes\.com/.*/books/|wikipedia\.org/wiki/[^/]*_\((?:[^)]*_)?(?:novel|book|novella)\)|"
     r"kirkusreviews\.com/book-reviews/|publishersweekly\.com/978"), "books"),
    (r"imdb\.com/title/|letterboxd\.com/film/|rottentomatoes\.com/m/|themoviedb\.org/movie/", "movies"),
    (r"rottentomatoes\.com/tv/|themoviedb\.org/tv/|tvmaze\.com/shows/|thetvdb\.com/series/", "tv"),
    (r"myanimelist\.net/anime/|anilist\.co/anime/", "anime"),
    ((r"store\.steampowered\.com/app/|gog\.com/(?:en/)?game/|metacritic\.com/game/|igdb\.com/games/|"
     r"howlongtobeat\.com/game/"), "games"),
    ((r"play\.google\.com/store/apps/|apps\.apple\.com/|apkmirror\.com/apk/|f-droid\.org/(?:en/)?packages/|"
     r"alternativeto\.net/software/"), "software"),
]


def category_from_urls(urls: list[str], need: int = 2) -> str:
    """The media category most of these result URLs belong to (at least `need` of them; the same page from several
    engines counts each time, as agreement), or "": a title search whose top results are Goodreads and Kobo pages
    is a book, IMDb and Letterboxd a film, Steam a game."""
    counts: dict[str, int] = {}
    for url in urls:
        kind = next((k for pattern, k in _SITE_KIND if re.search(pattern, url, re.I)), "")
        if kind:
            counts[kind] = counts.get(kind, 0) + 1
    best = max(counts, key=counts.get, default="")
    return best if best and counts[best] >= need else ""


def query_platform(query: str) -> str:
    """The system a request names ("... that runs on android", "mac version", "ps4 iso"), or ""."""
    q = query.lower()
    for name, pattern in _PLATFORM_WORDS:
        if name == "windows":
            pattern = r"\bwin(?:dows)?\s?(?:7|8|10|11|xp)?\b|\bpc\b"  # "repack" or "x64" in a request say nothing
        if re.search(pattern, q):
            return name
    return ""


def download_category(query: str) -> str:
    """The media category a web query is really after ("red dead redemption apk" -> software), or "" when it
    doesn't look like a download. Web search never reaches torrent indexes or app stores; media_search does."""
    q = query.lower()
    return next((category for pattern, category in _INTENT if re.search(pattern, q)), "")


EPISODE_RE = re.compile(r"[\s\-_.]*(s\d{1,2}\s?e\d{1,3}|\d{1,2}x\d{1,3}|season\s*\d+\s*episode\s*\d+|episode\s*\d+)\b", re.I)

SEARCH_DEADLINE = 45  # seconds; a still-running source is left running for the cache, not cancelled
_pending: set[asyncio.Task] = set()  # keeps background tasks alive past search()'s return


async def _cached(fn, query: str, limit: int, category: str, platform: str = ""):
    key = (fn.__name__, query.lower(), limit, category, platform)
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
            ok = author and not re.search(r"\d|\[|english|book|pdf|epub", author, re.I) and len(author) < 60
            _md5_names[key] = f"{r['title']} - {author}".strip() if ok else r["title"].strip()
    trim(_md5_names, 500)
    return results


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
        task.add_done_callback(_pending.discard)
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
            key = r.get("hash") or r.get("md5") or r["url"] or r["title"]
            if key not in seen:
                seen.add(key)
                if not is_catalog and r.get("magnet"):
                    q = quality.classify(r.get("title", ""), _size_bytes(r.get("size", "")), runtime)
                    r["tier"], r["resolution"], r["is_cam"] = q["tier"], q["resolution"], q["is_cam"]
                    r["quality_label"] = q["label"]
                    r["warnings"] = r.get("warnings", []) + q["warnings"]
                (catalog if is_catalog else found).append(r)
    return catalog, found, seen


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


def dedupe_similar(items: list[dict], threshold: int = 90) -> list[dict]:
    """Collapse near-duplicate torrent results that _merge's exact hash/md5/url/title key
    missed (same release re-hashed and re-uploaded under a slightly different name). Only
    considers items with an infohash, bucketed by (year, season/episode, resolution) so
    different episodes, seasons or resolutions never merge; within a bucket, titles normalized
    and compared with rapidfuzz token_sort_ratio. Keeps the best-seeded copy and notes how many
    sources carried it."""
    other = [r for r in items if not r.get("hash")]
    buckets: dict[tuple, list[dict]] = {}
    for r in items:
        if not r.get("hash"):
            continue
        ep = re.search(r"\bs\d{1,2}e\d{1,3}\b", r.get("title", ""), re.IGNORECASE)
        buckets.setdefault((r.get("year", ""), ep.group(0).lower() if ep else "", r.get("resolution", "")),
                          []).append(r)
    kept = []
    for group in buckets.values():
        norm = [re.sub(r"\s+", " ", re.sub(r"[.\-_]+", " ", r["title"].lower())).strip() for r in group]
        used = [False] * len(group)
        for i, r in enumerate(group):
            if used[i]:
                continue
            dupes = [r]
            used[i] = True
            for j in range(i + 1, len(group)):
                if not used[j] and fuzz.token_sort_ratio(norm[i], norm[j]) >= threshold:
                    dupes.append(group[j])
                    used[j] = True
            best = max(dupes, key=lambda x: x.get("seeders", 0))
            if len(dupes) > 1:
                others = sorted({d["source"] for d in dupes} - {best["source"]})
                if others:
                    best["info"] = " · ".join(x for x in (best.get("info", ""), f"also on {', '.join(others)}") if x)
            kept.append(best)
    return other + kept


def _availability_rank(row: dict) -> tuple[int, int]:
    """Live magnets/seeded rows, then direct files/md5s, then usable package or store pages."""
    return (0 if row.get("magnet") or (row.get("seeders") or 0) > 0 else 1,
            0 if row.get("download") or row.get("md5") else 1)


async def search(query: str, category: str = "all", limit: int = 10, only: list[str] | None = None,
                 platform: str = "", fmt: str = "", min_mb: float = 0, max_mb: float = 0
                 ) -> tuple[list[dict], list[dict], list[str]]:
    """Fan out to every source for the category in parallel. If a movies/tv search comes back
    with nothing downloadable, retry with the year dropped and then an alternate title before
    giving up. Returns (catalog entries, downloadable results deduped, per-source notes)."""
    fns = [f for f in SOURCES.get(category, SOURCES["all"]) if not only or f.__name__ in only]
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

    if category in ("games", "software"):
        for row in found:
            if row.get("magnet") and row["source"].split("/")[0] not in {"fitgirl", "xatab", "onlinefix"}:
                row["warnings"] = row.get("warnings", []) + [
                    "unverified game/software torrent — scan it and prefer an official/store download"]

    found, catalog = flag_subscription_builds(on_topic(found, query, category)), on_topic(catalog, query, category)
    # Keep useful page/package/store URLs, but rank them below magnets, seeded rows and files.
    # Only truly empty rows are noise; dedicated metadata sources stay in the catalog section.
    found = [r for r in found
             if r.get("magnet") or r.get("download") or r.get("md5") or (r.get("seeders") or 0) > 0
             or (isinstance(r.get("url"), str) and r["url"].startswith(("http://", "https://")))]
    found = sorted(dedupe_similar(apply_filters(found, platform, fmt, min_mb, max_mb)), key=_availability_rank)
    if category in ("books", "comics", "magazines", "audiobooks"):
        found = phrase_first(found, query, category)
    return catalog, found, notes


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
        if r.get("magnet"):  # the hash is enough for media_download; the title is already above
            out += f"\n  {r['magnet'].split('&')[0]}"
        if r.get("download"):
            out += f"\n  download: {r['download']}"
        if r.get("md5"):
            out += f"\n  md5: {r['md5']} (book_download)"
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
        if secondary:
            more = f"\n({len(secondary) - limit} more)" if len(secondary) > limit else ""
            parts.append("STORES, APK AND DOWNLOAD PAGES:\n" + "\n".join(line(r) for r in secondary[:limit]) + more)
    if cinema:
        parts.append("Cinema recordings (low quality, filmed in a theatre):\n"
                      + "\n".join(line(r) for r in cinema[:limit]))
    return "\n\n".join(parts)


"""Z-Library download, in the agent Chrome (DiamWall blocks plain clients).

Without an account the site's own Download button starts the file; with ZLIB_EMAIL / ZLIB_PASSWORD the
official eapi (login, then /eapi/book/<id>/<hash>/file) is used from inside the browser tab so the browser
check's cookies go with it. Either way the bytes come back through the browser, so book_download saves them.
"""

_ZLIB_LOGIN_JS = """async ([email, password]) => {
    const r = await fetch("/eapi/user/login", {method: "POST", body: new URLSearchParams({email, password})});
    const j = await r.json(); return {ok: !!j.success, error: j.error || "", id: j.user && j.user.id};
}"""


async def _zlib_logged_in(page) -> bool:
    if not os.environ.get("ZLIB_EMAIL") or not os.environ.get("ZLIB_PASSWORD"):
        return False
    if await page.evaluate("() => !document.querySelector('a[href*=\"/login\"], a[href*=\"log-in\"]')"):
        return True  # the browser still holds the session from an earlier login
    got = await page.evaluate(_ZLIB_LOGIN_JS, [os.environ["ZLIB_EMAIL"], os.environ["ZLIB_PASSWORD"]])
    if not got["ok"]:
        raise RuntimeError(f"Z-Library login failed: {got['error'] or 'unknown error'}"[:160])
    await page.reload(wait_until="commit")
    await asyncio.sleep(4)
    return True


def urlhash(href: str) -> str:
    """The hash in a Z-Library book URL (/book/<hash>/<slug>.html): the page needs it, the eapi used terms_hash."""
    m = re.search(r"/book/([A-Za-z0-9]+)/", href or "")
    return m.group(1) if m else ""


async def _zlib_download(ident: str, url_hash_: str, save_to: Path, want_md5: str = ""):
    """One Z-Library book, saved as a user would: open its page in the agent Chrome, click the site's own
    download link, and take the file the browser receives. Needs the free account (ZLIB_EMAIL /
    ZLIB_PASSWORD) the first time; the browser keeps the session after that."""
    import chrome

    base = ZLIB_SEEDS[0]
    url = f"{base}/book/{url_hash_}/{ident}.html"
    async with chrome.browser() as b:
        page = await chrome.open_tab(b)
        try:
            await chrome.goto(page, url, timeout=40)
            if not await _zlib_logged_in(page):
                raise RuntimeError("Z-Library needs the free account: set ZLIB_EMAIL and ZLIB_PASSWORD")
            link = await page.evaluate("() => { const a = document.querySelector('a[href^=\"/dl/\"]'); return a ? a.href : ''; }")
            if not link:
                raise RuntimeError("no download link on the book's page (daily limit reached?)")
            async with page.expect_download(timeout=300_000) as info:
                await page.evaluate("u => { location.href = u; }", link)
            dl = await info.value
            save_to.unlink(missing_ok=True)
            name = re.sub(r"\s*\([^)]*z-lib(?:rary)?[^)]*\)\s*", " ", dl.suggested_filename).strip()  # site's suffix
            await dl.save_as(str(save_to))
            await page.evaluate("() => 1")  # let the browser finish the transfer before the tab closes
        finally:
            await page.close()
    return _Resp(name, "", save_to.read_bytes(), want_md5, save_to)


class _Resp:
    """The parts of a response save_download reads, for a file the browser already saved."""
    def __init__(self, name: str, content_type: str, content: bytes, want_md5: str = "", temp_path: Path | None = None):
        self.headers = {"content-disposition": f'attachment; filename="{name}"' if name else "",
                        "content-type": content_type}
        self.content, self.temp_path = content, temp_path
        self.md5 = hashlib.md5(content).hexdigest()  # noqa: S324 - the file's id, not a security hash
        if want_md5 and self.md5 != want_md5.lower():
            raise RuntimeError(f"Z-Library has another file under this md5 ({self.md5})")


async def _zlib_by_md5(md5: str) -> tuple[str, str]:
    """A Z-Library book id/hash for a file md5: the site no longer shows md5s, so search Anna's-style
    is impossible; we look the md5 up through Anna's (its rows carry both) and otherwise give up."""
    raise RuntimeError("Z-Library cannot be searched by md5; download from Anna's Archive or LibGen instead")


async def book_download(md5: str, save_dir: str) -> str:
    """Download a book/comic/paper: by md5 (LibGen, then Anna's Archive in the agent Chrome: free slow
    servers, or the members' API with ANNAS_SECRET_KEY), or by a Z-Library key ("id/hash" from a search
    row), saved through the agent Chrome with the free Z-Library account."""
    folder = Path(save_dir).expanduser()
    folder.mkdir(parents=True, exist_ok=True)
    if "/" in md5:  # a Z-Library row: id/terms_hash/url_hash, read in the agent Chrome
        ident, _, url_hash_ = md5.split("/", 2)
        part = folder / f".{ident}.part"
        return save_download(await _zlib_download(ident, url_hash_, part), md5, save_dir)
    part = folder / f".{md5}.part"  # the download streams here, then save_download moves it into place
    try:
        routes = [("LibGen", _libgen_file)]
        if os.environ.get("CHROME_CDP_URL"):
            routes.append(("Anna's Archive", _annas_file))
        errors = []
        for name, route in routes:
            try:
                return save_download(await route(md5, part), md5, save_dir)  # md5-checked, so a wrong file fails over
            except Exception as e:  # noqa: BLE001 - try the next library
                errors.append(f"{name}: {e}"[:300])
                part.unlink(missing_ok=True)
        hints = [h for env, h in (("CHROME_CDP_URL", "set CHROME_CDP_URL to also try Anna's Archive"),)
                 if not os.environ.get(env)]
        raise RuntimeError("; ".join(errors) + (f". ({'; '.join(hints)})" if hints else ""))
    finally:
        part.unlink(missing_ok=True)  # our own partial file, left only if something failed


async def _libgen_file(md5: str, save_to: Path):
    async def attempt(base):
        page = await http(f"{base}/ads.php?md5={md5}")
        link = re.search(r'href="(get\.php\?md5=[0-9a-f]{32}&(?:amp;)?key=\w+)"', page.text)
        if not link:
            raise RuntimeError("no download link on the page")
        return await http(f"{base}/{htmllib.unescape(link.group(1))}", timeout=300, save_to=save_to)
    return await mirrors.call("libgen", ["https://libgen.li", "https://libgen.bz", "https://libgen.vg"],
                              {"slum": "libgen"}, attempt)


ANNAS_DOMAINS = ["https://annas-archive.pk", "https://annas-archive.gl", "https://annas-archive.gd"]
_ANNAS_URL = re.compile(r"https?://[^\s\"'<>]+")


async def _annas_file(md5: str, save_to: Path):
    """Anna's Archive: the members' fast-download API when ANNAS_SECRET_KEY is set, else a free
    "slow partner server" read in the agent Chrome (DDoS-Guard and a ~45 s countdown need a real
    browser), trying up to three partner servers."""
    import chrome  # the agent Chrome; imported here because chrome.py is optional at import time

    key = os.environ.get("ANNAS_SECRET_KEY", "").strip()

    async def attempt(base):
        if key:  # members' API first; any failure (expired, over quota, down) falls to the free route
            try:
                async with chrome.session(f"{base}/account", settle=2) as page:  # past DDoS-Guard once
                    data = await page.evaluate("async u => (await fetch(u)).json()",
                                               f"/dyn/api/fast_download.json?md5={md5}&key={quote(key)}")
                if not data.get("download_url"):
                    raise RuntimeError(data.get("error") or "no download_url")
                return await _annas_get(data["download_url"], save_to)
            except Exception as e:  # noqa: BLE001
                errors.append(f"fast API: {e}"[:120])
        for server in range(3):
            try:
                link = await _annas_slow_link(base, md5, server)
                return await _annas_get(link, save_to)
            except Exception as e:  # noqa: BLE001 - busy or broken partner server: try the next one
                errors.append(f"slow server {server}: {e}"[:120])
        raise RuntimeError("; ".join(errors[-3:]))
    errors: list[str] = []
    return await mirrors.call("annas-archive-dl", ANNAS_DOMAINS, {"slum": "annas-archive"}, attempt)


async def _annas_slow_link(base: str, md5: str, server: int, wait: int = 120) -> str:
    """Open a slow_download page in a background tab, wait out its countdown (the page reloads
    through a browser check once), and return the partner server's file URL."""
    import chrome

    async with chrome.session(f"{base}/slow_download/{md5}/0/{server}", settle=2, timeout=40) as page:
        end = time.monotonic() + wait
        while time.monotonic() < end:
            try:
                text = await page.evaluate("document.body ? document.body.innerText : ''")
            except Exception:  # noqa: BLE001 - mid-navigation after the countdown
                text = ""
            for url in _ANNAS_URL.findall(text.replace("copyhttp", "copy http")):
                if md5 in url and "annas-archive" not in url:
                    return url
            if re.search(r"no more slow downloads|too many|daily limit", text, re.IGNORECASE):
                raise RuntimeError("partner server busy or limit reached")
            await asyncio.sleep(3)
    raise RuntimeError(f"no download link after {wait} s")


async def _annas_get(url: str, save_to: Path, tries: int = 10):
    """Partner servers often cut a download partway (Anna's FAQ says so), so resume with Range
    requests until the file is complete, then hash it for save_download's md5 check."""
    await fetch.check_url(url)  # the link names a partner server; never let it point inside this network
    save_to.unlink(missing_ok=True)
    headers = None
    for n in range(tries):
        have = save_to.stat().st_size if save_to.exists() else 0
        try:
            async with AsyncSession() as s, s.stream("GET", url, timeout=600, impersonate="chrome",
                                                     headers={"Range": f"bytes={have}-"} if have else {}) as r:
                if r.status_code == 416:  # nothing left to send: the file is complete
                    break
                if r.status_code >= 400 or "text/html" in r.headers.get("content-type", "").lower():
                    raise RuntimeError(f"HTTP {r.status_code}")
                if have and r.status_code != 206:  # the server ignored Range: start again
                    save_to.unlink(missing_ok=True)
                headers = headers or r.headers
                with save_to.open("ab") as f:
                    async for chunk in r.aiter_content():
                        f.write(chunk)
                        if f.tell() > MAX_DOWNLOAD_BYTES:
                            raise RuntimeError("file over the size cap")
            break
        except RuntimeError:
            raise
        except Exception:  # a cut connection: resume from what arrived
            if n == tries - 1:
                raise
            await asyncio.sleep(3)
    digest = hashlib.md5()  # matching the md5 id of the file, not a security hash
    with save_to.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
    headers = dict(headers or {})
    name = unquote(urlparse(url).path.rsplit("/", 1)[-1])  # partner links end in the file's name
    if not headers.get("content-disposition") and "." in name:
        headers["content-disposition"] = f"attachment; filename*=UTF-8''{quote(name)}"
    return Download(200, headers, save_to, save_to.stat().st_size, digest.hexdigest())


MAX_DOWNLOAD_BYTES = 1024**3  # 1 GB; book/comic/paper files are never legitimately larger


_md5_names: dict[str, str] = {}  # md5 -> "Title - Author" from recent searches


def _file_stem(key: str) -> str:
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", _md5_names.get(key.lower(), "")).strip(" .")
    name = re.sub(r"\s+", " ", name)
    return re.sub(r"\s+", " ", name)[:120] or key.replace("/", "-")


_BOOK_MAGIC = [(0, b"%PDF", "pdf"), (60, b"BOOKMOBI", "mobi"), (0, b"AT&TFORM", "djvu"), (0, b"Rar!", "cbr"),
               (0, b"7z\xbc\xaf", "cb7")]


def _sniff_ext(head: bytes) -> str:
    """A book file's extension from its first bytes, for mirrors that send neither a file name nor a
    content type ("application/octet-stream"). "" when unknown."""
    if head.startswith(b"PK\x03\x04"):  # zip: an EPUB names its mimetype first; any other zip is a comic
        return "epub" if b"application/epub+zip" in head[:100] else "cbz"
    if b"<FictionBook" in head[:1000]:
        return "fb2"
    return next((ext for at, magic, ext in _BOOK_MAGIC if head[at:at + len(magic)] == magic), "")


def save_download(r, md5: str, save_dir: str) -> str:
    """Save a download under its Content-Disposition name, never outside save_dir and never
    over an existing file. Rejects an HTML response (a login/error page, not the file), a size
    over MAX_DOWNLOAD_BYTES, and content whose md5 doesn't match the one that was requested.
    r is a Download (already on disk, hashed while streaming) or a response with the body in memory."""
    streamed = isinstance(r, Download)
    if "text/html" in r.headers.get("content-type", "").lower():
        raise RuntimeError("got an HTML page instead of the file (login wall or dead link)")
    size = r.size if streamed else len(r.content)
    if size > MAX_DOWNLOAD_BYTES:
        raise RuntimeError(f"{size:,} bytes exceeds the {MAX_DOWNLOAD_BYTES:,} byte cap")
    digest = r.md5 if streamed else hashlib.md5(r.content).hexdigest()
    if re.fullmatch(r"[0-9a-f]{32}", md5) and digest != md5:  # a Z-Library row carries no md5: nothing to check
        raise RuntimeError(f"md5 mismatch: expected {md5}, got {digest}")
    header = Message()
    header["content-disposition"] = r.headers.get("content-disposition", "")
    name = Path(header.get_filename() or "").name  # get_filename decodes filename*=UTF-8''...
    if name.strip(". ") == "":
        if streamed:
            with r.path.open("rb") as f:
                head = f.read(1024)
        else:
            head = r.content[:1024]
        kind = r.headers.get("content-type", "").split("/")[-1].split(";")[0].strip()
        ext = _sniff_ext(head) or ("" if kind in ("", "octet-stream", "x-download", "force-download") else kind)
        name = f"{_file_stem(md5)}.{ext or 'bin'}"
    folder = Path(save_dir).expanduser()
    folder.mkdir(parents=True, exist_ok=True)
    path, n = folder / name, 1
    while path.exists():
        path, n = folder / f"{Path(name).stem} ({n}){Path(name).suffix}", n + 1
    if streamed:
        r.path.replace(path)
    else:
        path.write_bytes(r.content)
        if getattr(r, "temp_path", None):  # a file the browser saved first: remove that copy
            Path(r.temp_path).unlink(missing_ok=True)
    return f"saved {size:,} bytes to {path}"
