"""Long lists on social sites, read to the end instead of the first screenful: a YouTube playlist (Watch later, Liked videos,
the saved-playlists library, any channel's videos), an X timeline / bookmarks / likes / list, a Pinterest board, a TikTok
profile. Each page loads more as it is scrolled and many unload what scrolled away, so harvest.scroll_collect reads after every
scroll and merges. Public YouTube playlists and channels come from yt-dlp's own paging instead (no scrolling, no Chrome).

Read-only: scrolling and DOM reads in the signed-in agent Chrome. Nothing is liked, followed, saved or posted."""
import asyncio
import re
from urllib.parse import parse_qs, urlparse

import chrome
import harvest

_HINT = "call social_fetch again"


def _clean_title(title: str, suffix: str) -> str:
    """A page title without the site name and the unread-notification count ("(9+) Watch later - YouTube")."""
    return re.sub(r"^\(\d+\+?\)\s*", "", title).removesuffix(suffix).strip()


def tidy(text: str, limit: int = 240) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    return text if len(text) <= limit else text[:limit - 1] + "…"


# ---------------------------------------------------------------- YouTube

# Each tile: a video (its watch id) or, in the playlists library, a playlist (its list id). The tile's own text lines carry
# the title, channel, views/age and duration, whatever YouTube calls the element this month.
_YT_JS = """() => {
  const tiles = document.querySelectorAll('ytd-playlist-video-renderer, ytd-rich-item-renderer, ytd-video-renderer, ' +
    'ytd-grid-video-renderer, ytd-playlist-renderer, ytd-grid-playlist-renderer, yt-lockup-view-model, ytd-compact-video-renderer');
  const out = [], seen = new Set();
  for (const t of tiles) {
    const pl = t.querySelector('a[href*="/playlist?list="]'), v = t.querySelector('a[href*="watch?v="], a[href*="/shorts/"]');
    let id = '', kind = '';
    if (pl && (!v || /playlist/i.test(t.innerText) || /view full playlist/i.test(t.innerText))) {
      id = (pl.getAttribute('href').match(/list=([\\w-]+)/) || [])[1]; kind = 'playlist';
    } else if (v) {
      id = (v.getAttribute('href').match(/(?:v=|shorts\\/)([\\w-]{6,})/) || [])[1]; kind = 'video';
    }
    if (!id || seen.has(id)) continue; seen.add(id);
    const title = (t.querySelector('#video-title, a#video-title-link, h3, [id=video-title]') || {}).innerText;
    const lines = t.innerText.split('\\n').map(s => s.trim()).filter(Boolean);
    out.push({id, kind, title: (title || '').trim(), lines: lines.slice(0, 6)});
  }
  return out; }"""


def _yt_line(item: dict) -> str:
    kind, vid = item["kind"], item["id"]
    url = f"https://www.youtube.com/playlist?list={vid}" if kind == "playlist" else f"https://www.youtube.com/watch?v={vid}"
    lines = [ln for ln in item["lines"] if not re.fullmatch(r"\d+|view full playlist|now playing|•", ln, re.I)]
    title = item["title"] or (lines[0] if lines else "")
    rest = [ln for ln in lines if ln != title][:4]
    return f"- {url} · {tidy(title, 140)}" + (" · " + " · ".join(tidy(r, 90) for r in rest) if rest else "")


def is_youtube_list(parts: list[str], query: dict) -> bool:
    """A playlist, a channel's tabs, or a library page: not a single video."""
    if not parts:
        return False
    return parts[0] in ("playlist", "feed", "channel", "c", "user") or parts[0].startswith("@") or ("list" in query and parts[0] == "watch")


async def _ytdlp_list(url: str, limit: int) -> tuple[str, list[dict]]:
    """A public playlist or channel through yt-dlp's flat listing, which pages the whole list itself."""
    import yt_dlp

    def run():
        opts = {"quiet": True, "skip_download": True, "extract_flat": "in_playlist", "playlistend": limit, "socket_timeout": 25}
        with yt_dlp.YoutubeDL(opts) as ydl:
            return ydl.extract_info(url, download=False)
    info = await asyncio.to_thread(run)
    entries = [e for e in (info.get("entries") or []) if e and e.get("id")]
    return info.get("title") or "", entries


