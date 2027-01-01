"""More torrent and file sites: general, regional, anime, Linux, audiobook and adult ones. Same shape as media_sources.py:
one small async function per site, query -> list of result dicts. See media.py for which category asks which site.

Many of these list no magnet in their results, only on each result's own page. Those pages are opened for the best few
(DETAILS); the others carry their page as `download`, and download(target=PAGE) finds the magnet there (direct.py)."""
import asyncio
import base64
import html as htmllib
import re
import time
from urllib.parse import quote, urljoin

import mirrors
from media_sources import (
    _magnet,
    _rss_tag,
    _size,
    _text,
    _try_hex_hash,
)
from net import html_page, http

DETAILS = 5  # results per site whose own page is opened for its magnet
DETAILS_WAIT = 12  # seconds for all of them; a slow one keeps its page as the download
_feeds: dict[str, tuple[float, str]] = {}


def _row(source: str, title: str, size: str = "", seeders=0, leechers=None, year: str = "", info: str = "",
         magnet: str = "", url: str = "", download: str = "", hexhash: str = "") -> dict:
    """One result. A magnet is cut down to hash and name (torrent.py adds trackers); a bad hash leaves it out."""
    if magnet and not hexhash:
        found = re.search(r"urn:btih:(\w+)", magnet)
        hexhash = found.group(1) if found else ""
    hexhash = _try_hex_hash(hexhash) if hexhash else None
    row = {"source": source, "title": title, "size": _tidy_size(size), "seeders": _int(seeders) or 0,
           "leechers": _int(leechers), "year": year, "info": info, "url": url}
    if hexhash:
        row.update(magnet=_magnet(hexhash, title), hash=hexhash)
    elif download:
        row["download"] = download
    return row


def _int(text) -> int | None:
    digits = re.sub(r"\D", "", str(text)) if text is not None else ""
    return int(digits) if digits else None


def _tidy_size(size: str) -> str:
    """"1.2Go", "8.39 mb", "3.1GiB", "498.02\xa0MB" -> the "1.2 GB" shape the rest of the code reads."""
    m = re.search(r"([\d.,]+)\s*([KMGT]?)i?[BOо]", size.replace("\xa0", " "), re.IGNORECASE)
    return f"{m.group(1).replace(',', '.')} {m.group(2).upper()}B" if m else ""


def _year(text: str) -> str:
    m = re.search(r"\b(?:19|20)\d{2}\b", text or "")
    return m.group(0) if m else ""


def _cells(row: str) -> list[str]:
    return [_text(c) for c in re.findall(r"<td[^>]*>(.*?)</td>", row, re.DOTALL)]


def _group(pattern: str, text: str) -> str:
    m = re.search(pattern, text, re.DOTALL)
    return m.group(1) if m else ""


def magnet_on(page: str) -> str:
    """The magnet a torrent's own page holds: a plain link, or base64 in a download button's data-link (BlueRoms)."""
    m = re.search(r"""magnet:\?xt=urn:btih:[^"'<>\s]+""", page)
    if m:
        return htmllib.unescape(m.group(0))
    for packed in re.findall(r'data-link="([A-Za-z0-9+/=]{40,})"', page):
        try:
            link = base64.b64decode(packed).decode("utf-8", "ignore")
        except ValueError:
            continue
        if link.startswith("magnet:?"):
            return link
    return ""


async def _with_magnets(rows: list[dict], cookies: dict | None = None) -> list[dict]:
    """Best-seeded first, with the magnet of the top few read from their own pages (each row's `url`)."""
    rows = sorted(rows, key=lambda r: -r["seeders"])

    async def fill(row: dict) -> None:
        try:
            page = await http(row["url"], cookies=cookies)
        except Exception:  # noqa: BLE001 - the row keeps its page as the download target
            return
        hexhash = _try_hex_hash(_group(r"urn:btih:(\w+)", magnet_on(page.text)))
        if hexhash:
            row.update(magnet=_magnet(hexhash, row["title"]), hash=hexhash)
            row.pop("download", None)
    tasks = [asyncio.ensure_future(fill(r)) for r in rows[:DETAILS]]
    if tasks:
        _, slow = await asyncio.wait(tasks, timeout=DETAILS_WAIT)
        for task in slow:
            task.cancel()
    return rows


