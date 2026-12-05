"""Read public social posts without logging in: X/Twitter (fxtwitter, then X's own embed
endpoint), Bluesky (public AppView), Telegram channels (t.me/s web preview) and Instagram
profiles (the web app's JSON, often rate-limited)."""
import asyncio
import html as htmllib
import json
import random
import re
from urllib.parse import parse_qs, quote, urlparse

import chrome
from net import http


def _clean(text: str) -> str:
    text = re.sub(r"<br\s*/?>", "\n", text or "")
    return htmllib.unescape(re.sub(r"<[^>]+>", "", text)).strip()


def _tweet(t: dict) -> str:
    media = [m.get("url", "") for m in (t.get("media") or {}).get("all", [])]
    lines = [f"@{t['author']['screen_name']} ({t['author'].get('name', '')}) · {t.get('created_at', '')}",
             t.get("text", ""),
             f"{t.get('likes', 0)} likes · {t.get('retweets', 0)} reposts · {t.get('replies', 0)} replies"
             + (f" · {t['views']} views" if t.get("views") else "") + f" · {t.get('url', '')}"]
    if media:
        lines.append("media: " + " ".join(media))
    if t.get("quote"):
        lines.append("quoting:\n  " + _tweet(t["quote"]).replace("\n", "\n  "))
    return "\n".join(lines)


async def x_post(user: str, post_id: str) -> str:
    try:
        return _tweet((await http(f"https://api.fxtwitter.com/{user}/status/{post_id}")).json()["tweet"])
    except Exception:  # noqa: BLE001 - fxtwitter is a community service; X's embed endpoint is the backup
        t = (await http(f"https://cdn.syndication.twimg.com/tweet-result?id={post_id}&token=a")).json()
        return (f"@{t['user']['screen_name']} ({t['user'].get('name', '')}) · {t.get('created_at', '')}\n"
                f"{t.get('text', '')}\n{t.get('favorite_count', 0)} likes · https://x.com/{user}/status/{post_id}")


async def _x_fxtwitter(url: str, tries: int = 3) -> dict:
    """fxtwitter's JSON. It answers 404 at random when its own rate limit trips, so retry a couple
    of times before giving up on it."""
    for attempt in range(tries):
        try:
            return (await http(url)).json()
        except Exception:  # a 404 here is transient, not a broken endpoint
            if attempt + 1 == tries:
                raise
            await asyncio.sleep(1.5 * (attempt + 1))


async def _x_syndication(user: str) -> tuple[dict, list[dict]]:
    """X's own embedded-timeline endpoint: the account and its top tweets, as JSON inside the page."""
    page = (await http(f"https://syndication.twitter.com/srv/timeline-profile/screen-name/{quote(user)}",
                       timeout=20)).text
    found = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', page, re.DOTALL)
    if not found:
        raise ValueError("no timeline data in X's embed page")
    timeline = json.loads(found.group(1))["props"]["pageProps"]["timeline"]["entries"]
    tweets = [e["content"]["tweet"] for e in timeline if e.get("content", {}).get("tweet")]
    if not tweets:
        raise ValueError("X's embed page had no tweets")
    return tweets[0]["user"], tweets


async def x_profile(user: str, limit: int) -> str:
    """An X account: a header line, then its recent posts. fxtwitter answers first; it rate-limits
    by IP (a 404 at random), so X's own embedded timeline is the fallback."""
    try:
        u = (await _x_fxtwitter(f"https://api.fxtwitter.com/{user}"))["user"]
        out = [(f"@{u['screen_name']} ({u.get('name', '')}) · {u.get('followers', 0):,} followers · "
                f"{u.get('following', 0):,} following · {u.get('tweets', 0):,} posts · joined {u.get('joined', '')}"),
               u.get("description", ""), ""]
    except Exception as e:  # noqa: BLE001 - the embed timeline below still has the account
        u, out = None, []
        note = f"fxtwitter: {e}"
    else:
        note = ""
    try:
        results = (await _x_fxtwitter(f"https://api.fxtwitter.com/2/profile/{user}/statuses"))["results"]
        out += [f"--- {p.get('created_at', '')} {p.get('url', '')}\n{p.get('text', '')}" for p in results[:limit]]
        return "\n".join(out)
    except Exception as e:  # noqa: BLE001 - the profile alone is still worth returning
        note = f"{note}; fxtwitter posts: {e}".strip("; ")
    try:
        user_info, tweets = await _x_syndication(user)
        if not out:
            out = [(f"@{user_info['screen_name']} ({user_info.get('name', '')}) · "
                    f"{user_info.get('followers_count', 0):,} followers · "
                    f"{user_info.get('friends_count', 0):,} following · "
                    f"{user_info.get('statuses_count', 0):,} posts · joined {user_info.get('created_at', '')[:10]}"),
                   user_info.get("description", ""), ""]
        out += [f"--- {t.get('created_at', '')} https://x.com/{user_info['screen_name']}/status/{t.get('id_str', '')}\n"
                f"{htmllib.unescape(t.get('full_text', ''))}" for t in tweets[:limit]]
        out.append("(X's embedded timeline: the account's top tweets, not its latest posts)")
        return "\n".join(out)
    except Exception as e:  # the account alone is still worth returning
        if out:
            out.append(f"(recent posts unavailable: {note}; {e})")
            return "\n".join(out)
        raise RuntimeError(f"{note}; {e}") from e


