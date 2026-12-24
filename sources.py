"""Source-specific fetchers: Reddit (agent Chrome, Arctic Shift, RSS), YouTube transcripts. Plus URL routing."""
import asyncio
import random
import re
import time
from urllib.parse import quote, urlparse

import httpx

import chrome
import egress
import harvest
import transcribe
from providers import ProviderError
from store import trim

# Reddit anti-ban: RSS ~1 req/min unauthenticated. Descriptive UA, throttle, cache, backoff.
_REDDIT_UA = "macos:web-search-mcp:0.1.0 (by /u/govinda610)"
_RSS_MIN_INTERVAL = 60.0
_RSS_CACHE_TTL = 300.0
_rss_last_hit = 0.0
_rss_cache: dict = {}
_rss_lock = asyncio.Lock()  # one Reddit request at a time, so concurrent calls can't burst

ARCTIC = "https://arctic-shift.photon-reddit.com/api"


async def _throttled_reddit_get(url: str, timeout: int) -> str:
    """RSS GET with 60s min interval, 5-min cache, Retry-After backoff (max 3 attempts)."""
    async with _rss_lock:
        return await _reddit_get_locked(url, timeout)


def _retry_after(r) -> float:
    """Retry-After is seconds or an HTTP date; fall back to a minute."""
    value = r.headers.get("retry-after", r.headers.get("x-ratelimit-reset", "60")).split(",")[0]
    try:
        return float(value)
    except ValueError:
        from email.utils import parsedate_to_datetime
        try:
            return max(0.0, parsedate_to_datetime(value).timestamp() - time.time())
        except (TypeError, ValueError):
            return 60.0


_RETRY_CAP = 30.0  # don't hold the lock across long sleeps; fail fast instead


async def _reddit_get_locked(url: str, timeout: int) -> str:
    global _rss_last_hit
    now = time.time()
    if url in _rss_cache and now - _rss_cache[url][0] < _RSS_CACHE_TTL:
        return _rss_cache[url][1]
    wait = _RSS_MIN_INTERVAL - (now - _rss_last_hit)
    if wait > 0:  # don't hold the lock (and the caller) for up to a minute
        raise ProviderError(f"Reddit rate limit: retry in {int(wait) + 1}s")
    for attempt in range(3):
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True,
                                     headers={"User-Agent": _REDDIT_UA}) as c:
            r = await c.get(url)
        _rss_last_hit = time.time()
        if r.status_code == 429:
            retry_after = _retry_after(r)
            sleep_for = retry_after * (1 + 0.5 * attempt) + random.uniform(0, 5)
            if sleep_for > _RETRY_CAP:
                raise ProviderError(
                    f"Reddit rate-limited us; try again in {int(retry_after // 60) + 1} min")
            if attempt == 2:
                raise ProviderError("reddit 429: rate limit persists after 3 attempts")
            await asyncio.sleep(sleep_for)
            continue
        r.raise_for_status()
        _rss_cache[url] = (time.time(), r.text)
        trim(_rss_cache)
        return r.text


REDDIT_HOSTS = ("reddit.com", "redd.it")
YT_HOSTS = ("youtube.com", "youtu.be")


def _host_in(host: str, domains) -> bool:
    return any(host == d or host.endswith("." + d) for d in domains)


def classify(url: str) -> str:
    """Route a URL to a source handler: reddit | youtube | instagram | generic."""
    host = (urlparse(url).hostname or "").lower()
    if _host_in(host, REDDIT_HOSTS):
        return "reddit"
    if _host_in(host, YT_HOSTS):
        return "youtube"
    if _host_in(host, ("instagram.com",)):
        return "instagram"
    return "generic"


async def _reddit_rss(sub: str, sort: str, limit: int, timeout: int, window: str = "") -> str:
    """Subreddit feed via native RSS (unblocked, free); window is top's time span."""
    text = await _throttled_reddit_get(
        f"https://www.reddit.com/r/{sub}/{sort}.rss?limit={limit}" + (f"&t={window}" if window else ""), timeout)
    out = []
    for e in re.findall(r"<entry>(.*?)</entry>", text, re.S)[:limit]:
        title = re.search(r"<title>(.*?)</title>", e, re.S)
        link = re.search(r'href="([^"]+)"', e)
        author = re.search(r"/u/([^<]+)<", e)
        out.append(f"- {(title.group(1) if title else '?').strip()}"
                   f"\n  {(link.group(1) if link else '')} (u/{author.group(1) if author else '?'})")
    return "\n".join(out) if out else f"No entries for r/{sub}"