async def _feed(url: str, seconds: int, read) -> str:
    """A site-wide list that has no search of its own, kept for `seconds` and filtered here."""
    hit = _feeds.get(url)
    if hit and time.time() - hit[0] < seconds:
        return hit[1]
    text = await read()
    _feeds[url] = (time.time(), text)
    return text


def _has_words(query: str, title: str) -> bool:
    return all(w in title.lower() for w in re.findall(r"\w+", query.lower()))


# ---------------------------------------------------------------- general indexes

RARBG_CATEGORY = {"movies": "Movies", "tv": "Tv", "anime": "Anime", "music": "Music", "software": "Apps",
                  "games": "Games", "books": "Books"}


async def therarbg(query: str, limit: int, category: str = "") -> list[dict]:
    """TheRARBG: a RARBG successor with films, TV, games, apps, music and books."""
    cat = RARBG_CATEGORY.get(category)
    age_gate = {"tgok": "1"}  # the cookie its "I agree" button sets

    async def attempt(base):
        r = await http(f"{base}/get-posts/keywords:{quote(query)}{f':category:{cat}' if cat else ''}/", cookies=age_gate)
        if "/get-posts/" not in r.text:
            raise RuntimeError("not a TheRARBG results page")
        return base, r.text
    base, page = await mirrors.call("therarbg", ["https://therarbg.com", "https://therarbg.to"], {}, attempt)
    out = []
    for tr in page.split("list-entry")[1:]:
        link = re.search(r'<a href="(/post-detail/[^"]+)"[^>]*>(.*?)</a>', tr, re.DOTALL)
        kind = _text(_group(r'<td class="k">(.*?)</td>', tr))
        if not link or "xxx" in kind.lower():
            continue
        out.append(_row("therarbg", _text(link.group(2)), _group(r'<td class="s">(.*?)</td>', tr),
                        _group(r'<td class="se">(.*?)</td>', tr), _group(r'<td class="le">(.*?)</td>', tr),
                        _group(r'<td class="d">(\d{4})', tr), kind, url=base + link.group(1), download=base + link.group(1)))
    return await _with_magnets(out[:limit], age_gate)


RUTOR_CATEGORY = {"movies": 1, "music": 2, "tv": 4, "games": 8, "software": 9, "anime": 10, "books": 11}


async def rutor(query: str, limit: int, category: str = "") -> list[dict]:
    """Rutor: a large Russian index, strong on games, software and films (titles often carry the English name too)."""
    async def attempt(base):
        r = await http(f"{base}/search/0/{RUTOR_CATEGORY.get(category, 0)}/010/2/{quote(query)}")
        if 'id="index"' not in r.text:
            raise RuntimeError("not a Rutor results page")
        return base, r.text
    base, page = await mirrors.call("rutor", ["https://rutor.info", "https://rutor.is"], {"prowlarr": "rutor"}, attempt)
    return _russian_rows(page, "rutor", base)[:limit]


def _russian_rows(page: str, source: str, base: str) -> list[dict]:
    """Rutor's results table, which XXXTracker copies: date, name with its magnet, size, green seeds and red leeches."""
    out = []
    for tr in re.findall(r'<tr class="(?:gai|tum)">(.*?)</tr>', page, re.DOTALL):
        link = re.search(r'<a href="(/torrent/[^"]+)">(.*?)</a>', tr, re.DOTALL)
        cells = _cells(tr)
        if not link or len(cells) < 3:
            continue
        out.append(_row(source, _text(link.group(2)), cells[-2], _text(_group(r'class="green">(.*?)</span>', tr)),
                        _text(_group(r'class="red">(.*?)</span>', tr)), _year(link.group(2)), "Russian site",
                        magnet=_group(r'href="(magnet:[^"]+)"', tr), url=base + link.group(1)))
    return out


MEGAPEER_CATEGORY = {"movies": 80, "tv": 6, "music": 94, "software": 29, "games": 28, "books": 52}


