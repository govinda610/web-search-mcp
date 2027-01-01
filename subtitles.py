"""Subtitles in many languages from 21 sites, matched to a film, an episode or a video file on this computer.

media_search(category="subtitles", language="fr", query="breaking bad s05e14") asks every site that has that language. Each
site is one small async function, as in media_sources.py; its results carry a target such as "sub:yifysubtitles/..." and
download(target=...) saves the subtitle as UTF-8 text. A query that is the path of a video file also searches by the file's
OpenSubtitles hash (an exact match for that very file), and the subtitle is saved next to the video under its name."""
import asyncio
import contextvars
import functools
import hashlib
import html as htmllib
import io
import re
import shutil
import struct
import subprocess
import tempfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlencode, urljoin

import profiles
from media_sources import _rss_tag, _text
from net import http
from torrent_sites import _cells, _feed, _group, _int

LANGUAGE = contextvars.ContextVar("subtitle_language", default="en")  # "en" or "en,fr"; set by media.search
PAGES = 3  # title or release pages a site may be asked for per search
MAX_FILE = 20_000_000
SUBTITLE = (".srt", ".ass", ".ssa", ".vtt", ".sub")
VIDEO = (".mkv", ".mp4", ".avi", ".m4v", ".mov", ".webm", ".ts", ".wmv", ".mpg", ".mpeg", ".m2ts", ".flv")

# code: (English name, OpenSubtitles.org's id, the encoding old files of that language use)
LANGUAGES = {
    "en": ("English", "eng", "cp1252"), "es": ("Spanish", "spa", "cp1252"), "fr": ("French", "fre", "cp1252"),
    "de": ("German", "ger", "cp1252"), "it": ("Italian", "ita", "cp1252"), "pt": ("Portuguese", "por", "cp1252"),
    "pt-br": ("Brazilian Portuguese", "pob", "cp1252"), "nl": ("Dutch", "dut", "cp1252"), "sv": ("Swedish", "swe", "cp1252"),
    "da": ("Danish", "dan", "cp1252"), "no": ("Norwegian", "nor", "cp1252"), "fi": ("Finnish", "fin", "cp1252"),
    "is": ("Icelandic", "ice", "cp1252"), "ca": ("Catalan", "cat", "cp1252"), "gl": ("Galician", "glg", "cp1252"),
    "eu": ("Basque", "baq", "cp1252"), "id": ("Indonesian", "ind", "cp1252"), "ms": ("Malay", "may", "cp1252"),
    "tl": ("Tagalog", "tgl", "cp1252"), "sq": ("Albanian", "alb", "cp1252"), "pl": ("Polish", "pol", "cp1250"),
    "cs": ("Czech", "cze", "cp1250"), "sk": ("Slovak", "slo", "cp1250"), "hu": ("Hungarian", "hun", "cp1250"),
    "ro": ("Romanian", "rum", "cp1250"), "hr": ("Croatian", "hrv", "cp1250"), "sl": ("Slovenian", "slv", "cp1250"),
    "bs": ("Bosnian", "bos", "cp1250"), "ru": ("Russian", "rus", "cp1251"), "uk": ("Ukrainian", "ukr", "cp1251"),
    "bg": ("Bulgarian", "bul", "cp1251"), "sr": ("Serbian", "scc", "cp1251"), "mk": ("Macedonian", "mac", "cp1251"),
    "el": ("Greek", "ell", "cp1253"), "tr": ("Turkish", "tur", "cp1254"), "he": ("Hebrew", "heb", "cp1255"),
    "ar": ("Arabic", "ara", "cp1256"), "fa": ("Persian", "per", "cp1256"), "ur": ("Urdu", "urd", "cp1256"),
    "et": ("Estonian", "est", "cp1257"), "lv": ("Latvian", "lav", "cp1257"), "lt": ("Lithuanian", "lit", "cp1257"),
    "vi": ("Vietnamese", "vie", "cp1258"), "th": ("Thai", "tha", "cp874"), "ja": ("Japanese", "jpn", "cp932"),
    "ko": ("Korean", "kor", "cp949"), "zh": ("Chinese (simplified)", "chi", "gb18030"),
    "zh-tw": ("Chinese (traditional)", "zht", "big5"), "hi": ("Hindi", "hin", "utf-8"), "bn": ("Bengali", "ben", "utf-8"),
    "ta": ("Tamil", "tam", "utf-8"), "te": ("Telugu", "tel", "utf-8"), "ml": ("Malayalam", "mal", "utf-8"),
    "si": ("Sinhala", "sin", "utf-8"), "my": ("Burmese", "bur", "utf-8"), "mn": ("Mongolian", "mon", "cp1251")}
_NAMES = {name.lower(): code for code, (name, _, _) in LANGUAGES.items()} | {
    "farsi": "fa", "farsi/persian": "fa", "chinese": "zh", "chinese bg code": "zh", "big 5 code": "zh-tw", "zh-cn": "zh",
    "portuguese (br)": "pt-br", "portuguese (brazilian)": "pt-br", "brazillian portuguese": "pt-br", "brazilian": "pt-br",
    "portugese": "pt", "portugese(br)": "pt-br", "català": "ca", "galego": "gl", "español (españa)": "es", "ukranian": "uk",
    "español (latinoamérica)": "es", "español": "es", "english (us)": "en", "english (uk)": "en", "simplified chinese": "zh",
    "traditional chinese": "zh-tw", "iw": "he", "nb": "no", "br": "pt-br", "cn": "zh", "cz": "cs", "gr": "el", "jp": "ja",
    "ua": "uk", "dk": "da", "kr": "ko", "il": "he", "ir": "fa"} | {o: code for code, (_, o, _) in LANGUAGES.items()}


def language_code(name: str) -> str:
    """The code for a language's name, its ISO or OpenSubtitles code or a flag's country, or ""."""
    n = name.strip().lower().replace("_", "-")
    return n if n in LANGUAGES else _NAMES.get(n, "") or (n.split("-")[0] if n.split("-")[0] in LANGUAGES else "")


@dataclass
class Asked:
    """What a query asks for: a title, or one episode of a show, or the title a video file's name gives."""
    title: str
    year: int = 0
    season: int = 0
    episode: int = 0
    release: str = ""  # the file name the query was, without its ending
    video: Path | None = None  # a file on this computer
    words: set = field(default_factory=set)

    @property
    def code(self) -> str:
        return f"S{self.season:02}E{self.episode:02}" if self.episode else ""