def _format_post_rss(text: str, target: str, limit: int = 10) -> str:
    import html as htmllib

    def clean(s):
        s = htmllib.unescape(re.sub(r"<[^>]+>", " ", s))
        s = re.sub(r"<!--.*?-->", " ", s, flags=re.S)
        return re.sub(r"\s+", " ", s).strip()

    entries = re.findall(r"<entry>(.*?)</entry>", text, re.S)
    out = []
    for i, e in enumerate(entries[:limit + 1]):  # the first entry is the post itself
        title = re.search(r"<title>(.*?)</title>", e, re.S)
        content = re.search(r'<content type="html">(.*?)</content>', e, re.S)
        if i == 0 and title:
            out.append("POST: " + clean(title.group(1)))
        if content:
            body = clean(content.group(1))
            if body:
                out.append(f"  > {body[:350]}")
    return "\n".join(out) if out else f"No content for {target}"


async def _resolve_share_link(url: str, timeout: int) -> str:
    """New-style /r/<sub>/s/<id> share links redirect to the real /comments/ URL."""
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=False,
                                 headers={"User-Agent": _REDDIT_UA}) as c:
        for method in (c.head, c.get):
            r = await method(url)
            location = r.headers.get("location")
            if r.is_redirect and location:
                return location.split("?")[0].split("#")[0]
    return url  # not a redirect after all; fall through and let the caller handle it


# ---- Reddit: several routes, first success wins, every success cached for 5 minutes ----
_CACHE_TTL = 300.0
_route_cache: dict = {}


def _cache_get(key):
    import profiles

    hit = _route_cache.get((profiles.current(), key))  # a route may be someone's signed-in Chrome: theirs alone
    if hit and time.time() - hit[0] < _CACHE_TTL:
        return hit[1]


def _cache_put(key, value):
    import profiles

    _route_cache[(profiles.current(), key)] = (time.time(), value)
    trim(_route_cache)


def _utc(ts) -> str:
    """'2026-08-05T16:03:56+0000' or epoch seconds -> '2026-08-05 16:03 UTC'."""
    if isinstance(ts, (int, float)):
        return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(ts))
    if not ts:
        return "?"
    return str(ts)[:16].replace("T", " ") + " UTC" if re.match(r"\d{4}-\d\d-\d\dT", str(ts)) else str(ts)


def _rows_text(rows: list[dict]) -> str:
    """Posts in the compact list format: title, url, then author, score, comments, date."""
    return "\n".join(
        f"- {r['title']}\n  {r['url']}\n  (u/{r.get('author', '?')}, score {r.get('score', '?')}, "
        f"{r.get('comments', '?')} comments{'' if r.get('date', '?') == '?' else ', ' + r['date']})" for r in rows)


async def _run_routes(key: tuple, routes: list, fallback: list | None = None) -> str:
    """Try (name, async fn) routes in order; a cached route answers at once. LoginRequired passes through.
    fallback[0] holds text from a route that answered but was incomplete: used if nothing else works."""
    for name, _ in routes:
        hit = _cache_get((name,) + key)
        if hit:
            return hit
    errors = []
    for name, fn in routes:
        try:
            text = await fn()
        except chrome.LoginRequired:
            raise
        except Exception as e:  # noqa: BLE001 - every route may fail; the reasons are reported together
            errors.append(f"{name}: {str(e) or type(e).__name__}")
            continue
        _cache_put((name,) + key, text)
        return text
    if fallback:
        return fallback[0]
    raise RuntimeError("Reddit unreadable, every route failed: " + "; ".join(errors))


# Page readers for the logged-in agent Chrome: DOM attributes only, nothing is clicked or typed.
_JS_FEED = """() => [...document.querySelectorAll('shreddit-post')].map(p => ({
  title: p.getAttribute('post-title'), permalink: p.getAttribute('permalink'), score: p.getAttribute('score'),
  comments: p.getAttribute('comment-count'), author: p.getAttribute('author'),
  created: p.getAttribute('created-timestamp'), sub: p.getAttribute('subreddit-prefixed-name')}))"""