async def megapeer(query: str, limit: int, category: str = "") -> list[dict]:
    """MegaPeer: a Russian index of films, games, music, books and software."""
    base = "https://megapeer.vip"
    try:
        r = await http(f"{base}/browse.php?search={quote(query)}&age=&cat={MEGAPEER_CATEGORY.get(category, 0)}"
                       "&stype=0&sort=0&ascdesc=0")
    except RuntimeError as e:
        if "404" in str(e):  # its way of saying nothing was found
            return []
        raise
    out = []
    for tr in r.text.split('class="table_fon"')[1:]:
        link = re.search(r'<a href="(/torrent/[^"]+)"[^>]*>(.*?)</a>', tr, re.DOTALL)
        if not link:
            continue
        cells, peers = _cells(tr), re.findall(r"<font[^>]*>(\d+)</font>", tr)
        out.append(_row("megapeer", _text(link.group(2)), cells[-2] if len(cells) > 2 else "", *(peers + [0, 0])[:2],
                        _year(link.group(2)), "Russian site", url=base + link.group(1), download=base + link.group(1)))
    return await _with_magnets(out[:limit])


FRENCH_CATEGORY = {"movies": "films", "tv": "series", "music": "musique", "software": "logiciels", "games": "jeux-pc",
                   "books": "ebook"}


async def oxtorrent(query: str, limit: int, category: str = "") -> list[dict]:
    """OxTorrent: a French index of films, series, music, games and ebooks."""
    slug = FRENCH_CATEGORY.get(category)
    base = "https://oxtorrent.co"
    r = await http(f"{base}/recherche{f'/{slug}' if slug else ''}/{quote(query)}", timeout=25)
    return await _with_magnets(_french_rows(r.text, "oxtorrent", base, size=1, seeds=2)[:limit])


async def torrent9(query: str, limit: int, category: str = "") -> list[dict]:
    """Torrent9: a French index of films, series, music, games and ebooks."""
    slug = FRENCH_CATEGORY.get(category)

    async def attempt(base):
        r = await http(f"{base}/search_torrent{f'/{slug}' if slug else ''}/{quote(query)}.html", timeout=25)
        if "<table" not in r.text:
            raise RuntimeError("not a Torrent9 results page")
        return base, r.text
    base, page = await mirrors.call("torrent9", ["https://www6.torrent9.to"], {"prowlarr": "torrent9"}, attempt)
    return await _with_magnets(_french_rows(page, "torrent9", base, size=2, seeds=3)[:limit])


def _french_rows(page: str, source: str, base: str, size: int, seeds: int) -> list[dict]:
    out = []
    for tr in page.split("<tr")[1:]:
        link = re.search(r'<a [^>]*href="(/torrent/[^"]+)"[^>]*>(.*?)</a>', tr, re.DOTALL)
        cells = _cells(tr)
        if not link or len(cells) < seeds + 2:
            continue
        name = _text(link.group(2))
        out.append(_row(source, name, cells[size], cells[seeds], cells[seeds + 1], _year(name), "French site",
                        url=base + link.group(1), download=base + link.group(1)))
    return out


async def filemood(query: str, limit: int, category: str = "") -> list[dict]:
    """FileMood: an index built from the DHT, with every kind of file."""
    r = await http(f"https://filemood.com/result?q={quote(query)}+in%3Atitle")
    out = []
    for tr in r.text.split('class="dn-title"')[1:]:
        link = re.search(r'<a href="(/[^"]*-([0-9a-f]{40})\.html)"[^>]*>(.*?)</a>', tr, re.DOTALL)
        if not link:
            continue
        seeds, _, peers = _text(_group(r'class="dn-status">(.*?)</td>', tr)).partition("/")
        name = re.sub(r"\s+(?=[:,.)])", "", _text(link.group(3)))  # the site wraps each matched word in a tag
        out.append(_row("filemood", name, _text(_group(r'class="dn-size">(.*?)</td>', tr)), seeds, peers, _year(name),
                        hexhash=link.group(2), url="https://filemood.com" + link.group(1)))
    return out[:limit]


async def btsow(query: str, limit: int, category: str = "") -> list[dict]:
    """BTSOW: a DHT index (no seeder counts)."""
    r = await http("https://btsow.garden/bts/data/api/search", [{"search": query}, max(limit, 20), 1])
    out = []
    for t in r.json().get("data") or []:
        name = _text(t["name"].replace("<em>", "").replace("</em>", ""))
        out.append(_row("btsow", name, _size(t.get("size")), year=time.strftime("%Y", time.gmtime(t.get("lastUpdateTime") or 0)),
                        hexhash=t["hash"], url=f"https://btsow.garden/magnet/detail/{t['hash']}"))
    return out[:limit]