def asked(query: str) -> Asked:
    q, video, release = query.strip().strip("'\""), None, ""
    if q.lower().endswith(VIDEO):
        path = Path(q).expanduser()
        if profiles.is_owner() and path.is_file():
            video = path
        q = release = path.stem
    episode = re.search(r"\bs(\d{1,2})[\s._-]*e(\d{1,3})\b|\b(\d{1,2})x(\d{2,3})\b|\bseason\s*(\d+),?\s*episode\s*(\d+)", q, re.IGNORECASE)
    year = re.search(r"(?<=[\s._(\[])(?:19|20)\d{2}(?=[\s._)\]]|$)", q)
    junk = re.search(r"[\s._\[(-](?:\d{3,4}p|web-?(?:dl|rip)|blu-?ray|b[dr]rip|hdtv|dvdrip|x26[45]|hevc|remux|proper|repack)\b", q, re.IGNORECASE)
    if not release and (junk or q.count(".") > 2):
        release = q
    title = q[:min(m.start() for m in (episode, year, junk) if m)] if (episode or year or junk) else q
    title = re.sub(r"\s+", " ", re.sub(r"\bsubtitles?\b|\bsubs?\b", " ", re.sub(r"[._\[\]()]+", " ", title), flags=re.IGNORECASE)).strip(" -")
    numbers = [int(n) for n in episode.groups() if n] if episode else [0, 0]
    return Asked(title, int(year.group(0)) if year else 0, *numbers, release, video, _tokens(release))