_JS_POST = """() => { const p = document.querySelector('shreddit-post');
  const own = c => [...c.querySelectorAll('[slot=comment]')].find(e => e.closest('shreddit-comment') === c);
  return {post: p && {title: p.getAttribute('post-title'), author: p.getAttribute('author'),
    score: p.getAttribute('score'), sub: p.getAttribute('subreddit-prefixed-name'),
    text: (p.querySelector('[slot=text-body]') || {}).innerText || ''},
   comments: [...document.querySelectorAll('shreddit-comment')].map(c => ({id: c.getAttribute('thingid') || c.getAttribute('permalink'), author: c.getAttribute('author'),
    score: c.getAttribute('score'), depth: +c.getAttribute('depth') || 0, body: (own(c) || {}).innerText || ''}))} }"""
_JS_COMMENTS = "() => (" + _JS_POST + ")().comments"  # just the comments, with the id that lets a scroll-and-merge dedupe them
_JS_SEARCH = """() => [...document.querySelectorAll('[data-testid^=search-post]')].filter(u => u.querySelector('a[data-testid=post-title]')).map(u => {
  const a = u.querySelector('a[data-testid=post-title]'), t = u.querySelector('search-telemetry-tracker');
  let ctx = {}; try { ctx = JSON.parse(t.getAttribute('data-faceplate-tracking-context')); } catch (e) {}
  const m = u.innerText.match(/([\\d.,]+[kK]?) votes?\\W*([\\d.,]+[kK]?) comments?/);
  const age = (u.innerText.match(/\\b\\d+\\s?(?:s|min|m|h|d|w|mo|y|yr)\\s+ago/) || [])[0];
  return {title: a && a.getAttribute('aria-label'), permalink: a && a.getAttribute('href'),
    author: ctx.profile && ctx.profile.name, sub: ctx.subreddit && 'r/' + ctx.subreddit.name,
    score: m && m[1], comments: m && m[2], created: age, snippet: ctx.search && ctx.search.snippet}})"""


async def _chrome_read(url: str, read_js: str, key: str, limit: int, wait_for: str = ""):
    """The items `read_js` finds on `url` in a background tab, scrolled to the end or to `limit` and read after every scroll
    (harvest.scroll_collect), so a long feed or a thread with hundreds of comments isn't cut at the first screens."""
    if not chrome.endpoint():
        raise RuntimeError("CHROME_CDP_URL not set")
    async with chrome.session(url, settle=5) as page:
        if wait_for:  # content that loads after the page: wait for it, but not forever
            try:
                await page.wait_for_selector(wait_for, timeout=8000)
            except Exception:  # noqa: BLE001, S110 - e.g. a post with no comments
                pass
        first = await page.evaluate(_JS_POST) if read_js == _JS_COMMENTS else None
        found = await harvest.scroll_collect(page, read_js, key, limit)
    return first, found.items


def _chrome_rows(items: list, limit: int) -> list[dict]:
    rows = []
    for it in items:
        if not it.get("title") or not it.get("permalink"):
            continue
        link = it["permalink"]
        rows.append({"title": it["title"], "url": link if link.startswith("http") else "https://www.reddit.com" + link,
                     "author": it.get("author"), "score": it.get("score"), "comments": it.get("comments"),
                     "sub": it.get("sub"), "date": _utc(it.get("created")), "snippet": it.get("snippet") or ""})
    return rows[:limit]


async def _chrome_posts(url: str, limit: int, js: str = _JS_FEED) -> list[dict]:
    _, items = await _chrome_read(url, js, "permalink", limit)
    rows = _chrome_rows(items, limit)
    if not rows:
        raise RuntimeError("the page rendered no posts")
    return rows


async def _chrome_post(url: str, limit: int) -> str:
    data, comments = await _chrome_read(url, _JS_COMMENTS, "id", limit, "shreddit-comment")
    post = data.get("post")
    if not post:
        raise RuntimeError("the page rendered no post")
    lines = [f"POST: {post['title']} ({post['sub']}, u/{post['author']}, score {post['score']})"]
    if post["text"].strip():
        lines.append(post["text"].strip()[:3000])
    lines.append("COMMENTS:")
    for c in comments[:limit]:
        body = c["body"].replace("\n", " ").strip()[:350] or "(media or deleted)"
        lines.append("  " * (c["depth"] + 1) + f"> [u/{c['author']}, {c['score']}] {body}")
    return "\n".join(lines)