async def torrentkitty(query: str, limit: int, category: str = "") -> list[dict]:
    """TorrentKitty: a DHT index with many Chinese releases (no seeder counts; its sizes are often the torrent file's)."""
    async def attempt(base):
        r = await http(f"{base}/search/{quote(query)}")
        if "archiveResult" not in r.text:
            raise RuntimeError("not a TorrentKitty results page")
        return base, r.text
    base, page = await mirrors.call("torrentkitty", ["https://torrentkitty.tv", "https://www.torrentkitty.tv"],
                                    {"prowlarr": "torrentkitty"}, attempt)
    out = []
    for tr in page[page.find("archiveResult"):].split("<tr")[1:]:
        magnet = _group(r'href="(magnet:[^"]+)"', tr)
        if magnet:
            name = _text(_group(r'class="name">(.*?)</td>', tr))
            out.append(_row("torrentkitty", name, year=_group(r'class="date">(\d{4})', tr), magnet=magnet,
                            url=base + _group(r'href="(/information/\w+)"', tr)))
    return out[:limit]


# These four refuse scripted clients (a Cloudflare check) or are down at times; html_page tries the browsers too, and
# mirror_sweep.py looks for a domain that answers. media.py asks them only by name or when a search finds nothing.

async def bitsearch(query: str, limit: int, category: str = "") -> list[dict]:
    """BitSearch (formerly Solid Torrents): a DHT index with seeder counts."""
    async def attempt(base):
        return base, (await html_page(f"{base}/search?q={quote(query)}&sort=seeders", "magnet:?")).text
    base, page = await mirrors.call("bitsearch", ["https://bitsearch.eu", "https://bitsearch.to"], {}, attempt)
    out = []
    for card in re.split(r"(?=<h3[\s>])", page)[1:]:
        link, magnet = re.search(r'<a\s+href="([^"]*)"[^>]*>(.*?)</a>', card, re.DOTALL), _group(r'href="(magnet:[^"]+)"', card)
        if not link or not magnet:
            continue
        name = _text(link.group(2))
        out.append(_row("bitsearch", name, _group(r"<span>([\d.,]+\s*[KMGT]i?B)</span>", card),
                        _group(r"([\d,]+)\s*</span>\s*<span>\s*seeders", card),
                        _group(r"([\d,]+)\s*</span>\s*<span>\s*leechers", card), _year(name),
                        magnet=magnet, url=urljoin(base, link.group(1))))
    return out[:limit]


async def torrentdownload(query: str, limit: int, category: str = "") -> list[dict]:
    """TorrentDownload.info: a meta-index with the hash in each result's link."""
    async def attempt(base):
        return base, (await html_page(f"{base}/search?q={quote(query)}", "tt-name")).text
    base, page = await mirrors.call("torrentdownload", ["https://www.torrentdownload.info"],
                                    {"prowlarr": "torrentdownload"}, attempt)
    out = []
    for tr in page.split("<tr")[1:]:
        link = re.search(r'<a\s+href="(/([0-9A-Fa-f]{40})/[^"]*)"[^>]*>(.*?)</a>(.*?)</div>', tr, re.DOTALL)
        cells = _cells(tr)
        if not link or len(cells) < 5 or re.search("xxx|adult|porn", link.group(4), re.IGNORECASE):
            continue
        name = _text(link.group(3))
        out.append(_row("torrentdownload", name, cells[2], cells[3], cells[4], _year(name),
                        _text(link.group(4)).strip("» "), hexhash=link.group(2), url=base + link.group(1)))
    return out[:limit]


TORRENTDOWNLOADS_CATEGORY = {"anime": 1, "books": 2, "games": 3, "movies": 4, "music": 5, "software": 7, "tv": 8}


async def torrentdownloads(query: str, limit: int, category: str = "") -> list[dict]:
    """TorrentDownloads.pro: a general index; the magnet is on each result's page."""
    cat = TORRENTDOWNLOADS_CATEGORY.get(category, 0)

    async def attempt(base):
        return base, (await html_page(f"{base}/search/?s_cat={cat}&search={quote(query)}", "grey_bar3")).text
    base, page = await mirrors.call("torrentdownloads", ["https://www.torrentdownloads.pro", "https://torrentdownloads.pro"],
                                    {"prowlarr": "torrentdownloads"}, attempt)
    out = []
    for row in page.split("grey_bar3")[1:]:
        link = re.search(r'<a\s+href="(/torrent/\d+/[^"]*)"[^>]*>(.*?)</a>', row, re.DOTALL)
        if not link:
            continue
        spans = [_text(s) for s in re.findall(r"<span[^>]*>(.*?)</span>", row[link.end():], re.DOTALL)] + [""] * 4
        name = _text(link.group(2))
        out.append(_row("torrentdownloads", name, spans[3], spans[2], spans[1], _year(name), url=base + link.group(1),
                        download=base + link.group(1)))
    return await _with_magnets(out[:limit])