def _fmt_seconds(n) -> str:
    if not n:
        return ""
    n = int(n)
    return f"{n // 3600}:{n % 3600 // 60:02d}:{n % 60:02d}" if n >= 3600 else f"{n // 60}:{n % 60:02d}"


async def youtube_list(url: str, limit: int) -> str:
    """Every video of a YouTube playlist or channel tab, up to `limit`, or every playlist of a library page. Public playlists
    and channels use yt-dlp; Watch later, Liked videos, private playlists and the library pages are read in the signed-in Chrome."""
    parsed = urlparse(url)
    parts = [p for p in parsed.path.split("/") if p]
    query = parse_qs(parsed.query)
    list_id = (query.get("list") or [""])[0]
    private = list_id in ("WL", "LL") or parts[:1] == ["feed"]
    if not private:
        try:
            if parts[:1] == ["watch"]:
                url = f"https://www.youtube.com/playlist?list={list_id}"
            elif parts[:1] != ["playlist"] and not re.search(r"/(videos|shorts|streams|playlists)$", parsed.path):
                url = url.rstrip("/") + "/videos"  # a bare channel URL lists its tabs; its uploads are what's wanted
            title, entries = await _ytdlp_list(url, limit)
            if entries:
                rows = [f"- https://www.youtube.com/watch?v={e['id']} · {tidy(e.get('title') or '', 140)}"
                        + (f" · {e['uploader']}" if e.get("uploader") else "")
                        + (f" · {_fmt_seconds(e.get('duration'))}" if e.get("duration") else "") for e in entries[:limit]]
                more = "" if len(entries) < limit else f" (the first {limit}; ask for a larger num_results for more)"
                return f"YouTube {title}: {len(rows)} items{more}\n" + "\n".join(rows)
        except Exception:  # noqa: BLE001, S110 - private or blocked: the signed-in Chrome reads it as the user sees it
            pass
    async with chrome.session(url, _HINT, settle=6) as page:
        title = await page.title()
        found = await harvest.scroll_collect(page, _YT_JS, "id", limit)
    rows = [_yt_line(i) for i in found.items[:limit]]
    if not rows:
        return f"YouTube {_clean_title(title, ' - YouTube')}: no items rendered (the list may be empty, private, or the page needs a sign-in)"
    return f"YouTube {_clean_title(title, " - YouTube")} (via logged-in Chrome): {len(rows)} items\n" + "\n".join(rows) + "\n" + found.note(limit)


# ---------------------------------------------------------------- X

# One tweet per <article>. X's class names are generated and its data-testid hooks come and go, so this reads what stays
# put: the status link inside the article, the language-tagged body element, and the first text lines (name, @handle, date).
_X_JS = """() => [...document.querySelectorAll('article')].map(a => {
  const link = [...a.querySelectorAll('a[href*="/status/"]')].map(x => x.getAttribute('href')).find(h => /^\\/\\w+\\/status\\/\\d+$/.test(h));
  if (!link) return null;
  const body = [...a.querySelectorAll('[lang]')].find(e => e.tagName !== 'BUTTON');
  const lines = a.innerText.split('\\n').map(s => s.trim()).filter(Boolean);
  const reply = /^replying to/i.test(lines[3] || '');
  return {url: 'https://x.com' + link, who: lines.slice(0, 3).join(' '), text: body ? body.innerText : lines.slice(3).join(' '), reply};
}).filter(Boolean)"""


def is_x_list(parts: list[str]) -> bool:
    """Bookmarks, a list, likes, replies, media, or anything under /i/: pages the public API routes can't read."""
    return bool(parts) and (parts[0] == "i" or (len(parts) >= 2 and parts[1] in ("likes", "with_replies", "media", "highlights", "followers_you_follow")))