async def _arctic_get(path: str, params: dict, timeout: int) -> list:
    async with httpx.AsyncClient(timeout=timeout, headers={"User-Agent": _REDDIT_UA}) as c:
        r = await c.get(f"{ARCTIC}/{path}", params=params)
        r.raise_for_status()
    data = r.json().get("data")
    return data if isinstance(data, list) else []


def _arctic_rows(posts: list, limit: int) -> list[dict]:
    return [{"title": p.get("title", "?"), "url": "https://www.reddit.com" + p.get("permalink", ""),
             "author": p.get("author"), "score": p.get("score"), "comments": p.get("num_comments", 0),
             "sub": "r/" + p.get("subreddit", "?"), "date": _utc(p.get("created_utc", 0))} for p in posts[:limit]]


def _flatten_comments(nodes: list, depth: int = 0) -> list[tuple[int, dict]]:
    """Arctic's comment tree as (depth, comment) in reading order."""
    out = []
    for n in nodes:
        cm = n["data"] if isinstance(n, dict) and isinstance(n.get("data"), dict) else n
        if not isinstance(cm, dict):
            continue
        out.append((depth, cm))
        replies = cm.get("replies")
        if isinstance(replies, dict):
            out += _flatten_comments((replies.get("data") or {}).get("children") or [], depth + 1)
    return out


async def _arctic_post(post_id: str, timeout: int, limit: int = 10):
    """(text, comment count, post age in seconds) from the Arctic Shift archive (free, no auth), or None."""
    async with httpx.AsyncClient(timeout=timeout, headers={"User-Agent": _REDDIT_UA}) as c:
        post_r, comments_r = await asyncio.gather(
            c.get(f"{ARCTIC}/posts/ids", params={"ids": post_id}),
            c.get(f"{ARCTIC}/comments/tree", params={"link_id": post_id, "limit": limit + 2}))
    post_r.raise_for_status()
    comments_r.raise_for_status()
    posts = post_r.json().get("data") or []
    if not posts:
        return None
    post = posts[0]
    lines = [f"POST: {post.get('title', '')} (r/{post.get('subreddit', '?')}, "
             f"u/{post.get('author', '?')}, score {post.get('score', '?')})"]
    if post.get("selftext"):
        lines.append(post["selftext"][:3000])
    lines.append("COMMENTS:")
    found = 0
    for depth, cm in _flatten_comments(comments_r.json().get("data") or [])[:limit]:
        body = (cm.get("body") or "").replace("\n", " ")[:350]
        if body:
            found += 1
            lines.append("  " * (depth + 1) + f"> [u/{cm.get('author', '?')}, {cm.get('score', '?')}] {body}")
    return "\n".join(lines), found, time.time() - post.get("created_utc", 0)


async def _arctic_posts(params: dict, limit: int, timeout: int) -> list[dict]:
    rows = _arctic_rows(await _arctic_get("posts/search", {**params, "limit": min(limit, 100)}, timeout), limit)
    if not rows:
        raise RuntimeError("no posts found")
    return rows


async def _arctic_sub(sub: str, limit: int, timeout: int) -> str:
    """A subreddit's newest posts from the Arctic Shift archive (minutes behind Reddit). Its scores
    are frozen at ingest, so hot/top order can't be rebuilt; the note says so."""
    rows = await _arctic_posts({"subreddit": sub, "sort": "desc"}, limit, timeout)
    return ("(via Arctic Shift archive: newest posts only, scores frozen at ingest; Reddit's own "
            "hot/top order is unavailable)\n" + _rows_text(rows))


_SEARCH_SORT = {"relevance": "relevance", "new": "new", "top": "top", "comments": "comments"}


async def reddit_search_rows(query: str, subreddit: str = "", sort: str = "relevance", limit: int = 10,
                             timeout: int = 15) -> tuple[str, list[dict]]:
    """(route label, posts) matching query: Chrome search page, then Arctic Shift query search."""
    sub = subreddit.removeprefix("r/").strip("/")
    key = ("search", query, sub, sort, limit)
    chrome_sort = _SEARCH_SORT.get(sort, "relevance")
    base = f"https://www.reddit.com/r/{sub}/search/" if sub else "https://www.reddit.com/search/"
    url = f"{base}?q={quote(query)}&sort={chrome_sort}" + ("&restrict_sr=1" if sub else "")
    # Arctic's query search needs a subreddit and times out on windows over ~30 days; it can't search site-wide.
    arctic = {"query": query, "sort": "desc", "subreddit": sub,
              "after": time.strftime("%Y-%m-%d", time.gmtime(time.time() - 30 * 86400))}

    async def via_chrome():
        return "agent Chrome", await _chrome_posts(url, limit, _JS_SEARCH)

    async def via_arctic():
        if not sub:
            raise RuntimeError("Arctic Shift can only search inside one subreddit (last 30 days)")
        return "Arctic Shift archive, last 30 days only", await _arctic_posts(arctic, limit, timeout)

    return await _run_routes(key, [("chrome", via_chrome), ("arctic", via_arctic)])