EXT_CATEGORY = {"movies": 1, "tv": 2, "music": 3, "games": 4, "software": 5, "books": 6, "anime": 7}


async def ext(query: str, limit: int, category: str = "") -> list[dict]:
    """EXT.to: a general index. Its pages give the magnet to a signed script call only, so results carry their page."""
    cat = EXT_CATEGORY.get(category)

    async def attempt(base):
        url = f"{base}/browse/?{f'cat={cat}&' if cat else ''}q={quote(query)}"
        return base, (await html_page(url, "torrent-title-link")).text
    base, page = await mirrors.call("ext", ["https://ext.to"], {}, attempt)
    out = []
    for tr in page.split("<tr")[1:]:
        link = re.search(r'<a\s+href="([^"]+)"\s+class="torrent-title-link"[^>]*>(.*?)</a>', tr, re.DOTALL)
        if not link or 'href="/xxx/"' in tr:
            continue
        cell = {k: _text(v) for k, v in re.findall(r'add-block">(\w+)</span>\s*<span[^>]*>(.*?)</span>', tr, re.DOTALL)}
        name = _text(link.group(2))
        out.append(_row("ext", name, cell.get("Size", ""), cell.get("Seeds"), cell.get("Leechs"), _year(name),
                        url=urljoin(base, link.group(1))))
    return out[:limit]


# ---------------------------------------------------------------- one kind of thing

async def blueroms(query: str, limit: int, category: str = "") -> list[dict]:
    """BlueRoms: games for retro and current consoles (Switch, PlayStation, Wii, DS...)."""
    base = "https://www.blueroms.ws"
    page = (await html_page(f"{base}/search?g=0&p=0&q={quote(query)}", "card-title", budget=140)).text
    out = []
    for card in page.split('class="card-title"')[1:]:
        link, name = _group(r'href="(/download/[^"]+)"', card), _text(_group(r"<a [^>]*>(.*?)</a>", card))
        if link and name:
            system = _text(_group(r"Platform:\s*</strong>\s*(.*?)</a>", card))
            out.append(_row("blueroms", f"{name} [{system}]", _group(r"Size:\s*</strong>\s*([^<]+)", card),
                            year=_year(_group(r"Release Date:\s*</strong>\s*([^<]+)", card)), info=system,
                            url=urljoin(base, _group(r'href="(/game/[^"]+)"', card)), download=urljoin(base, link)))
    return out[:limit]


async def linuxtracker(query: str, limit: int, category: str = "") -> list[dict]:
    """LinuxTracker: installation images of Linux distributions."""
    r = await http(f"https://linuxtracker.org/torrents/?q={quote(query)}")
    out = []
    for tr in r.text.split("<tr")[1:]:
        link = re.search(r'class="torrent-name" href="(/torrents/([0-9a-f]{40})/)">(.*?)</a>', tr, re.DOTALL)
        if link:
            out.append(_row("linuxtracker", _text(link.group(3)), _group(r'numeric muted-cell">(.*?)</td>', tr),
                            _text(_group(r'numeric seeds[^>]*>(.*?)</td>', tr)),
                            _text(_group(r'numeric leeches[^>]*>(.*?)</td>', tr)), _year(_text(tr)), "Linux",
                            hexhash=link.group(2), url="https://linuxtracker.org" + link.group(1)))
    return out[:limit]


async def distrowatch(query: str, limit: int, category: str = "") -> list[dict]:
    """DistroWatch: the official torrent files of every new Linux and BSD release. One list, no search, kept for 6 hours."""
    url = "https://distrowatch.com/dwres.php?resource=bittorrent"

    async def read():
        return (await html_page(url, 'class="torrent"')).text
    page = await _feed(url, 6 * 3600, read)
    rows = re.findall(r'<a href="(dwres/torrents/[^"]+)">([^<]+)\.torrent</a></td>\s*<td class="torrentdate"[^>]*>(\d{4})', page)
    return [_row("distrowatch", name, year=year, info="Linux/BSD, official image", url=url,
                 download=f"https://distrowatch.com/{link}") for link, name, year in rows if _has_words(query, name)][:limit]