def _tokens(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", text.lower()))


def _same(title: str, candidate: str) -> int:
    """2 = the same title, 1 = every word of it is there, 0 = something else."""
    plain = [re.sub(r"[^\w]+", " ", re.sub(r"\((?:19|20)\d{2}.*?\)", "", t.lower())).strip() for t in (title, candidate)]
    return 2 if plain[0] == plain[1] else int(bool(plain[0]) and set(plain[0].split()) <= set(plain[1].split()))


def _of_episode(text: str, a: Asked) -> bool:
    """Is a release for the episode asked, or a pack of its season? Always true for a film."""
    if not a.episode:
        return True
    m = re.search(r"\bs(\d{1,2})[\s._-]*e(\d{1,3})\b|\b(\d{1,2})x(\d{1,3})\b", text, re.IGNORECASE)
    if m:
        season, episode = (int(n) for n in m.groups() if n)
        return (season, episode) == (a.season, a.episode)
    packs = re.search(r"\b(?:s|season\s*|sezonul\s*|saison\s*)0*(\d{1,2})\b", text, re.IGNORECASE)
    span = re.search(r"\b(?:sezoanele|seasons)\s*(\d{1,2})\s*-\s*(\d{1,2})", text, re.IGNORECASE)
    return bool(packs and int(packs.group(1)) == a.season or span and int(span.group(1)) <= a.season <= int(span.group(2)))


# ---------------------------------------------------------------- the sites

SITES: dict[str, dict] = {}  # name -> its address and languages
UNNAMED = {"gestdown", "subtis", "supersubtitles", "subtitulamostv", "subclub", "subtitlecat"}  # they send a bare file: named after its release


def site(base: str, languages: str = "", films: bool = True, episodes: bool = True):
    """A subtitle site: skipped when it has none of the asked languages, or none of that kind of title."""
    def wrap(fn):
        SITES[fn.__name__] = {"base": base, "languages": languages.split()}

        @functools.wraps(fn)
        async def search(query: str, limit: int, category: str = "") -> list[dict]:
            a = asked(query)
            wanted = [c for c in dict.fromkeys(language_code(x) for x in LANGUAGE.get().split(",")) if c]
            languages_here = [c for c in wanted if not languages or c in languages.split()]
            if not languages_here or not a.title or (not episodes if a.episode else not films):
                return []
            rows = await fn(base, a, languages_here)
            for r in rows:
                r["source"] = fn.__name__
                extra = {"lang": r["lang"], "ep": a.code, "video": str(a.video or "")}
                if a.release:
                    extra["for"] = a.release
                elif fn.__name__ in UNNAMED:
                    extra["name"] = re.sub(r"\W+", ".", r["title"].removesuffix(".srt"))[:80].strip(".")
                r["download"] = f"sub:{fn.__name__}/{quote(r.pop('ref'), safe='/:?=&()')}#{urlencode({k: v for k, v in extra.items() if v})}"
            return sorted(rows, key=lambda r: -_score(r, a))[:limit]
        return search
    return wrap


def _sub(lang: str, title: str, ref: str, url: str = "", downloads=None, note: str = "", exact: bool = False) -> dict:
    """One subtitle: `ref` is what the site's download needs, `exact` = found by the video file's own hash."""
    hearing = "hearing impaired" if re.search(r"\b(?:sdh|hi|cc)\b", title, re.IGNORECASE) else ""
    n = _int(downloads)
    info = " · ".join(x for x in (LANGUAGES[lang][0], "exact match for this file" if exact else "", note, hearing,
                                  f"{n} downloads" if n else "") if x)
    return {"title": title.strip(), "size": "", "seeders": 0, "year": "", "info": info, "url": url, "lang": lang, "ref": ref,
            "exact": exact, "hits": n or 0}


SOURCES_OF_RIP = {"bluray": "bluray", "brrip": "bluray", "bdrip": "bluray", "blu": "bluray", "webrip": "web", "webdl": "web",
                  "web": "web", "hdtv": "hdtv", "dvdrip": "dvd", "dvd": "dvd"}


def _score(row: dict, a: Asked) -> float:
    """How well a subtitle's release fits the file or title asked: its hash, then the same release group and source."""
    t, points = _tokens(row["title"]), min(row.get("hits", 0), 10_000) / 10_000
    if row.get("exact"):
        points += 100
    if a.release:
        group = re.search(r"-([A-Za-z0-9]+)(?:\[[^\]]*\])?$", a.release)
        points += 10 * bool(group and group.group(1).lower() in t)
        points += 5 * bool({SOURCES_OF_RIP[w] for w in a.words & set(SOURCES_OF_RIP)} & {SOURCES_OF_RIP[w] for w in t & set(SOURCES_OF_RIP)})
        points += 3 * len(a.words & t) / max(1, len(a.words))
    if a.year and str(a.year) in t:
        points += 1
    return points - 20 * ("machine translated" in row["info"]) - ("hearing impaired" in row["info"])


def rank(rows: list[dict], query: str) -> list[dict]:
    a = asked(query)
    return sorted(rows, key=lambda r: -_score(r, a))


async def _pages(urls: list[str], **kwargs) -> list[str]:
    """Several pages of one site; one that fails is left out unless all do."""
    got = await asyncio.gather(*(http(u, timeout=25, **kwargs) for u in urls), return_exceptions=True)
    if urls and all(isinstance(r, BaseException) for r in got):
        raise got[0]
    return [r.text for r in got if not isinstance(r, BaseException)]


def movie_hash(path: Path) -> str:
    """OpenSubtitles' hash: the file's size plus the 64-bit words of its first and last 64 KB."""
    size, block = path.stat().st_size, 65536
    if size < block * 2:
        return ""
    total = size
    with path.open("rb") as f:
        for start in (0, size - block):
            f.seek(start)
            total += sum(struct.unpack(f"<{block // 8}Q", f.read(block)))
    return f"{total & 0xFFFFFFFFFFFFFFFF:016x}"


@site("https://www.opensubtitles.org")
async def opensubtitles(base: str, a: Asked, langs: list[str]) -> list[dict]:
    """OpenSubtitles: the largest collection, films and TV in every language; also finds a file by its hash."""
    ids = ",".join(LANGUAGES[c][1] for c in langs)
    where = f"season-{a.season}/episode-{a.episode}/" if a.episode else ""
    urls = [f"{base}/en/search/sublanguageid-{ids}/{where}moviename-{quote(a.title)}{f'%20{a.year}' if a.year else ''}/rss_2_00"]
    code = await asyncio.to_thread(movie_hash, a.video) if a.video else ""
    if code:
        urls.insert(0, f"{base}/en/search/sublanguageid-{ids}/moviebytesize-{a.video.stat().st_size}/moviehash-{code}/rss_2_00")
    out, seen = [], set()
    for n, url in enumerate(urls):
        for item in (await http(url)).text.split("<item>")[1:]:
            title, link = _rss_tag(item, "title"), _rss_tag(item, "link")
            ref, lang = _group(r"/subtitles/(\d+)", link), language_code(_group(r" - ([^-]+?) \(\d+\s*CD", title))
            if not ref or ref in seen or lang not in langs:
                continue
            seen.add(ref)
            released = _group(r"Released as: ([^;]+);", item).strip()
            out.append(_sub(lang, released or title, ref, link, _group(r"- (\d+)x", item), exact=bool(code) and n == 0))
    return out


ORDINALS = ["first", "second", "third", "fourth", "fifth", "sixth", "seventh", "eighth", "ninth", "tenth", "eleventh", "twelfth", "thirteenth", "fourteenth", "fifteenth", "sixteenth", "seventeenth", "eighteenth", "nineteenth", "twentieth"]
SUBF2M_FOLDER = {"pt-br": "brazillian-portuguese", "zh": "chinese-bg-code", "fa": "farsi_persian", "uk": "ukranian"}


@site("https://subf2m.co", "en ar bn pt-br bg my zh hr cs da nl et fi fr de el he hu is id it ja ko lt mk ms ml mn no pl pt ro "
      "ru sr si es sv th tr uk ur vi fa")
async def subf2m(base: str, a: Asked, langs: list[str]) -> list[dict]:
    """Subf2m (the successor of Subscene): films and TV in some forty languages."""
    r = await http(f"{base}/subtitles/searchbytitle?query={quote(a.title)}&l=")
    titles = []
    for path, name in re.findall(r"""class=['"]title['"]>\s*<a href=['"](/subtitles/[^'"]+)['"][^>]*>(.*?)</a>""", r.text, re.DOTALL):
        name = _text(name)
        season = _group(r"(\w+) (?:Season|Series)", name).lower()
        season = ORDINALS.index(season) + 1 if season in ORDINALS else 0
        same = _same(a.title, re.sub(r"\s*-\s*\w+ (?:Season|Series).*", "", name))
        if same and (season in (0, a.season) if a.episode else not season) and (not a.year or a.episode or str(a.year) in name):
            titles.append((-same, path))
    best = sorted(titles)[:1 if titles and min(titles)[0] == -2 else 2]
    asks = [(f"{base}{path}/{SUBF2M_FOLDER.get(c, LANGUAGES[c][0].lower())}", c) for _, path in best for c in langs[:PAGES]]
    out = []
    for url, lang in asks:
        try:
            page = (await http(url)).text
        except RuntimeError:  # the title has no page in this language
            continue
        for item in re.split(r"<li class=['\"]item", page)[1:]:
            names = [_text(n) for n in re.findall(r"<li>(.*?)</li>", _group(r"scrolllist['\"]>(.*?)</ul>", item), re.DOTALL)]
            ref = _group(r"class=['\"]download[^>]*href=['\"]([^'\"]+)", item)
            if names and ref and _of_episode(" ".join(names), a):
                out.append(_sub(lang, names[0], ref, base + ref))
    return out


@site("https://yifysubtitles.ch", episodes=False)
async def yifysubtitles(base: str, a: Asked, langs: list[str]) -> list[dict]:
    """YIFY Subtitles: films in many languages, timed for the YTS releases."""
    r = await http(f"{base}/ajax/search/?mov={quote(a.title)}", headers={"X-Requested-With": "XMLHttpRequest"})
    films = sorted(((-_same(a.title, re.sub(r"\s(?:19|20)\d{2}$", "", f["movie"])), f["imdb"]) for f in r.json() or []
                    if not a.year or str(a.year) in f["movie"]), key=lambda x: x[0])
    if not films or not films[0][0]:
        return []
    page = (await http(f"{base}/movie-imdb/{films[0][1]}", timeout=25)).text
    out = []
    for tr in page.split("<tr data-id=")[1:]:
        lang, link = language_code(_text(_group(r'sub-lang">(.*?)</span>', tr))), re.search(r'href="(/subtitles/[^"]+)">(.*?)</a>', tr, re.DOTALL)
        if lang in langs and link:
            name = _text(re.split(r"<br\s*/?>", re.sub(r'<span class="text-muted">.*?</span>', "", link.group(2)))[0])
            out.append(_sub(lang, name, link.group(1), base + link.group(1), note="hearing impaired" if "hi-subtitle" in tr else ""))
    return out


@site("https://www.subtitlecat.com")
async def subtitlecat(base: str, a: Asked, langs: list[str]) -> list[dict]:
    """Subtitle Cat: every language, though most files are machine translations of one original."""
    page = (await http(f"{base}/index.php?search={quote(' '.join(x for x in (a.title, a.code or str(a.year or '')) if x))}")).text
    found = [(path, _text(name)) for path, name in re.findall(r'<a href="/?(subs/\d+/[^"]+\.html)">(.*?)</a>', page, re.DOTALL)]
    found = [(p, n) for p, n in found if _same(a.title, re.sub(r"[._-]", " ", n)) and (not a.episode or _of_episode(n, a))][:PAGES]
    pages = await _pages([f"{base}/{p}" for p, _ in found])
    out = []
    for (path, name), text in zip(found, pages):
        original = language_code(_group(r"[-._\[]([a-z]{2,3})\]?-orig\.srt", text))
        for code, ref in re.findall(r'id="download_([\w-]+)"[^>]*href="(/subs/[^"]+\.srt)"', text):
            if language_code(code) in langs:
                same = language_code(code) == original
                out.append(_sub(language_code(code), name, ref, f"{base}/{path}", note="" if same else "probably machine translated"))
    return out


GESTDOWN_NAME = {"pt-br": "Portuguese (Brazilian)", "zh": "Chinese (Simplified)", "ca": "Català", "gl": "Galego", "eu": "Euskera"}


@site("https://api.gestdown.info", films=False)
async def gestdown(base: str, a: Asked, langs: list[str]) -> list[dict]:
    """Gestdown: Addic7ed's subtitles for TV episodes."""
    try:
        shows = (await http(f"{base}/shows/search/{quote(a.title)}")).json().get("shows") or []
    except RuntimeError as e:
        if "404" in str(e):
            return []
        raise
    show = next((s for s in shows if _same(a.title, s["name"]) == 2), shows[0] if len(shows) == 1 else None)
    out = []
    for lang in langs if show else []:
        name = GESTDOWN_NAME.get(lang, LANGUAGES[lang][0])
        try:
            r = await http(f"{base}/subtitles/get/{show['id']}/{a.season}/{a.episode}/{quote(name)}")
        except RuntimeError:  # nothing in this language (404), or the show is still being read (423)
            continue
        for s in r.json().get("matchingSubtitles") or []:
            if s.get("completed"):
                out.append(_sub(lang, f"{show['name']} {a.code} {s.get('version') or ''}", s["subtitleId"], "https://www.subvault.tv",
                                s.get("downloadCount"), "hearing impaired" if s.get("hearingImpaired") else ""))
    return out


@site("https://www.moviesubtitles.org", "ar de el en fr hu it pl pt pt-br ru es tr uk", episodes=False)
async def moviesubtitles(base: str, a: Asked, langs: list[str]) -> list[dict]:
    """MovieSubtitles.org: films, mostly older releases."""
    r = await http(f"{base}/search.php", form={"q": a.title})
    films = [(p, _text(n)) for p, n in re.findall(r'href="(/movie-\d+\.html)">(.*?)</a>', r.text)]
    films = sorted((-_same(a.title, n), p) for p, n in films if _same(a.title, n) and (not a.year or str(a.year) in n))[:1]
    out = []
    for page in await _pages([base + p for _, p in films]):
        for ref, label, rest in re.findall(r'href="/subtitle-(\d+)\.html" title="Download ([^"]+?) subtitles">(.*?)</a>', page, re.DOTALL):
            lang, name = language_code(label), _text(_group(r"<b>(.*?)</b>", rest))
            if lang in langs and name:
                out.append(_sub(lang, name.replace(f" {label} subtitles", "").replace("()", ""), ref, f"{base}/subtitle-{ref}.html"))
    return out


@site("https://www.tvsubtitles.net", "ar bg cs da de el en fi fr hu it ja ko nl pl pt pt-br ro ru es sv tr uk zh", films=False)
async def tvsubtitles(base: str, a: Asked, langs: list[str]) -> list[dict]:
    """TVsubtitles.net: TV episodes."""
    r = await http(f"{base}/search2.php", form={"qs": a.title})
    shows = sorted((-_same(a.title, _text(n)), i) for i, n in re.findall(r'href="/tvshow-(\d+)\.html">(.*?)</a>', r.text) if _same(a.title, _text(n)))
    if not shows:
        return []
    season = (await http(f"{base}/tvshow-{shows[0][1]}-{a.season}.html")).text
    episode = _group(rf"<td>{a.season}x{a.episode:02}</td>.*?episode-(\d+)\.html", season)
    if not episode:
        return []
    page = (await http(f"{base}/episode-{episode}.html")).text
    out = []
    for ref, block in re.findall(r'<a href="/subtitle-(\d+)\.html">(<div title="Download.*?)</a>', page, re.DOTALL):
        lang, name = language_code(_group(r"flags/([a-z]{2})\.", block)), _text(_group(r"<h5[^>]*>(.*?)</h5>", block))
        if lang in langs and name:
            out.append(_sub(lang, name, ref, f"{base}/subtitle-{ref}.html", _text(_group(r'title="downloaded">(.*?)</p>', block))))
    return out


TITRARI_LANGUAGE = {"ro": 1, "en": 2, "es": 3, "de": 4, "it": 5, "pt": 6, "fr": 7, "cs": 18, "ru": 19, "hu": 20}


@site("https://www.titrari.ro", " ".join(TITRARI_LANGUAGE))
async def titrari(base: str, a: Asked, langs: list[str]) -> list[dict]:
    """Titrari.ro: Romanian subtitles, some in other languages."""
    out = []
    for lang in langs[:PAGES]:
        page = (await http(f"{base}/index.php?page=cautare&z1=0&z2={quote(a.title)}&z3={TITRARI_LANGUAGE[lang]}&z4=1")).text
        for block in re.split(r"<tr><td rowspan=4 class=row1", page)[1:]:
            name, ref = _text(_group(r"<h1>(.*?)</h1>", block)), _group(r"get\.php\?id=(\d+)", block)
            note = _text(_group(r"class=comment width=100%>(.*?)</td>", block))
            if ref and _fits_title(a, name, note):
                out.append(_sub(lang, f"{name} {note}"[:150], ref, f"{base}/index.php?page=cautare&z2={quote(a.title)}",
                                _group(r"Descarcari:\s*(\d+)", block)))
    return out


def _fits_title(a: Asked, name: str, note: str = "") -> bool:
    """A Romanian row ("Breaking Bad - Sezonul 5 (2008)", then the uploader's note): the title, and the season or year."""
    bare = re.sub(r"\s*-?\s*(?:Sezonul|Sezoanele|Season).*", "", re.sub(r"\((?:19|20)\d{2}\)", "", name), flags=re.IGNORECASE)
    if _same(a.title, bare) != 2:
        return False
    if a.episode:
        return _of_episode(f"{name} {note}", a)
    return not a.year or not re.search(r"\((?:19|20)\d{2}\)", name) or str(a.year) in name


@site("https://subtitrari.regielive.ro", "ro")
async def regielive(base: str, a: Asked, langs: list[str]) -> list[dict]:
    """RegieLive: Romanian subtitles for films and TV."""
    page = (await http(f"{base}/cauta.html?s={quote(a.title)}")).text
    slug = re.sub(r"\W+", "-", a.title.lower()).strip("-")
    links = sorted(set(re.findall(rf'href="({re.escape(base)}/[\w-]*{re.escape(slug)}[\w-]*-\d+/)"', page)), key=len)[:1]
    urls = [f"{u}{f'sezonul-{a.season}/' if a.episode else ''}" for u in links]
    out = []
    for text in await _pages(urls):
        if a.year and not a.episode and str(a.year) not in _group(r"<title>(.*?)</title>", text):
            continue
        for li in text.split('<li class="subtitrare')[1:]:
            name, ref = _text(_group(r'id="sub_\d+">(.*?)</span>', li)), _group(r"/(descarca-[\w-]+\.zip)", li)
            if name and ref and _of_episode(name, a):
                out.append(_sub("ro", name, ref, urls[0]))
    return out


@site("https://www.subtitrari-noi.ro", "ro")
async def subtitrarinoi(base: str, a: Asked, langs: list[str]) -> list[dict]:
    """Subtitrari-Noi: Romanian subtitles for films and whole seasons."""
    form = {"search_q": "1", "tip": "2", "an": "Toti anii", "gen": "Toate", "cautare": a.title, "query_q": a.title}
    page = (await http(f"{base}/paginare_filme.php", form=form, timeout=25,
                       headers={"X-Requested-With": "XMLHttpRequest", "Origin": base, "Referer": base + "/"})).text
    out = []
    for block in re.split(r'<div id="round">', page)[1:]:
        name, ref = _text(_group(r'id="content-main">.*?<a [^>]*>(.*?)</a>', block)), _group(r'class="buton"><a href="([^"]+)"', block)
        note = _text(_group(r"font-style\s*:\s*italic[^>]*>(.*?)</div>", block))
        if ref and _fits_title(a, name, note):
            out.append(_sub("ro", f"{name} {note}"[:150], ref, _group(r'href=[\'"]([^\'"]*page=movie_details[^\'"]*)', block),
                            _group(r"Descarcari:\s*(\d+)", block)))
    return out


@site("https://api.subt.is", "es", episodes=False)
async def subtis(base: str, a: Asked, langs: list[str]) -> list[dict]:
    """Subtis: Spanish subtitles for films, one best match per file name."""
    name = quote((a.release or f"{a.title}.{a.year or ''}.1080p.BluRay.x264".replace(" ", ".")) + ".mkv")
    for path in (f"find/file/name/{name}", f"file/alternative/{name}"):
        try:
            found = (await http(f"{base}/v1/subtitle/{path}")).json()
        except RuntimeError:  # HTTP 404: not that way
            continue
        s = found.get("subtitle") or {}
        if s.get("id") and _same(a.title, (found.get("title") or {}).get("title_name") or a.title):
            return [_sub("es", s.get("title_file_name") or s.get("subtitle_file_name") or a.title, str(s["id"]), "https://subtis.io",
                         s.get("queried_times"))]
    return []


@site("https://vladoon.com", "bg")
async def vladoon(base: str, a: Asked, langs: list[str]) -> list[dict]:
    """Vladoon: Bulgarian subtitles for films and TV."""
    r = await http(f"{base}/subs/search-subtitles?q={quote(f'{a.title} {a.code}'.strip())}",
                   headers={"Accept": "application/json", "Referer": f"{base}/subs/", "X-Requested-With": "XMLHttpRequest"}, timeout=25)
    out = []
    for s in r.json().get("results") or []:
        names = s.get("release_names") or [s.get("original_title") or ""]
        names = [names] if isinstance(names, str) else names
        whole = s.get("season") == a.season and (s.get("episode") == a.episode or s.get("episode_type") == "season")
        if max(_same(a.title, s.get("original_title") or ""), _same(a.title, s.get("title") or "")) < 2:
            continue
        if (whole or any(_of_episode(n, a) for n in names)) if a.episode else (not a.year or s.get("year") in (None, a.year)):
            out.append(_sub("bg", names[0], str(s["id"]), f"{base}/subs/", s.get("downloads")))
    return out


@site("https://subsunacs.net", "bg en")
async def subsunacs(base: str, a: Asked, langs: list[str]) -> list[dict]:
    """Subsunacs: Bulgarian subtitles, some in English."""
    out = []
    for lang in langs:
        words = f"{a.title} {a.season:02} {a.episode:02}" if a.episode else a.title
        r = await http(f"{base}/search.php", headers={"Referer": f"{base}/index.php"},
                       form={"m": words, "l": {"bg": 0, "en": 1}[lang], "c": "", "y": "" if a.episode else a.year or "", "a": "", "d": "",
                             "u": "", "g": "", "t": "", "imdbcheck": "1"})
        for ref, tip, name, rest in re.findall(r'class="tdMovie"><a href="(/subtitles/[^"]+)"[^>]*title="([^"]*)">(.*?)</a>(.*?)</tr>',
                                               r.content.decode("cp1251", "replace"), re.DOTALL):
            name = _text(name)
            if not _same(a.title, name) or (a.episode and not _of_episode(name, a)) or (not a.episode and re.search(r"\d+x\d+", name)):
                continue
            releases = re.split(r"Инфо:\s*</b>", htmllib.unescape(tip))[-1]
            releases = _text(releases.split("<br>")[1] if "<br>" in releases else releases)
            out.append(_sub(lang, releases or name, ref, base + ref, (_cells("<td>" + rest) or [""] * 7)[-4]))
    return out


@site("https://feliratok.eu", "hu en")
async def supersubtitles(base: str, a: Asked, langs: list[str]) -> list[dict]:
    """SuperSubtitles (feliratok.eu): Hungarian subtitles, some in English."""
    page = (await http(f"{base}/index.php?search={quote(a.title)}&soriSorszam=&nyelv=&tab={'sorozat' if a.episode else 'film'}")).text
    out = []
    for tr in page.split('<tr id="vilagit"')[1:]:
        lang = {"magyar": "hu", "angol": "en"}.get(_text(_group(r"<small>(.*?)</small>", tr)).lower())
        name, ref = _text(_group(r'class="eredeti">(.*?)</div>', tr)), _group(r'href="[^"]*action=letolt[^"]*felirat=(\d+)', tr)
        bare = re.split(r"\s+-\s+\d+x\d+|\s*\((?:Season|(?:19|20)\d{2})", name)[0]
        if lang in langs and ref and _same(a.title, bare) == 2 and (_of_episode(name, a) if a.episode else not a.year or str(a.year) in name):
            out.append(_sub(lang, name, ref, f"{base}/index.php?search={quote(a.title)}"))
    return out


@site("https://www.sous-titres.eu", "fr en")
async def soustitreseu(base: str, a: Asked, langs: list[str]) -> list[dict]:
    """Sous-Titres.eu: French (and English) subtitles for TV and films."""
    page = (await http(f"{base}/search.html?q={quote(a.title)}")).text
    links = [(-_same(a.title, _text(n)), link) for link, n in
             re.findall(rf'<h3><a href="({"series" if a.episode else "films"}/[^"]+\.html)">(.*?)</a>', page)]
    links = sorted(x for x in links if x[0])[:1]
    out = []
    for _, link in links:
        for ref, block in re.findall(r'<a href="(download/[^"]+)" class="subList[^"]*">(.*?)</a>', (await http(f"{base}/{link}")).text, re.DOTALL):
            name = _text(_group(r'class="filename\w*">(.*?)</span>', block))
            number = _text(_group(r'class="episodenum">(.*?)</span>', block)).replace("×", "x")
            in_it = {"fr": "fr", "en": "en"}
            for lang in {in_it[x] for x in re.findall(r'alt="(fr|en)"', block)} & set(langs):
                if not a.episode or _of_episode(number, a):
                    out.append(_sub(lang, name, f"{link.split('/')[0]}/{ref}", f"{base}/{link}"))
    return out


@site("https://www.subsynchro.com", "fr", episodes=False)
async def subsynchro(base: str, a: Asked, langs: list[str]) -> list[dict]:
    """SubSynchro: French subtitles for films, by release."""
    back = {"Referer": f"{base}/tous-les-films.html"}
    for wait in (6, 0):
        page = (await http(f"{base}/tous-les-films.html", form={"q": a.title}, timeout=25, headers=back)).text
        if len(page) > 100:
            break
        await asyncio.sleep(wait)  # an empty page is its answer to too many requests
    else:
        raise RuntimeError("it answers with empty pages: too many requests, try again in a few minutes")
    if 'id="release_' not in page:  # several films: a list instead of the film's page
        films = [(f"{y}/{p}", _text(n)) for y, p, n in re.findall(r'href="(\d{4})/(\d+-[^/"]+\.html)"[^>]*>(.*?)</a>', page, re.DOTALL)]
        films = [p for p, n in films if _same(a.title, n) and (not a.year or p.startswith(str(a.year)))][:1]
        page = "".join(await _pages([f"{base}/{p}" for p in films], headers=back))
    releases = re.findall(r'<tr id="release_\d+"\s+class="ligne\s+(?:opacity\s+)?fichier_[1-9].*?class="col3".*?<a href="([^"]+\.html)"\s+title="([^"]+)"', page, re.DOTALL)
    releases = sorted(dict(releases).items(), key=lambda x: -len(a.words & _tokens(x[1])))[:PAGES * 2]
    out = []
    for (link, name), text in zip(releases, await _pages([f"{base}/{link}" for link, _ in releases], headers=back)):
        for article in text.split('<article id="fichier_')[1:]:
            file = _group(r'href="(?:https://www\.subsynchro\.com/)?(telecharger-le-fichier-[^"]+)"', article)
            if file:
                out.append(_sub("fr", name, file, f"{base}/{link}", _text(_group(r"Telechargement\s*:(.*?)</li>", article))))
    return out


@site("https://www.subclub.eu", "et")
async def subclub(base: str, a: Asked, langs: list[str]) -> list[dict]:
    """Subclub: Estonian subtitles for films and TV."""
    page = (await http(f"{base}/jutud.php?otsing={quote(a.title)}", timeout=25)).text
    hits = []
    for ref, name in re.findall(r'href="\.\./down\.php\?id=(\d+)"[^>]*>(.*?)</a>', page, re.DOTALL):
        name = _text(name)
        if _same(a.title, re.sub(r"\[.*?\]", "", name)) == 2 and (_of_episode(name, a) if a.episode else "[" not in name and (not a.year or str(a.year) in name)):
            hits.append((ref, name))
    out = []
    for (ref, _), text in zip(hits, await _pages([f"{base}/subtitles_archivecontent.php?id={ref}" for ref, _ in hits[:PAGES]])):
        for link, name in re.findall(r'href="\.\./(down\.php\?id=\d+&(?:amp;)?filename=[^"]+)">(.*?)</a>', text):
            if name.strip().lower().endswith(SUBTITLE):
                out.append(_sub("et", _text(name), link.replace("&amp;", "&"), f"{base}/jutud.php?otsing={quote(a.title)}"))
    return out


@site("https://subtitri.nekur.net", "lv", episodes=False)
async def nekur(base: str, a: Asked, langs: list[str]) -> list[dict]:
    """Nekur: Latvian subtitles for films."""
    r = await http(f"{base}/modules/Subtitles.php", form={"ajax": "1", "sSearch": a.title}, headers={"Referer": base + "/"})
    out = []
    for tr in r.text.split("<tr")[1:]:
        ref, name = _group(r'href="(/filmu-subtitri/download/\w+)"', tr), _text(_group(r"<a [^>]*>(.*?)</a>", tr))
        if ref and _same(a.title, name) and (not a.year or str(a.year) in name):
            out.append(_sub("lv", f"{name} {(_cells(tr) or [''])[-1]}", ref, base + "/"))
    return out


@site("https://subtitlestar.com", "fa")
async def subtitlestar(base: str, a: Asked, langs: list[str]) -> list[dict]:
    """SubtitleStar: Persian subtitles for films and TV."""
    page = (await http(f"{base}/?s={quote(f'{a.title} {a.year or str()}'.strip())}&post_type=post")).text
    posts = [(link, htmllib.unescape(t)) for link, t in re.findall(r'<h2[^>]*>\s*<a [^>]*href="([^"]+)" title="([^"]+)"', page)]
    posts = [link for link, t in posts if _same(a.title, t) and (not a.year or a.episode or str(a.year) in t)][:PAGES]
    out, seen = [], set()
    for link, text in zip(posts, await _pages(posts)):
        for ref in re.findall(r'href="(https://dl2?\.subtitlestar\.com/dlsub/[^"]+\.(?:zip|srt|ass))"', text):
            name = unquote(ref.rsplit("/", 1)[1]).rsplit(".", 1)[0]
            fits = _of_episode(name, a) if a.episode else not re.search(r"\bs\d+", name, re.IGNORECASE)
            if ref not in seen and "trailer" not in ref.lower() and fits:
                seen.add(ref)
                out.append(_sub("fa", name, ref, link))
    return out


@site("https://www.subtitulamos.tv", "es ca en gl pt pt-br", films=False)
async def subtitulamostv(base: str, a: Asked, langs: list[str]) -> list[dict]:
    """Subtitulamos.tv: fan subtitles for TV episodes in the languages of Spain, English and Portuguese."""
    shows = (await http(f"{base}/search/query?q={quote(a.title)}", headers={"Referer": base + "/"})).json()
    show = next((s["show_id"] for s in shows if _same(a.title, s["show_name"]) == 2), None)
    if not show:
        return []
    page = (await http(f"{base}/shows/{show}")).text
    for box, number in (("season-choices", a.season), ("episode-choices", a.episode)):  # each choice is its own page
        choices = re.findall(r'href="([^"]+)" class="choice ?(selected)?">\s*(\d+)', _group(rf'id="{box}"[^>]*>(.*?)</div>', page))
        choice = next((c for c in choices if int(c[2]) == number), None)
        if not choice:
            return []
        if not choice[1]:
            page = (await http(urljoin(base, choice[0]))).text
    out = []
    for block in page.split('class="language-container')[1:]:
        lang = language_code(_text(_group(r'language-name"[^>]*>(.*?)</div>', block)))
        for version in block.split('class="version-container')[1:]:
            ref = _group(r'href="(/subtitles/\d+/download)">\s*<div class="download-button\s*"', version)
            if lang in langs and ref:
                out.append(_sub(lang, f"{a.title} {a.code} {_text(_group(r'spaced bold[^>]*>(.*?)</p>', version))}", ref, f"{base}/shows/{show}"))
    return out


@site("https://kitsunekko.net", "en ja")
async def kitsunekko(base: str, a: Asked, langs: list[str]) -> list[dict]:
    """Kitsunekko: English and Japanese subtitles for anime."""
    out = []
    for lang in langs:
        index = f"{base}/dirlist.php?dir={quote('subtitles/japanese/' if lang == 'ja' else 'subtitles/', safe='')}"

        async def read(url=index):
            return (await http(url, timeout=30)).text
        folders = [(-_same(a.title, _text(n)), path) for path, n in
                   re.findall(r'href="(/dirlist\.php\?dir=[^"]+)"[^>]*><strong>(.*?)</strong>', await _feed(index, 24 * 3600, read))]
        for page in await _pages([base + path for score, path in sorted(folders)[:2] if score]):
            for ref, name in re.findall(r'<a href="(subtitles/[^"]+)"[^>]*><strong>(.*?)</strong>', page):
                name = _text(name)
                number = _group(r"(?:\s-\s|\bE|\bEp\.? ?|\s)0*(\d{1,3})(?:v\d)?\b(?!\d*p)", name)
                if name.lower().endswith((*SUBTITLE, ".zip", ".rar", ".7z")) and (not a.episode or not number or int(number) == a.episode):
                    out.append(_sub(lang, name, htmllib.unescape(ref), f"{base}/dirlist.php?dir={quote(ref.rsplit('/', 1)[0] + '/', safe='')}"))
    return out


SOURCES = [opensubtitles, subf2m, yifysubtitles, subtitlecat, gestdown, moviesubtitles, tvsubtitles, titrari, regielive, subtitrarinoi,
           subtis, vladoon, subsunacs, supersubtitles, soustitreseu, subsynchro, subclub, nekur, subtitlestar, subtitulamostv, kitsunekko]


# ---------------------------------------------------------------- saving one

async def _bytes(name: str, ref: str) -> bytes:
    """The file a target names, by the way its site hands it out."""
    base = SITES[name]["base"]
    url = {"opensubtitles": f"https://dl.opensubtitles.org/en/download/subad/{ref}",
           "subf2m": f"{base}{ref}/download", "yifysubtitles": f"{base}{ref.replace('/subtitles/', '/subtitle/', 1)}.zip",
           "gestdown": f"{base}/subtitles/download/{ref}", "moviesubtitles": f"{base}/download-{ref}.html",
           "tvsubtitles": f"{base}/download-{ref}.html", "titrari": f"{base}/get.php?id={ref}",
           "subtis": f"{base}/v1/subtitle/link/{ref}", "vladoon": f"{base}/subs/download/{ref}", "subsunacs": base + ref,
           "supersubtitles": f"{base}/index.php?action=letolt&felirat={ref}"}.get(name) or urljoin(base + "/", quote(ref, safe="/:?=&()%"))
    if not url.startswith((base + "/", "https://dl.opensubtitles.org/", "https://dl.subtitlestar.com/", "https://dl2.subtitlestar.com/")):
        raise ValueError("not a subtitle target")
    page = {"subf2m": base + ref, "yifysubtitles": base + ref, "vladoon": f"{base}/subs/",
            "subsynchro": f"{base}/tous-les-films.html"}.get(name, base + "/")
    r = await http(url, headers={"Referer": page}, timeout=40)
    if name == "tvsubtitles":  # its page builds the file's address from pieces: var s1= 'fil'; var s2= 'es/B'; ...
        r = await http(f"{base}/{quote(''.join(re.findall(r'''var s\d\s*=\s*['"]([^'"]*)['"]''', r.text)))}", headers={"Referer": url}, timeout=40)
    if name == "subsunacs" and b"verify_bot.php" in r.content:
        r = await _subsunacs_checked(base, url, r)
    if len(r.content) > MAX_FILE:
        raise RuntimeError("that is too big to be a subtitle")
    return r.content


async def _subsunacs_checked(base: str, url: str, r):
    """Subsunacs asks each new visitor for a tiny proof of work before a file: a number whose hash starts with zeros."""
    nonce, zeros = _group(r'nonce = "(\w+)"', r.text), "0" * int(_group(r"difficulty = (\d)", r.text) or 3)
    counter = next(n for n in range(5_000_000) if hashlib.sha256(f"{nonce}:{n}".encode()).hexdigest().startswith(zeros))
    cookies = dict(r.cookies)
    done = await http(f"{base}/verify_bot.php", {"nonce": nonce, "counter": counter}, cookies=cookies, headers={"Referer": url})
    return await http(url, cookies={**cookies, **dict(done.cookies)}, headers={"Referer": f"{base}/search.php"}, timeout=40)


def unpack(data: bytes, nested: bool = True) -> dict[str, bytes]:
    """The subtitle files in what a site sent: a zip, a RAR or 7z (with bsdtar), or one plain file (name "")."""
    if data[:2] == b"PK":
        out = {}
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            for i in z.infolist():
                if i.file_size > MAX_FILE or "__MACOSX" in i.filename:
                    continue
                if i.filename.lower().endswith(SUBTITLE):
                    out[i.filename] = z.read(i)
                elif i.filename.lower().endswith(".zip") and nested:  # SubSynchro zips the uploader's zip
                    out.update(unpack(z.read(i), nested=False))
        return out
    if data[:4] == b"Rar!" or data[:6] == b"7z\xbc\xaf\x27\x1c":
        tar = shutil.which("bsdtar")
        if not tar:
            raise RuntimeError("this one is a RAR or 7z archive: install bsdtar (Linux: libarchive-tools), or pick another result")
        with tempfile.TemporaryDirectory() as folder:
            archive = Path(folder, "in.bin")
            archive.write_bytes(data)
            inside = Path(folder, "files")
            inside.mkdir()
            subprocess.run([tar, "-xf", archive, "-C", inside], capture_output=True, timeout=60, check=False)  # judged by what came out
            return {p.name: p.read_bytes() for p in sorted(inside.rglob("*"))
                    if p.suffix.lower() in SUBTITLE and p.is_file() and not p.is_symlink() and p.stat().st_size < MAX_FILE}
    return {"": data}


def as_text(data: bytes, lang: str) -> str:
    """Subtitle text from bytes in UTF-8, UTF-16 or the old encoding of its language."""
    encodings = ["utf-16"] if data[:2] in (b"\xff\xfe", b"\xfe\xff") else ["utf-8-sig", LANGUAGES.get(lang, LANGUAGES["en"])[2], "cp1252"]
    for encoding in encodings:
        try:
            text = data.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        text = data.decode("latin-1")
    if not re.search(r"\d:\d\d.*-->|^\[Events\]|^\{\d+\}\{\d+\}", text, re.MULTILINE):
        raise RuntimeError("what the site sent is not a subtitle file (try another result)")
    return text.replace("\r\n", "\n")


def _episode_in(name: str) -> tuple[int, int] | None:
    """(season, episode) a file name gives; season 0 when it has only a number ("Show - 05.ass", "Show 105.srt" = 1x05)."""
    name = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", Path(name.replace("\\", "/")).stem.replace("_", " "))
    m = re.search(r"s(\d{1,2})[\s.-]*e(\d{1,3})|(?<!\d)(\d{1,2})x(\d{1,3})", name, re.IGNORECASE)
    if m:
        season, episode = (int(n) for n in m.groups() if n)
        return season, episode
    m = re.search(r"\s-\s*0*(\d{1,3})\b|\bep?(?:isode)?[\s.]*0*(\d{1,3})\b|(?:^|[\s.])0*(\d{1,2})(?=[\s.]|$)", name, re.IGNORECASE)
    if m:
        return 0, int(next(n for n in m.groups() if n))
    m = re.search(r"[\s.](\d)(\d\d)[\s.]", name)
    return (int(m.group(1)), int(m.group(2))) if m else None


def _choose(files: dict[str, bytes], episode: str, release: str) -> list[str]:
    """Which files of an archive to save: the episode asked, the release closest to the video's; else all of them."""
    names = list(files)
    if episode and len(names) > 1:
        season, number = int(episode[1:3]), int(episode[4:])
        names = [n for n in names if _episode_in(n) in ((season, number), (0, number))]
        if not names:
            raise RuntimeError(f"the archive has {len(files)} subtitles but none named as {episode} (try another result)")
    if len(names) > 1 and (release or episode):
        names = [max(names, key=lambda n: (len(_tokens(n) & _tokens(release)), "forced" not in n.lower(), len(files[n])))]
    return names


async def download(target: str, folder) -> str:
    """Save the subtitle a search result names (sub:SITE/REF#lang=..&ep=..) as UTF-8. `folder(path)` checks a folder may
    be written to; a subtitle found for a video file is saved next to it."""
    m = re.fullmatch(r"sub:(\w+)/([^#]+)#?(.*)", target)
    if not m or m.group(1) not in SITES:
        raise ValueError('a subtitle target looks like "sub:subf2m/...", as media_search(category="subtitles") prints it')
    extra = {k: v[0] for k, v in parse_qs(m.group(3)).items()}
    lang, video = extra.get("lang", "en"), Path(extra["video"]) if extra.get("video") else None
    files = unpack(await _bytes(m.group(1), unquote(m.group(2))))
    if not files:
        raise RuntimeError("the archive holds no subtitle file (try another result)")
    chosen = _choose(files, extra.get("ep", ""), extra.get("for", ""))
    where = folder(str(video.parent)) if video else folder("")
    where.mkdir(parents=True, exist_ok=True)
    saved = []
    for name in chosen:
        text = as_text(files[name], lang)
        ending = Path(name).suffix.lower() or (".ass" if "[Events]" in text else ".vtt" if text.startswith("WEBVTT") else ".srt")
        stem = video.stem if video else extra.get("for") or Path(name).stem or extra.get("name") or m.group(1)
        path = where / f"{re.sub(r'[/:*?<>|]', '_', stem)[:150]}{'' if stem.lower().endswith('.' + lang) else '.' + lang}{ending}"
        n = 2
        while path.exists() and path.read_text(errors="replace") != text:
            path, n = path.with_name(f"{path.name.removesuffix(ending)}.{n}{ending}"), n + 1
        path.write_text(text, encoding="utf-8")
        saved.append(path)
    lines = text.count("-->") or text.count("\nDialogue:")
    head = f"Saved {saved[0]} ({LANGUAGES.get(lang, (lang,))[0]}, {lines} lines)" if len(saved) == 1 else \
        f"Saved {len(saved)} subtitle files to {where}: " + ", ".join(p.name for p in saved[:12]) + (" ..." if len(saved) > 12 else "")
    return head