async def reddit_search(query: str, subreddit: str = "", sort: str = "relevance", limit: int = 10) -> str:
    """Posts matching query, site-wide or in one subreddit. sort: relevance | new | top | comments."""
    label, rows = await reddit_search_rows(query, subreddit, sort, limit)
    return f"(via {label})\n" + _rows_text(rows)


async def reddit_fetch(target: str, sort: str = "hot", limit: int = 15, timeout: int = 15,
                       window: str = "week") -> str:
    """target: post URL, subreddit (r/x or URL), or user (u/x or URL). Posts: Arctic Shift -> Chrome -> RSS.
    Subreddit feeds: Chrome -> RSS -> Arctic newest. Users: Arctic -> Chrome. window: top's time span."""
    target = target.strip()
    if target.startswith(("http://", "https://")):
        target = target.split("?")[0].split("#")[0]
        if re.search(r"/r/[^/]+/s/[A-Za-z0-9]+/?$", target):
            target = await _resolve_share_link(target, timeout)
        if m := re.search(r"/comments/([a-z0-9]+)", target):
            return await _reddit_post(target.rstrip("/"), m.group(1), limit, timeout)
        if m := re.search(r"reddit\.com/(?:user|u)/([\w-]+)", target):
            return await _reddit_user(m.group(1), limit, timeout)
        if m := re.search(r"reddit\.com/r/(\w+)(?:/(hot|new|top|best))?/?$", target):
            return await _reddit_sub(m.group(1), m.group(2) or sort, limit, timeout, window)
        raise RuntimeError(f"not a Reddit post, subreddit or user URL: {target}")
    if m := re.match(r"^/?(?:u|user)/([\w-]+)/?$", target):
        return await _reddit_user(m.group(1), limit, timeout)
    return await _reddit_sub(target.removeprefix("r/").strip("/"), sort, limit, timeout, window)


async def _reddit_post(url: str, post_id: str, limit: int, timeout: int) -> str:
    fallback = []

    async def via_arctic():
        found = await _arctic_post(post_id, timeout, limit)
        if not found:
            raise RuntimeError("post not in the archive")
        text, comments, age = found
        text = "(via Arctic Shift archive)\n" + text
        if comments == 0 and age < 2 * 86400:  # the archive lags: a fresh post's comments aren't in yet
            fallback.append(text)
            raise RuntimeError("archive copy has no comments yet (post is under 2 days old)")
        return text

    async def via_chrome():
        return "(via agent Chrome)\n" + await _chrome_post(url, limit)

    async def via_rss():
        return "(via Reddit RSS)\n" + _format_post_rss(await _throttled_reddit_get(url + f".rss?limit={limit}", timeout), url, limit)

    return await _run_routes(("post", post_id, "", limit), [("arctic", via_arctic), ("chrome", via_chrome),
                                                            ("rss", via_rss)], fallback)


async def _reddit_sub(sub: str, sort: str, limit: int, timeout: int, window: str) -> str:
    path = f"https://www.reddit.com/r/{sub}/{sort}/" + (f"?t={window}" if sort == "top" else "")

    async def via_chrome():
        return "(via agent Chrome)\n" + _rows_text(await _chrome_posts(path, limit))

    async def via_rss():
        return "(via Reddit RSS)\n" + await _reddit_rss(sub, sort, limit, timeout, window if sort == "top" else "")

    async def via_arctic():
        return await _arctic_sub(sub, limit, timeout)

    return await _run_routes(("sub", sub, f"{sort}/{window}" if sort == "top" else sort, limit),
                             [("chrome", via_chrome), ("rss", via_rss), ("arctic", via_arctic)])