async def showrss(query: str, limit: int, category: str = "") -> list[dict]:
    """showRSS: the newest TV episodes (its last hundred or so), as a feed filtered here."""
    url = "https://showrss.info/other/all.rss"

    async def read():
        return (await http(url)).text
    out = []
    for item in (await _feed(url, 600, read)).split("<item>")[1:]:
        title = _rss_tag(item, "title")
        if _has_words(query, title):
            out.append(_row("showrss", title, year=_rss_tag(item, "pubDate")[12:16], info="new episode",
                            magnet=_rss_tag(item, "link"), url="https://showrss.info/browse"))
    return out[:limit]


async def librivox(query: str, limit: int, category: str = "") -> list[dict]:
    """LibriVox: free audiobooks of public-domain books, read by volunteers (a zip of MP3s)."""
    api = "https://librivox.org/api/feed/audiobooks?format=json&extended=0"
    found = []
    for field in ("title", "author"):  # a miss answers HTTP 404
        try:
            r = await http(f"{api}&limit={limit}&{field}={quote(query if field == 'title' else query.split()[-1])}")
        except RuntimeError as e:
            if "404" in str(e):
                continue
            raise
        found = r.json()["books"]
        break
    out = []
    for b in found:
        author = ", ".join(f"{a.get('first_name', '')} {a.get('last_name', '')}".strip() for a in b.get("authors") or [])
        out.append(_row("librivox", f"{b['title']} - {author}" if author else b["title"], year=str(b.get("copyright_year") or ""),
                        info=f"audiobook · {b.get('language', '')} · {b.get('totaltime', '')}", url=b.get("url_librivox", ""),
                        download=(b.get("url_zip_file") or "").replace(" ", "%20")))
    return out


async def epublibre(query: str, limit: int, category: str = "") -> list[dict]:
    """EpubLibre: carefully made EPUBs in Spanish."""
    base = "https://epublibre.org"
    home = await http(base)
    token = _group(r'name="csrf_test_name" value="(\w+)"', home.text)
    r = await http(f"{base}/catalogo/index", form={"csrf_test_name": token, "bus": query}, cookies=dict(home.cookies))
    out = []
    for block in r.text.split('id="stk"')[1:]:
        link, name = _group(r'href="([^"]+/libro/detalle/\d+)"', block), _text(_group(r"<h1>(.*?)</h1>", block))
        if link and name:
            out.append(_row("epublibre", f"{name} - {_text(_group(r'<h2>(.*?)</h2>', block))}", info="EPUB · Spanish",
                            url=link, download=link))
    return await _with_magnets(out[:limit])


# ---------------------------------------------------------------- anime

async def nekobt(query: str, limit: int, category: str = "") -> list[dict]:
    """nekoBT: anime releases with their languages and quality checked."""
    r = await http(f"https://nekobt.to/api/v1/torrents/search?query={quote(query)}&limit={limit}")
    return [_row("nekobt", t["title"], _size(t.get("filesize")), t.get("seeders"), t.get("leechers"),
                 time.strftime("%Y", time.gmtime((t.get("uploaded_at") or 0) / 1000)), hexhash=t["infohash"],
                 url=f"https://nekobt.to/torrents/{t['id']}") for t in r.json()["data"]["results"]]


async def anirena(query: str, limit: int, category: str = "") -> list[dict]:
    """AniRena: anime, manga and Japanese music (as .torrent files)."""
    r = await http(f"https://www.anirena.com/rss?q={quote(query)}")
    out = []
    for item in r.text.split("<item>")[1:limit + 1]:
        kind, _, title = _rss_tag(item, "title").removeprefix("[").partition("] ")
        if "hentai" in kind.lower():
            continue
        out.append(_row("anirena", title, _group(r"Size: ([^|]+)", item), year=_rss_tag(item, "pubDate")[12:16], info=kind,
                        url=_rss_tag(item, "link"), download=_group(r'<enclosure url="([^"]+)"', item)))
    return out


TOKYOTOSHO_TYPE = {"anime": 1, "music": 2, "manga": 3}