async def bluesky(handle: str, post_id: str, limit: int) -> str:
    api = "https://public.api.bsky.app/xrpc"
    if post_id:
        uri = quote(f"at://{handle}/app.bsky.feed.post/{post_id}", safe="")
        thread = (await http(f"{api}/app.bsky.feed.getPostThread?uri={uri}&depth=1")).json()["thread"]
        posts = [thread["post"]] + [r["post"] for r in thread.get("replies", [])[:limit] if "post" in r]
        out = []
    else:
        profile = (await http(f"{api}/app.bsky.actor.getProfile?actor={quote(handle)}")).json()
        feed = (await http(f"{api}/app.bsky.feed.getAuthorFeed?actor={quote(handle)}&limit={limit}")).json()["feed"]
        out = [(f"@{profile.get('handle', handle)} ({profile.get('displayName', '')}) · "
                f"{profile.get('followersCount', 0):,} followers · {profile.get('postsCount', 0):,} posts · "
                f"joined {profile.get('createdAt', '')[:10]}"), profile.get("description", ""), ""]
        posts = []
        for entry in feed:
            post = entry["post"]
            repost = (entry.get("reason") or {}).get("$type") == "app.bsky.feed.defs#reasonRepost"
            by = (entry.get("reason") or {}).get("by", {}).get("handle", "")
            posts.append((post, repost, by))
    if post_id:
        lines = [f"--- @{p['author']['handle']} · {p['record'].get('createdAt', '')[:16]} · {p.get('likeCount', 0)} likes · "
                 f"{p.get('replyCount', 0)} replies · "
                 f"https://bsky.app/profile/{p['author']['handle']}/post/{p['uri'].rsplit('/', 1)[-1]}"
                 f"\n{p['record'].get('text', '')}" for p in posts]
    else:
        lines = [f"--- {'reposted by @' + by + ' of ' if repost else ''}@{p['author']['handle']} · "
                 f"{p['record'].get('createdAt', '')[:16]} · {p.get('likeCount', 0)} likes · "
                 f"{p.get('replyCount', 0)} replies · "
                 f"https://bsky.app/profile/{p['author']['handle']}/post/{p['uri'].rsplit('/', 1)[-1]}"
                 f"\n{p['record'].get('text', '')}" for p, repost, by in posts]
    return "\n".join(out + lines)


async def telegram(channel: str, limit: int, query: str = "") -> str:
    """Latest posts of a public channel, or only those matching query (t.me/s/<channel>?q=)."""
    page = (await http(f"https://t.me/s/{channel}" + (f"?q={quote(query)}" if query else ""))).text
    title = re.search(r'<meta property="og:title" content="([^"]*)"', page)
    posts = re.findall(r'data-post="([^"]+)".*?(?:tgme_widget_message_text[^>]*>(.*?)</div>.*?)?'
                       r'<time[^>]*datetime="([^"]+)"', page, re.DOTALL)
    out = [f"Telegram channel {htmllib.unescape(title.group(1)) if title else channel} (t.me/{channel})"]
    for post, text, when in posts[-limit:][::-1]:
        out.append(f"--- {when[:16]} https://t.me/{post}\n{_clean(text) or '(media only)'}")
    return "\n".join(out) if len(out) > 1 else out[0] + "\n(no public posts; the channel may be private)"