async def _reddit_user(name: str, limit: int, timeout: int) -> str:
    async def via_arctic():
        return "(via Arctic Shift archive)\n" + _rows_text(await _arctic_posts({"author": name, "sort": "desc"}, limit, timeout))

    async def via_chrome():
        return "(via agent Chrome)\n" + _rows_text(await _chrome_posts(f"https://www.reddit.com/user/{name}/submitted/", limit))

    return await _run_routes(("user", name, "", limit), [("arctic", via_arctic), ("chrome", via_chrome)])



def _yt_id(url: str) -> str:
    m = (re.search(r"[?&]v=([\w-]{11})", url) or re.search(r"youtu\.be/([\w-]{11})", url)
         or re.search(r"/(?:shorts|live|embed)/([\w-]{11})", url))
    if not m:
        raise ProviderError("no YouTube video id found in URL")
    return m.group(1)


_CAPTIONS = "youtube-captions"  # egress route name: YouTube blocks an address for captions only, its pages still open


def _fetch_captions(vid: str, languages: list[str]):
    """A video's captions. YouTube refuses captions to many server addresses: then leave from another exit,
    and remember the one that worked. When every route fails, the direct route's error is raised."""
    from requests import RequestException
    from youtube_transcript_api import RequestBlocked, YouTubeTranscriptApi
    from youtube_transcript_api.proxies import GenericProxyConfig

    known, errors = egress.learned(_CAPTIONS), {}
    for proxy in egress.order(_CAPTIONS):
        config = GenericProxyConfig(http_url=proxy, https_url=proxy) if proxy else None
        try:
            fetched = YouTubeTranscriptApi(proxy_config=config).fetch(vid, languages=languages)
        except (RequestBlocked, RequestException) as e:  # this route is blocked or down
            errors[proxy] = e
            if proxy and proxy == known:
                egress.forget(_CAPTIONS)
            continue
        if proxy and proxy != known:
            egress.learn(_CAPTIONS, proxy)
        return fetched
    raise errors[None]


async def youtube_transcript(url: str, lang: str = "en") -> str:
    """Transcript for a YouTube video (captions or auto-generated), one [mm:ss] mark about every
    30 seconds so passages can be cited. Free, no API key."""
    from youtube_transcript_api import NoTranscriptFound, TranscriptsDisabled

    vid = _yt_id(url)
    try:
        fetched = await asyncio.to_thread(_fetch_captions, vid, [lang, "en", "hi"])
    except (NoTranscriptFound, TranscriptsDisabled):  # no captions at all: listen to the audio instead
        segments = await transcribe.transcribe(f"https://www.youtube.com/watch?v={vid}")
        return f"(video {vid}, no captions; transcribed locally with Whisper)\n" + _timed(segments)
    return f"(video {vid}, language {fetched.language_code})\n" + _timed((sn.start, sn.text) for sn in fetched)


def _timed(snippets) -> str:
    """Text with a [m:ss] mark about every 30 seconds."""
    lines, next_mark = [], 0.0
    for start, text in snippets:
        if start >= next_mark:
            lines.append(f"\n[{int(start // 60)}:{int(start % 60):02d}]")
            next_mark = start + 30
        lines.append(text)
    return " ".join(lines).strip()


async def youtube_comments(url: str, limit: int = 20) -> str:
    """Top comments of a YouTube video via yt-dlp (no download, no key), capped at limit."""
    import yt_dlp

    vid = _yt_id(url)

    def extract():
        opts = {"quiet": True, "skip_download": True, "getcomments": True, "socket_timeout": 25, "no_warnings": True,
                "ignore_no_formats_error": True,
                "extractor_args": {"youtube": {"max_comments": [str(limit), str(limit), "0", "0"], "comment_sort": ["top"]}}}
        with yt_dlp.YoutubeDL(opts) as ydl:
            return ydl.extract_info(f"https://www.youtube.com/watch?v={vid}", download=False)

    info = await asyncio.to_thread(extract)
    comments = (info.get("comments") or [])[:limit]
    out = [f"{info.get('title', vid)} · {info.get('comment_count', len(comments))} comments (top {len(comments)})"]
    for c in comments:
        indent = "    " if c.get("parent") not in (None, "root") else ""
        out.append(f"{indent}- {c.get('author', '?')} · {c.get('like_count', 0)} likes: "
                   f"{(c.get('text') or '').replace(chr(10), ' ')[:500]}")
    return "\n".join(out) if comments else out[0] + "\n(no comments, or they are disabled)"