async def tokyotoshokan(query: str, limit: int, category: str = "") -> list[dict]:
    """Tokyo Toshokan: a long-running list of Japanese media (anime, manga, music, raws)."""
    r = await http(f"https://www.tokyotosho.info/search.php?terms={quote(query)}&type={TOKYOTOSHO_TYPE.get(category, 0)}",
                   timeout=60)
    out = []
    for tr in r.text.split('<td rowspan="2">')[1:]:  # each result: two table rows
        magnet, link = _group(r'href="(magnet:[^"]+)"', tr), re.search(r'type="application/x-bittorrent" href="([^"]+)">(.*?)</a>', tr, re.DOTALL)
        kind = _group(r"sprite_cat-(\w+)", tr)
        if not link or kind in ("hanime", "hmanga", "hgame", "jav") or "e-hentai.org" in tr or "ehtracker.org" in tr:
            continue
        name = _text(re.sub(r'<span class="s">\s*</span>', "", link.group(2)))
        out.append(_row("tokyotoshokan", name, _group(r"Size: ([\d.]+\s*\w+)", tr), _text(_group(r"S: (.*?)</span>", tr)),
                        _text(_group(r"L: (.*?)</span>", tr)), _group(r"Date: (\d{4})", tr), kind, magnet=magnet,
                        url="https://www.tokyotosho.info/" + _group(r'href="(details\.php\?id=\d+)"', tr),
                        download=htmllib.unescape(link.group(1))))
    return out[:limit]


async def acgrip(query: str, limit: int, category: str = "") -> list[dict]:
    """ACG.RIP: anime with Chinese subtitles (as .torrent files)."""
    r = await http(f"https://acg.rip/.xml?term={quote(query)}")
    return [_row("acgrip", _rss_tag(item, "title"), _size(_rss_tag(item, "torrent:contentLength")),
                 year=_rss_tag(item, "pubDate")[12:16], info="Chinese subtitles", url=_rss_tag(item, "link"),
                 download=_group(r'<enclosure url="([^"]+)"', item)) for item in r.text.split("<item>")[1:limit + 1]]


async def bangumimoe(query: str, limit: int, category: str = "") -> list[dict]:
    """Bangumi.moe: anime with Chinese subtitles."""
    r = await http("https://bangumi.moe/api/v2/torrent/search", {"query": query})
    return [_row("bangumimoe", t["title"], t.get("size") or "", t.get("seeders"), t.get("leechers"),
                 (t.get("publish_time") or "")[:4], "Chinese subtitles", hexhash=t["infoHash"],
                 url=f"https://bangumi.moe/torrent/{t['_id']}") for t in r.json().get("torrents", [])[:limit] if t.get("infoHash")]


DMHY_SORT = {"anime": 2, "manga": 3, "music": 4, "tv": 6, "games": 9}


async def dmhy(query: str, limit: int, category: str = "") -> list[dict]:
    """DMHY: the main Chinese list of anime, manga, music and Japanese TV."""
    r = await http(f"https://share.dmhy.org/topics/list?keyword={quote(query)}&sort_id={DMHY_SORT.get(category, 0)}"
                   "&team_id=0&order=date-desc")
    out = []
    for tr in r.text.split("<tr")[1:]:
        link, cells = re.search(r'<a href="(/topics/view/[^"]+)"[^>]*>(.*?)</a>', tr, re.DOTALL), _cells(tr)
        if link and len(cells) > 6:
            out.append(_row("dmhy", _text(re.sub(r"</?span[^>]*>", "", link.group(2))), cells[4], cells[5], cells[6],
                            cells[0][:4], "Chinese site", magnet=_group(r'href="(magnet:[^"]+)"', tr),
                            url="https://share.dmhy.org" + link.group(1)))
    return out[:limit]


async def mikan(query: str, limit: int, category: str = "") -> list[dict]:
    """Mikan Project: anime with Chinese subtitles, by show."""
    r = await http(f"https://mikanani.me/Home/Search?searchstr={quote(query)}", timeout=25)
    out = []
    for tr in r.text.split("js-search-results-row")[1:limit + 1]:
        link, cells = re.search(r'<a href="(/Home/Episode/[^"]+)"[^>]*>(.*?)</a>', tr, re.DOTALL), _cells(tr)
        if link and len(cells) > 3:
            out.append(_row("mikan", _text(link.group(2)), cells[2], year=cells[3][:4], info="Chinese subtitles",
                            magnet=htmllib.unescape(_group(r'data-magnet="([^"]+)"', tr)),
                            url="https://mikanani.me" + link.group(1)))
    return out


# ---------------------------------------------------------------- adult (category "adult" only)