async def instagram(user: str, limit: int) -> str:
    r = await http(f"https://www.instagram.com/api/v1/users/web_profile_info/?username={user}",
                   headers={"x-ig-app-id": "936619743392459"})
    u = r.json()["data"]["user"]
    out = [f"@{u['username']} ({u.get('full_name', '')}) · {u['edge_followed_by']['count']:,} followers · "
           f"{u['edge_owner_to_timeline_media']['count']:,} posts", u.get("biography", ""), ""]
    for edge in u["edge_owner_to_timeline_media"]["edges"][:limit]:
        n = edge["node"]
        caption = n["edge_media_to_caption"]["edges"]
        out.append(f"--- https://www.instagram.com/p/{n['shortcode']}/ · {n.get('edge_liked_by', {}).get('count', 0)} likes"
                   f"\n{caption[0]['node']['text'] if caption else ''}")
    return "\n".join(out)


# ---- sites read through the logged-in agent Chrome (chrome.py): DOM text only, never any action ----
_MAIN_JS = ("(() => { const m = document.querySelector('main, [role=main]') || document.body;"
            " return m.innerText; })()")
_HINT = "call social_fetch again"


async def _dom(url: str, limit: int, js: str = _MAIN_JS, scrolls: int = 0, timeout: int = 40) -> tuple[str, str]:
    """(final_url, text) of a page rendered in the agent Chrome; scrolls more as limit grows."""
    final, _, text = await chrome.render(url, timeout, _HINT, js=js, scrolls=scrolls or min(limit // 5, 6))
    return final, re.sub(r"\n{3,}", "\n\n", text).strip()


async def linkedin(parts: list[str], url: str, limit: int) -> str:
    """Profile (/in/), company (/company/, plus its About tab) or post/activity page, as the signed-in user sees it."""
    out = []
    if parts[0] == "company":
        base = f"https://www.linkedin.com/company/{parts[1]}/"
        _, about = await _dom(base + "about/", limit, scrolls=0)
        out.append(about[:3000])
        _, posts = await _dom(base + "posts/", limit)
        out.append("--- recent posts\n" + posts[:9000])
    elif parts[0] == "in":
        _, profile = await _dom(f"https://www.linkedin.com/in/{parts[1]}/", limit, scrolls=2)
        out.append(profile[:9000])
    else:
        _, post = await _dom(url, limit)
        out.append(post[:9000])
    return "\n".join(out)


async def facebook(url: str, limit: int) -> str:
    return (await _dom(url, limit))[1][:12000]


async def quora(url: str, limit: int) -> str:
    """A question with its answers (text as shown to the signed-in user)."""
    return (await _dom(url, limit, scrolls=min(max(limit // 3, 1), 8)))[1][:15000]


async def instagram_chrome(path: str, limit: int) -> str:
    """Profile or post through the signed-in Chrome: the header text plus recent post links with their alt text."""
    js = """(() => { const m = document.querySelector('main') || document.body;
        const head = m.innerText.split('\\n').slice(0, 25).join('\\n');
        const posts = [...m.querySelectorAll('a[href*="/p/"], a[href*="/reel/"]')].map(a =>
            a.href + ' ' + ((a.querySelector('img') || {}).alt || '')).filter((v, i, l) => l.indexOf(v) === i);
        return head + '\\n\\nposts:\\n' + posts.join('\\n'); })()"""
    if path.split("/")[0] in ("p", "reel", "tv"):
        js = _MAIN_JS
    _, text = await _dom(f"https://www.instagram.com/{path}", limit, js=js, scrolls=min(limit // 8, 4))
    return "(via logged-in Chrome)\n" + text[:9000]


def _meta(page: str, prop: str) -> str:
    m = re.search(rf'<meta[^>]+(?:property|name)="{prop}"[^>]+content="([^"]*)"', page)
    return htmllib.unescape(m.group(1)) if m else ""


async def threads(parts: list[str], url: str, limit: int) -> str:
    """A post's text from its public page tags; a profile (and posts the tags miss) from the signed-in Chrome."""
    if len(parts) >= 3 and parts[1] == "post":
        try:
            page = (await http(f"https://www.threads.com/@{parts[0].lstrip('@')}/post/{parts[2]}")).text
            if _meta(page, "og:description") and "log in" not in _meta(page, "og:title").lower():
                return f"{_meta(page, 'og:title')}\n{_meta(page, 'og:description')}\n{url}"
        except Exception:  # noqa: BLE001, S110 - public tags are best-effort; the signed-in Chrome follows
            pass
    return "(via logged-in Chrome)\n" + (await _dom(f"https://www.threads.com/{parts[0]}", limit))[1][:9000]


async def tiktok(parts: list[str], url: str, limit: int) -> str:
    """A video via yt-dlp (metadata, no download; Tor when TikTok is blocked here), a profile via yt-dlp's
    listing then the signed-in Chrome."""
    import yt_dlp

    import fetch

    def extract(proxy: str | None, flat: bool):
        opts = {"quiet": True, "skip_download": True, "socket_timeout": 25, "extract_flat": flat,
                "playlistend": limit, "proxy": proxy}
        with yt_dlp.YoutubeDL(opts) as ydl:
            return ydl.extract_info(url, download=False)

    is_video = len(parts) >= 3 and parts[1] == "video"
    info = None
    for proxy in (None, fetch.TOR):
        try:
            info = await asyncio.to_thread(extract, proxy, not is_video)
            break
        except Exception:  # noqa: BLE001, S112 - blocked or rate-limited: try Tor, then Chrome
            continue
    if info and is_video:
        return (f"@{info.get('uploader')} · {info.get('title', '')}\n{info.get('like_count', 0)} likes · "
                f"{info.get('comment_count', 0)} comments · {info.get('view_count', 0)} views · "
                f"{info.get('repost_count', 0)} shares · {info.get('webpage_url', url)}\n{info.get('description', '')}")
    if info and info.get("entries"):
        return f"TikTok @{parts[0].lstrip('@')}\n" + "\n".join(
            f"--- {e.get('url') or e.get('webpage_url')}\n{e.get('title') or e.get('description') or ''}"
            for e in info["entries"][:limit])
    if is_video:  # oEmbed still gives the caption and author when yt-dlp is blocked
        r = (await http(f"https://www.tiktok.com/oembed?url={quote(url, safe='')}")).json()
        return f"@{r.get('author_name')} · {r.get('title', '')}\n{r.get('author_url', '')}"
    return "(via logged-in Chrome)\n" + (await _dom(f"https://www.tiktok.com/{parts[0]}", limit))[1][:9000]


async def pinterest(parts: list[str], url: str, limit: int) -> str:
    """A pin via oEmbed, a board or user feed via RSS; Chrome when neither answers."""
    try:
        if parts[0] == "pin":
            r = (await http(f"https://www.pinterest.com/oembed.json?url={quote(url.split('?')[0], safe='')}")).json()
            return f"{r.get('title', '')}\nby {r.get('author_name', '')} ({r.get('author_url', '')})\n{url}"
        rss = (await http(f"https://www.pinterest.com/{'/'.join(parts[:2])}/{'feed' if len(parts) == 1 else ''}.rss"
                          .replace("//.rss", ".rss"))).text
        items = re.findall(r"<item>.*?<title>(.*?)</title>.*?<link>(.*?)</link>", rss, re.DOTALL)
        if items:
            return "\n".join(f"- {_clean(t)}\n  {link.strip()}" for t, link in items[:limit])
    except Exception:  # noqa: BLE001, S110 - fall through to the signed-in Chrome
        pass
    return "(via logged-in Chrome)\n" + (await _dom(url, limit))[1][:9000]


async def tumblr(blog: str, post_id: str, limit: int) -> str:
    """A blog's public RSS feed; with a post id, that entry."""
    rss = (await http(f"https://{blog}.tumblr.com/rss")).text
    items = re.findall(r"<item>(.*?)</item>", rss, re.DOTALL)
    if post_id:
        items = [i for i in items if f"/post/{post_id}" in i] or items
    out = [f"Tumblr {blog}.tumblr.com"]
    for item in items[:1 if post_id else limit]:
        title = re.search(r"<title>(.*?)</title>", item, re.DOTALL)
        link = re.search(r"<link>(.*?)</link>", item)
        when = re.search(r"<pubDate>(.*?)</pubDate>", item)
        body = re.search(r"<description>(.*?)</description>", item, re.DOTALL)
        out.append(f"--- {when.group(1) if when else ''} {link.group(1) if link else ''}\n"
                   f"{_clean(title.group(1)) if title else ''}\n{_clean(_clean(body.group(1)))[:1500] if body else ''}")
    return "\n".join(out)


_DISCORD_JS = """() => [...document.querySelectorAll('li[id^="chat-messages-"]')].map(li => {
    const t = li.querySelector('time'), a = li.querySelector('[id^="message-username-"]'),
          c = li.querySelector('[id^="message-content-"]');
    return {id: li.id, when: t ? t.getAttribute('datetime') : '', author: a ? a.innerText.split('\\n')[0] : '',
            text: c ? c.innerText : ''}; })"""


_DISCORD_UP_JS = """() => { let e = document.querySelector('li[id^="chat-messages-"]');
    while (e && !(e.scrollHeight > e.clientHeight + 50 && /auto|scroll/.test(getComputedStyle(e).overflowY)))
        e = e.parentElement;
    if (e) e.scrollTop = 0; }"""


async def discord(url: str, limit: int, query: str = "") -> str:
    """Messages of a channel the logged-in account can already see: read from the rendered page (DOM
    only, no token, no API calls), scrolling up slowly for older ones. Never posts or joins."""
    seen: dict[str, dict] = {}
    async with chrome.session(url, _HINT, settle=10) as page:
        for _ in range(8):  # each pass loads ~50 older messages; bounded so a huge limit can't hammer
            before = len(seen)
            for m in await page.evaluate(_DISCORD_JS):
                seen.setdefault(m["id"], m)
            if len(seen) >= limit or (_ and len(seen) == before):
                break
            await page.evaluate(_DISCORD_UP_JS)
            await asyncio.sleep(random.uniform(3, 5))
        title = await page.title()
    ordered = sorted(seen.values(), key=lambda m: int(m["id"].rsplit("-", 1)[-1]))
    last, out = "", [f"Discord {title} · {url}"]
    for m in ordered[-limit:]:
        if m["author"]:
            last = m["author"].strip(" ,")  # follow-up messages in a group carry no author of their own
        out.append(f"--- {m['when'][:16]} {(m['author'] or last).strip(' ,')}\n{m['text']}")
    return "\n".join(out) if len(out) > 1 else out[0] + "\n(no messages rendered; open the channel in the agent Chrome first)"


async def mastodon(host: str, parts: list[str], limit: int) -> str:
    """Public instance API: a status, an account's statuses, or a hashtag timeline."""
    api = f"https://{host}/api"
    if parts[0].startswith("@") and len(parts) >= 2 and parts[1].isdigit():
        s = (await http(f"{api}/v1/statuses/{parts[1]}")).json()
        return _toot(s)
    if parts[0] == "tags":
        posts = (await http(f"{api}/v1/timelines/tag/{parts[1]}?limit={limit}")).json()
    else:
        acct = (await http(f"{api}/v1/accounts/lookup?acct={parts[0].lstrip('@')}")).json()
        posts = (await http(f"{api}/v1/accounts/{acct['id']}/statuses?limit={limit}&exclude_replies=true")).json()
    return "\n".join(_toot(p) for p in posts[:limit])


def _toot(s: dict) -> str:
    if s.get("reblog"):  # a boost has no text of its own: show the boosted post
        return f"--- @{s['account']['acct']} boosted:\n" + _toot(s["reblog"])
    a = s["account"]
    return (f"--- @{a['acct']} · {s['created_at'][:16]} · {s.get('favourites_count', 0)} favs · "
            f"{s.get('reblogs_count', 0)} boosts · {s.get('url', '')}\n{_clean(s.get('content', ''))}")


_HOSTS = {"x.com": "x", "twitter.com": "x", "fxtwitter.com": "x", "vxtwitter.com": "x", "t.me": "telegram",
          "telegram.me": "telegram", "bsky.app": "bluesky", "instagram.com": "instagram",
          "linkedin.com": "linkedin", "facebook.com": "facebook", "fb.com": "facebook", "m.facebook.com": "facebook",
          "threads.com": "threads", "threads.net": "threads", "tiktok.com": "tiktok", "quora.com": "quora",
          "pinterest.com": "pinterest", "discord.com": "discord"}
_NOT_FEDIVERSE = ("medium.com", "youtube.com", "github.com", "substack.com", "gitlab.com")


def parse(target: str) -> tuple[str, list[str]]:
    """Map a URL or @handle to (network, path parts). Bare @handles are X accounts, @user@host Mastodon,
    and for Mastodon the first part is the instance host."""
    target = target.strip()
    fedi = re.fullmatch(r"@([\w.-]+)@([\w-]+(?:\.[\w-]+)+)", target)
    if fedi:
        return "mastodon", [fedi.group(2), "@" + fedi.group(1)]
    if target.startswith("@"):
        return ("bluesky", [target[1:]]) if "." in target else ("x", [target[1:]])
    parsed = urlparse(target if "//" in target else "https://" + target)
    host = (parsed.hostname or "").removeprefix("www.").removeprefix("mobile.")
    parts = [p for p in parsed.path.split("/") if p]
    network = _HOSTS.get(host) or next((n for d, n in _HOSTS.items() if host.endswith("." + d)), None)
    if host.endswith(".tumblr.com") and host != "www.tumblr.com":
        return "tumblr", [host.removesuffix(".tumblr.com"), *parts]
    if not network and parts and (parts[0].startswith("@") or parts[0] == "tags") and "." in host \
            and not any(host.endswith(d) for d in _NOT_FEDIVERSE):
        return "mastodon", [host, *parts]
    if not network or not parts:
        raise ValueError(f"not a supported social profile/post (X, Bluesky, Telegram, Instagram, LinkedIn, "
                         f"Facebook, Threads, TikTok, Quora, Pinterest, Tumblr, Mastodon, Discord): {target!r}")
    return network, parts


def is_social(url: str) -> bool:
    try:
        parse(url)
        return True
    except ValueError:
        return False


_HINTS = {"x": "For X, try a post URL (x.com/<user>/status/<id>) or fetch_page on the profile URL.",
          "bluesky": "For Bluesky, try a post URL (bsky.app/profile/<handle>/post/<rkey>) or fetch_page on the URL.",
          "telegram": "For Telegram, fetch_page on the channel preview (t.me/s/<channel>).",
          "instagram": "For Instagram, try again in a few minutes or fetch_page on the URL.",
          "linkedin": "For LinkedIn, the page must be visible to the signed-in account.",
          "facebook": "For Facebook, the post must be visible to the signed-in account.",
          "threads": "For Threads, try a post URL or fetch_page on the URL.",
          "tiktok": "For TikTok, try a video URL or fetch_page on the URL.",
          "quora": "For Quora, the question must be visible to the signed-in account.",
          "pinterest": "For Pinterest, try a pin URL or fetch_page on the URL.",
          "tumblr": "For Tumblr, fetch_page on the blog's RSS feed.",
          "mastodon": "For Mastodon, fetch_page on the post URL.",
          "discord": "For Discord, open the channel in the agent Chrome first."}


async def _read(network: str, parts: list[str], url: str, limit: int) -> str:
    if network == "x":
        if len(parts) >= 3 and parts[1] == "status":
            return await x_post(parts[0], parts[2])
        return await x_profile(parts[0], limit)
    if network == "bluesky":
        if parts[0] == "profile":
            parts = parts[1:]
        post_id = parts[2] if len(parts) >= 3 and parts[1] == "post" else ""
        return await bluesky(parts[0], post_id, limit)
    if network == "telegram":
        q = parse_qs(urlparse(url).query).get("q", [""])[0]
        return await telegram(parts[1] if parts[0] == "s" and len(parts) > 1 else parts[0], limit, q)
    if network == "instagram":
        if parts[0] not in ("p", "reel", "tv"):
            try:
                return await instagram(parts[0], limit)
            except Exception:  # noqa: BLE001, S110 - rate-limited or walled: the logged-in Chrome is the fallback
                pass
        return await instagram_chrome("/".join(parts), limit)
    if network == "linkedin":
        return await linkedin(parts, url, limit)
    if network == "facebook":
        return await facebook(url, limit)
    if network == "threads":
        return await threads(parts, url, limit)
    if network == "tiktok":
        return await tiktok(parts, url, limit)
    if network == "quora":
        return await quora(url, limit)
    if network == "pinterest":
        return await pinterest(parts, url, limit)
    if network == "tumblr":
        return await tumblr(parts[0], parts[2] if len(parts) >= 3 and parts[1] == "post" else "", limit)
    if network == "mastodon":
        return await mastodon(parts[0], parts[1:], limit)
    return await discord(url, limit)


async def read(target: str, limit: int = 10) -> str:
    """Read a public post or profile. Failures say what to try next for that platform."""
    network, parts = parse(target)
    url = target if "//" in target else "https://" + target
    try:
        return await _read(network, parts, url, limit)
    except (ValueError, chrome.LoginRequired):
        raise
    except Exception as e:  # the caller shows the message, so it has to fit the platform
        raise ValueError(f"Could not read {target}: {e}. {_HINTS.get(network, '')}") from e
