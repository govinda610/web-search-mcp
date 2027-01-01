"""Media results: platform/format/size filters, topic checks, de-duplication, availability order and the
category a query or a set of result sites looks like. No network."""
import re

from rapidfuzz import fuzz

from media_sources import MOD_SITES, _size_bytes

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
                    "flathub": "linux", "snapcraft": "linux", "linuxtracker": "linux", "distrowatch": "linux", "steam": "windows", "fitgirl": "windows",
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
    q = re.sub(_FORMAT_WORDS, " ", query, flags=re.IGNORECASE)
    if category in ("software", "games", "all", "torrents"):
        q = re.sub(_CRACK_WORDS, " ", q, flags=re.IGNORECASE)
    if category in ("books", "comics", "magazines", "manga", "audiobooks", "all"):
        q = re.sub(r"\b(?:e-?books?|epub|mobi|azw3?|pdf|djvu|fb2|cbz|cbr|kindle|audiobook|m4b)\b", " ", q, flags=re.IGNORECASE)
    q = re.sub(r"\s+", " ", q).strip(" -:|")
    return q or query


# Sexual content with minors: refused as a search, dropped as a result. The code words count anywhere; the second list
# only in the adult categories, where a word like "schoolgirl" or a novel's name has one meaning left.
_MINORS = re.compile(r"\b(?:pthc|ptsc|kinder?porn\w*|(?:child|kids?|preteen|underage|infant|toddler)s?[\s._-]*(?:porn\w*|sex|xxx|nudes?|erotic\w*))\b"
                     r"|детск\w*\s+(?:порн|секс)\w*|儿童色情|兒童色情|児童ポルノ", re.IGNORECASE)
_MINORS_ADULT = re.compile(r"\b(?:lol[iy](?:ta)?s?(?:con)?|shota(?:con)?|pre-?teens?|under-?age[d]?|jail-?bait|toddlers?|infants?|child(?:ren)?|kids?|"
                           r"school-?girls?|school-?boys?|(?:0?[1-9]|1[0-7])\s?-?(?:yo|y\.o\.?|yrs?(?:\s?old)?|years?\s?-?old))\b"
                           r"|ロリ|ショタ|幼女|幼い|蘿莉|萝莉|正太|未成年|小学生|小學生|中学生|中學生|高中生|女子高生|女子校生|школьниц|малолет|несовершеннолет", re.IGNORECASE)


def about_minors(text: str, adult: bool = False) -> bool:
    text = re.sub(r"[_.+]+", " ", text)
    return bool(_MINORS.search(text) or (adult and _MINORS_ADULT.search(text)))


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
        if r.get("source") in MOD_SITES or re.search(r"\bmod\b|unlocked", r.get("title", ""), re.IGNORECASE):
            continue  # mod sites repackage these builds with the Netflix check removed
        if re.search(r"\bnetflix\b|com\.netflix\.ngp", text, re.IGNORECASE) and "netflix" not in r.get("source", "").lower():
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
        kind = next((k for pattern, k in _SITE_KIND if re.search(pattern, url, re.IGNORECASE)), "")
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
    doesn't look like a download. media_search, not web search, is the tool that searches torrent indexes and app stores."""
    q = query.lower()
    return next((category for pattern, category in _INTENT if re.search(pattern, q)), "")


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
            0 if row.get("magnet") else 1 if row.get("download") or row.get("md5") or row.get("zlib") else 2)