async def mypornclub(query: str, limit: int, category: str = "") -> list[dict]:
    """MyPorn Club: adult video torrents."""
    base = "https://myporn.club"
    r = await http(f"{base}/s/{quote(re.sub(r'\s+', '-', query))}/seeders")
    out = []
    for div in r.text.split("<div class='torrent_element'>")[1:]:
        link = re.search(r"<a href='(/t/\w+)[^']*'[^>]*title='([^']*)'", div)
        if link:
            out.append(_row("mypornclub", htmllib.unescape(link.group(2))[:150], _group(r"\[size\]:</span><span[^>]*>(.*?)</span>", div),
                            _group(r"teiv_seeders'>(.*?)</span>", div), _group(r"teiv_leechers'>(.*?)</span>", div),
                            url=base + link.group(1), download=base + link.group(1)))
    return await _with_magnets(out[:limit])


async def xxxclub(query: str, limit: int, category: str = "") -> list[dict]:
    """XXXClub: adult video torrents."""
    r = await html_page(f"https://xxxclub.to/torrents/search/all/{quote(query)}", 'class="siz')
    out = []
    for li in r.text.split("<li")[1:]:
        link = re.search(r'<a href="(/torrents/details/[^"]+)"[^>]*id="#i([0-9a-f]{40})"[^>]*>(.*?)</a>', li, re.DOTALL)
        if link:
            out.append(_row("xxxclub", _text(re.sub(r"</?mark>", "", link.group(3))), _group(r'class="siz[^>]*>(.*?)</span>', li),
                            _group(r'class="see[^>]*>(.*?)</span>', li), _group(r'class="lee[^>]*>(.*?)</span>', li),
                            _year(_group(r'class="adde[^>]*>(.*?)</span>', li)), hexhash=link.group(2),
                            url="https://xxxclub.to" + link.group(1)))
    return out[:limit]


async def xxxtracker(query: str, limit: int, category: str = "") -> list[dict]:
    """XXXTracker: a Russian site of adult videos."""
    r = await http(f"https://xxxtor.com/b.php?search={quote(query)}", timeout=30)
    return _russian_rows(r.text, "xxxtracker", "https://xxxtor.com")[:limit]


async def zeromagnet(query: str, limit: int, category: str = "") -> list[dict]:
    """0Magnet: an index of mostly adult files (no seeder counts)."""
    base = "https://9mag.net"
    r = await http(f"{base}/search?q={quote(query)}")
    out = []
    for tr in r.text.split('<td class="result-title">')[1:limit + 1]:
        link = re.search(r'<a href="(/[^"]+)">(.*?)</a>', tr, re.DOTALL)
        if link:
            url = base + link.group(1)
            out.append(_row("zeromagnet", _text(re.sub(r"</?mark>", "", link.group(2))), _group(r"<div>([\d.]+\s*\w+)</div>", tr),
                            year=_group(r'result-date">(\d{4})', tr), url=url, download=url))
    return await _with_magnets(out)


async def u3c3(query: str, limit: int, category: str = "") -> list[dict]:
    """U3C3: a Chinese list of adult videos and comics."""
    base = "https://u3c3.com"
    tokens = re.findall(r'var nmefafej = "(\w+)"', (await http(base)).text)  # the search form sends it along
    if not tokens:
        raise RuntimeError("its search token is gone from the home page")
    r = await http(f"{base}/?search2={tokens[-1]}&search={quote(query)}")
    out = []
    for tr in r.text.split('<tr class="default">')[1:]:
        link, cells = re.search(r'<a href="(/view\?id=\w+)" title="([^"]*)"', tr), _cells(tr)
        if link and len(cells) > 4:  # rows without a /view link are advertisements
            out.append(_row("u3c3", htmllib.unescape(link.group(2)), cells[3], year=cells[4][:4], info=_group(r'title="([^"]*)"', tr),
                            magnet=_group(r'href="(magnet:[^"]+)"', tr), url=base + link.group(1)))
    return out[:limit]


GENERAL = [therarbg, rutor, filemood]
REGIONAL = [megapeer, oxtorrent, torrent9, btsow, torrentkitty]
HARD = [bitsearch, torrentdownload, torrentdownloads, ext]
CHINESE_ANIME = [acgrip, bangumimoe, dmhy, mikan]
ADULT = [mypornclub, xxxclub, xxxtracker, zeromagnet, u3c3]