async def x_chrome(path: str, limit: int) -> str:
    """A timeline-style X page in the signed-in Chrome: a profile (and its replies/media/likes tabs), bookmarks, a list, a
    search. X unloads tweets that scrolled away, so each scroll is read and merged."""
    url = "https://x.com/" + path.strip("/")
    async with chrome.session(url, _HINT, settle=8) as page:
        title = await page.title()
        found = await harvest.scroll_collect(page, _X_JS, "url", limit, patience=14)
    rows = [f"--- {i['who']} · {i['url']}\n{tidy(i['text'], 600)}" for i in found.items[:limit]]
    if not rows:
        return f"X {title}: no posts rendered (empty, private, or the account isn't signed in)"
    return f"X {_clean_title(title, " / X")} (via logged-in Chrome): {len(rows)} posts\n" + "\n".join(rows) + "\n" + found.note(limit)


# ---------------------------------------------------------------- Pinterest, TikTok

_PIN_JS = """() => [...document.querySelectorAll('a[href*="/pin/"]')].map(a => {
  const m = (a.getAttribute('href') || '').match(/\\/pin\\/(\\d+)/); if (!m) return null;
  const img = a.querySelector('img');
  return {id: m[1], text: ((img && img.alt) || a.getAttribute('aria-label') || a.innerText || '').trim()};
}).filter(Boolean)"""

_TIKTOK_JS = """() => [...document.querySelectorAll('a[href*="/video/"]')].map(a => {
  const m = (a.getAttribute('href') || '').match(/\\/video\\/(\\d+)/); if (!m) return null;
  const img = a.querySelector('img');
  const box = a.closest('[data-e2e*="item"], li, div') || a;
  return {id: m[1], url: a.href, text: ((img && img.alt) || box.innerText || '').trim()};
}).filter(Boolean)"""


def _boards_js(user: str) -> str:
    """The boards on a profile page: links of the form /<user>/<board>/ (not the profile's own tabs)."""
    return ("() => [...document.querySelectorAll('a[href]')].map(a => { const m = (a.getAttribute('href') || '').match("
            f"/^\\/{re.escape(user)}\\/([\\w%.-]+)\\/$/i); if (!m || /^_|^(pins|boards|followers|following)$/.test(m[1])) return null;"
            " return {slug: m[1], text: (a.innerText || (a.querySelector('img') || {}).alt || a.getAttribute('aria-label') || '').trim()}; })"
            ".filter(Boolean)")


async def pinterest_chrome(url: str, limit: int) -> str:
    """Every pin of a board or of a user's saved/created pins (a board's RSS feed holds only the latest ~25); for a profile
    page, its boards (read one with its URL)."""
    parts = [p for p in urlparse(url).path.split("/") if p]
    async with chrome.session(url, _HINT, settle=6) as page:
        title = _clean_title(await page.title(), "")
        if len(parts) == 1:
            found = await harvest.scroll_collect(page, _boards_js(parts[0]), "slug", limit, patience=10)
            rows = [f"- https://www.pinterest.com/{parts[0]}/{b['slug']}/" + (f" · {tidy(b['text'].replace(chr(10), ' · '))}" if b["text"] else "")
                    for b in found.items[:limit]]
            if rows:
                return f"Pinterest {title}: {len(rows)} boards (read a board with its URL)\n" + "\n".join(rows)
        found = await harvest.scroll_collect(page, _PIN_JS, "id", limit)
    rows = [f"- https://www.pinterest.com/pin/{i['id']}/" + (f" · {tidy(i['text'])}" if i["text"] else "") for i in found.items[:limit]]
    if len(rows) < 2:  # a signed-out Pinterest shows a login wall in place of the pins
        raise RuntimeError("Pinterest shows no pins to this browser: sign in to Pinterest in the agent Chrome to read a whole board")
    return f"Pinterest {title} (via logged-in Chrome): {len(rows)} pins\n" + "\n".join(rows) + "\n" + found.note(limit)


async def tiktok_chrome(url: str, limit: int) -> str:
    """A TikTok profile's videos, scrolled to the end."""
    async with chrome.session(url, _HINT, settle=7) as page:
        title = await page.title()
        found = await harvest.scroll_collect(page, _TIKTOK_JS, "id", limit)
    rows = [f"- {i['url']}" + (f" · {tidy(i['text'])}" if i["text"] else "") for i in found.items[:limit]]
    if not rows:
        return f"TikTok {title}: no videos rendered"
    return f"TikTok {title} (via logged-in Chrome): {len(rows)} videos\n" + "\n".join(rows) + "\n" + found.note(limit)
