"""Save what a plain web address leads to: a file, a Drive/OneDrive/SharePoint/MediaFire/Dropbox share link, the torrent on a
torrent's page, or the photos of a post. Videos and audio of the sites yt-dlp knows go to download.py.

A file comes in several parts at once when its server allows it. An interrupted one leaves a hidden folder next to where it
would have been saved, and the next call for the same address goes on from there."""
import asyncio
import base64
import contextlib
import hashlib
import html as htmllib
import mimetypes
import re
import shutil
from email.message import Message
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlencode, urljoin, urlparse

from curl_cffi import AsyncSession

import chrome
import egress
import fetch
import sources
from net import http
from torrent_sites import magnet_on

PARTS = 4  # connections per file
SPLIT_FROM = 20_000_000  # smaller files come in one
TRIES = 6  # per part; each goes on where the last one stopped
SPARE = 1_000_000_000  # bytes to leave free on the disk
QUIET = 60  # seconds without data before a try is given up
PAGE = 3_000_000
WALL = (401, 403, 429, 503)


# ---------------------------------------------------------------- share links

def share_link(url: str) -> tuple[str, str] | None:
    """(host kind, the address to ask) for a link to a file in someone's cloud storage, or None."""
    u = urlparse(url)
    host, q = (u.hostname or "").removeprefix("www."), parse_qs(u.query)
    if host in ("drive.google.com", "drive.usercontent.google.com", "docs.google.com"):
        kind = re.match(r"/(document|spreadsheets|presentation)/(?:u/\d+/)?d/([\w-]{20,})", u.path)
        if kind and "/export" not in u.path:
            office = {"document": "docx", "spreadsheets": "xlsx", "presentation": "pptx"}[kind.group(1)]
            tail = f"export/{office}" if kind.group(1) == "presentation" else f"export?format={office}"
            return "google", f"https://docs.google.com/{kind.group(1)}/d/{kind.group(2)}/{tail}"
        if "/folders/" in u.path:
            raise RuntimeError("that link is a Drive folder: give the link of each file in it")
        ident = re.search(r"/file/(?:u/\d+/)?d/([\w-]+)", u.path) or re.fullmatch(r"([\w-]+)", (q.get("id") or [""])[0])
        if ident:
            ask = {"id": ident.group(1), "export": "download"} | ({"resourcekey": q["resourcekey"][0]} if "resourcekey" in q else {})
            return "google", f"https://drive.usercontent.google.com/download?{urlencode(ask)}"
    if host == "mediafire.com" and re.match(r"/(?:file|download)/|/$", u.path):
        return "mediafire", url
    if host in ("1drv.ms", "onedrive.live.com") or host.endswith(".sharepoint.com"):
        return "onedrive", url + ("&" if u.query else "?") + "download=1"
    if host == "dropbox.com":
        return "dropbox", u._replace(query=urlencode({**{k: v[0] for k, v in q.items()}, "dl": "1"})).geturl()
    return None


def _behind(kind: str, page: str, at: str) -> str:
    """The file's own address on the page a share link answers with."""
    if kind == "google":
        form = re.search(r'id="download-form"[^>]*action="([^"]+)"(.*?)</form>', page, re.DOTALL)
        if form:  # "Google Drive can't scan this file for viruses"
            fields = dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)"', form.group(2)))
            return f"{htmllib.unescape(form.group(1))}?{urlencode(fields)}"
        if re.search("too many users|quota", page, re.IGNORECASE):
            raise RuntimeError("Google says too many people downloaded this file today; try again tomorrow")
        raise RuntimeError("Google asks for a sign-in: the file is private, deleted, or not a file")
    if kind == "mediafire":
        button = next((t for t in re.findall(r"<a [^>]+>", page) if 'id="downloadButton"' in t), "")
        scrambled, plain = re.search(r'data-scrambled-url="([^"]+)"', button), re.search(r'href="(https?://[^"]+)"', button)
        if scrambled:
            return base64.b64decode(scrambled.group(1)).decode()
        if plain:
            return htmllib.unescape(plain.group(1))
        raise RuntimeError("MediaFire shows no download button: the file is private or was deleted")
    raise RuntimeError(f"that {kind} link opens a web page, not a file: it is private, a folder, or was removed")


# ---------------------------------------------------------------- one file

async def _open(s: AsyncSession, url: str, headers: dict | None = None):
    """A streaming GET with redirects followed by hand, each address checked first. Returns (response, final address)."""
    for _ in range(fetch.MAX_REDIRECTS * 2):
        await fetch.check_url(url)
        r = await s.get(url, stream=True, allow_redirects=False, headers=headers, timeout=QUIET)
        if r.status_code not in fetch.REDIRECT_STATUSES or not r.headers.get("location"):
            return r, url
        await r.aclose()
        url = urljoin(url, r.headers["location"])
    raise RuntimeError("too many redirects")


async def _text(r) -> str:
    data = b""
    async for chunk in r.aiter_content():
        data += chunk
        if len(data) > PAGE:
            break
    return data.decode("utf-8", "replace")


def file_name(headers, url: str) -> str:
    """The name its server gives a file, else the last part of its address; safe as a file name."""
    m = Message()
    m["content-disposition"] = headers.get("content-disposition") or ""
    name = m.get_filename() or unquote(urlparse(url).path.rstrip("/").rsplit("/", 1)[-1])
    with contextlib.suppress(UnicodeError):  # a UTF-8 name sent as raw bytes
        name = name.encode("latin-1").decode("utf-8")
    name = re.sub(r'[\x00-\x1f/\\:*?"<>|]', "_", name).strip(". ")[-180:] or "download"
    if "." not in name[-8:]:
        name += mimetypes.guess_extension((headers.get("content-type") or "").split(";")[0].strip()) or ""
    return name


def _free(path: Path) -> Path:
    n, out = 1, path
    while out.exists():
        out, n = path.with_stem(f"{path.stem} ({n})"), n + 1
    return out


async def _part(s: AsyncSession, url: str, path: Path, start: int, end: int | None, first=None) -> None:
    """Bytes start..end (inclusive; None = to the end) into path, going on from what is already there."""
    for attempt in range(TRIES):
        have = path.stat().st_size if path.exists() else 0
        if end is not None and have >= end - start + 1:
            return
        r = first
        try:
            if r is None or have:
                headers = {"Range": f"bytes={start + have}-{end if end is not None else ''}"} if end is not None else {}
                r, _ = await _open(s, url, headers)
                if r.status_code != (206 if headers else 200):
                    raise RuntimeError(f"HTTP {r.status_code}")
            with path.open("ab" if end is not None else "wb") as f:
                async for chunk in r.aiter_content():
                    f.write(chunk)
                    if end is not None and f.tell() >= end - start + 1:
                        f.truncate(end - start + 1)
                        break
            if end is None or path.stat().st_size >= end - start + 1:
                return
            error = RuntimeError("the connection closed early")
        except Exception as e:  # noqa: BLE001 - go on from here after a pause
            error = e
        finally:
            if r is not None:
                with contextlib.suppress(Exception):
                    await r.aclose()
        first = None
        await asyncio.sleep(2 * attempt + 1)
    raise RuntimeError(f"the download kept breaking off: {error}")


async def _fetch(s: AsyncSession, url: str, r, folder: Path, on_progress) -> Path:
    """The open response `r` (and more connections for a big file) saved into folder under the file's own name."""
    size = int(r.headers.get("content-length") or 0) if not r.headers.get("content-encoding") else 0
    name = file_name(r.headers, url)
    folder.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(folder).free < size + SPARE:
        raise RuntimeError(f"not enough free space for {name} ({size / 1e9:.1f} GB)")
    ranged = size and r.headers.get("accept-ranges") == "bytes"
    n = PARTS if ranged and size >= SPLIT_FROM else 1
    same = hashlib.sha256(f"{urlparse(url)._replace(query='').geturl()}{size}{r.headers.get('etag')}".encode()).hexdigest()[:12]
    parts = folder / f".{same}.part"
    parts.mkdir(exist_ok=True)
    step = -(-size // n)
    spans = [(i * step, min(size, (i + 1) * step) - 1) for i in range(n)] if ranged else [(0, None)]
    files = [parts / str(i) for i in range(n)]
    tasks = [asyncio.ensure_future(_part(s, url, f, a, b, r if i == 0 else None)) for i, (f, (a, b)) in enumerate(zip(files, spans, strict=True))]
    try:
        while True:
            done, waiting = await asyncio.wait(tasks, timeout=2, return_when=asyncio.FIRST_EXCEPTION)
            for t in done:
                t.result()
            if not waiting:
                break
            if on_progress:
                have = sum(f.stat().st_size for f in files if f.exists())
                await on_progress(f"{name}: {have / 1e6:.0f}/{size / 1e6:.0f} MB" if size else f"{name}: {have / 1e6:.0f} MB")
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    with files[0].open("ab") as whole:
        for f in files[1:]:
            with f.open("rb") as more:
                await asyncio.to_thread(shutil.copyfileobj, more, whole, 1 << 20)
            f.unlink()
    if size and files[0].stat().st_size != size:
        got = files[0].stat().st_size
        shutil.rmtree(parts, ignore_errors=True)
        raise RuntimeError(f"{name} came incomplete: {got:,} of {size:,} bytes")
    path = _free(folder / name)
    files[0].replace(path)
    shutil.rmtree(parts, ignore_errors=True)
    return path


def _is_page(r) -> bool:
    kind = (r.headers.get("content-type") or "").lower()
    return ("text/html" in kind or "xhtml" in kind) and "attachment" not in (r.headers.get("content-disposition") or "").lower()


async def save(url: str, folder: Path, on_progress=None, wants_audio: bool = False) -> tuple[str, Path | str]:
    """What `url` is: ("file", saved path), ("torrent", a saved .torrent file or a magnet), or ("page", its text; "" for a
    stream yt-dlp should take), or ("wall", "") when the site refuses plain clients."""
    shared = share_link(url)
    ask = shared[1] if shared else url
    for proxy in egress.order(urlparse(ask).hostname or ""):  # straight, then the exits when this network blocks the site
        try:
            for client in ("chrome", "firefox"):  # some sites refuse one browser's fingerprint and not the other's
                async with AsyncSession(impersonate=client, proxy=proxy) as s:
                    r, at = await _open(s, ask)
                    if r.status_code not in WALL or shared:
                        return await _save_open(s, r, at, shared, folder, on_progress, wants_audio)
                    await r.aclose()
            return "wall", ""
        except Exception as e:
            if not fetch.is_unreachable(e):
                raise
            error = e
    raise RuntimeError(f"no connection to {urlparse(ask).hostname}: {error}"[:200])


async def _save_open(s: AsyncSession, r, at: str, shared, folder: Path, on_progress, wants_audio: bool) -> tuple[str, Path | str]:
    try:
        for _ in range(3):  # Drive: warning page, then the file
            if not (shared and r.status_code == 200 and _is_page(r)):
                break
            page = await _text(r)
            await r.aclose()
            r, at = await _open(s, _behind(shared[0], page, at))
        kind = (r.headers.get("content-type") or "").lower()
        if r.status_code >= 400:
            raise RuntimeError(f"HTTP {r.status_code}" + (": the file is private or was deleted" if shared else ""))
        if _is_page(r):
            return "page", await _text(r)
        if "mpegurl" in kind or "dash+xml" in kind or (wants_audio and kind.startswith("video/")):
            return "page", ""
        path = await _fetch(s, at, r, folder, on_progress)
    finally:
        with contextlib.suppress(Exception):
            await r.aclose()
    if "bittorrent" in kind or path.suffix.lower() == ".torrent":
        return "torrent", path
    return "file", path


def torrent_on(page: str, at: str) -> str:
    """The one torrent the page at `at` is about: its magnet, its .torrent link, or "". A page with several says which."""
    found = list(dict.fromkeys(h.lower() for h in re.findall(r"magnet:\?xt=urn:btih:(\w{32,40})", page)))
    if len(found) > 1:
        names = [f"magnet:?xt=urn:btih:{h}" for h in found[:15]]
        raise RuntimeError(f"that page lists {len(found)} torrents; download one of them by its magnet: " + ", ".join(names))
    if found:
        return magnet_on(page)
    files = {urljoin(at, htmllib.unescape(x)) for x in re.findall(r"""href=["']([^"']+\.torrent(?:\?[^"']*)?)["']""", page)}
    return magnet_on(page) or (files.pop() if len(files) == 1 else "")


# ---------------------------------------------------------------- photos of a post

def _og_images(page: str) -> list[str]:
    tags = re.findall(r"<meta\b[^>]*og:image(?::url)?[\"'][^>]*>", page)
    links = [htmllib.unescape(m.group(1)) for t in tags if (m := re.search(r"content=[\"']([^\"']+)", t))]
    return list(dict.fromkeys(x for x in links if x.startswith("https://")))


async def _x(m) -> list[str]:
    tweet = (await http(f"https://api.fxtwitter.com/i/status/{m.group(1)}")).json()["tweet"]
    return [f"{p['url'].split('?')[0]}?name=orig" for p in (tweet.get("media") or {}).get("photos") or []]


async def _bluesky(m) -> list[str]:
    uri = quote(f"at://{m.group(1)}/app.bsky.feed.post/{m.group(2)}", safe="")
    r = await http(f"https://public.api.bsky.app/xrpc/app.bsky.feed.getPostThread?uri={uri}&depth=0&parentHeight=0")
    post = r.json()["thread"]["post"]
    embed = post["record"].get("embed") or {}
    images = (embed.get("media") or embed).get("images") or []
    did = quote(post["author"]["did"], safe="")
    return [f"https://bsky.social/xrpc/com.atproto.sync.getBlob?did={did}&cid={i['image']['ref']['$link']}" for i in images]


async def _tumblr(m) -> list[str]:
    page = (await http(f"https://{m.group(1) or m.group(3)}.tumblr.com/post/{m.group(2) or m.group(4)}")).text
    out = []
    for shown in _og_images(page):
        photo = re.match(r"(https://\d+\.media\.tumblr\.com/\w+/[\w-]+/)s\d+x\d+/", shown)
        if photo:  # the page names every size of it, each with a file name of its own
            sizes = re.findall(re.escape(photo.group(1)) + r"s(\d+)x\d+/\w+\.\w+", page.replace("\\/", "/"))
            largest = max(map(int, sizes))
            out.append(re.search(re.escape(photo.group(1)) + rf"s{largest}x\d+/\w+\.\w+", page.replace("\\/", "/")).group(0))
    return out


async def _flickr(m) -> list[str]:
    r = await http(f"https://www.flickr.com/services/oembed/?format=json&maxwidth=4096&maxheight=4096&url={quote(m.group(0), safe='')}")
    photo = r.json()
    return [photo["url"]] if photo.get("type") == "photo" else _og_images((await http(m.group(0))).text)


async def _pinterest(m) -> list[str]:
    ask = quote('{"options":{"field_set_key":"unauth_react_main_pin","id":"' + m.group(1) + '"}}')
    r = await http(f"https://www.pinterest.com/resource/PinResource/get/?data={ask}", headers={"X-Pinterest-PWS-Handler": "www/[username].js"})
    pin = r.json()["resource_response"]["data"]
    slots = (pin.get("carousel_data") or {}).get("carousel_slots") or [
        b.get("image") or {} for p in (pin.get("story_pin_data") or {}).get("pages") or [] for b in p.get("blocks") or []]
    images = [s["images"] for s in slots if s.get("images")] or [pin.get("images") or {}]
    return [max(i.values(), key=lambda x: ("/originals/" in x["url"], x.get("width") or 0))["url"] for i in images if i]


_JS_REDDIT = """() => [...document.querySelectorAll('shreddit-post[id^=t3_] img')].map(i => i.src || i.dataset.lazySrc || '')
  .filter(s => /^https:..(preview|i)\\.redd\\.it.(?!award)/.test(s))"""


async def _reddit(m) -> list[str]:
    try:
        post = (await http(f"{sources.ARCTIC}/posts/ids?ids={m.group(1)}")).json()["data"][0]
    except Exception:  # noqa: BLE001 - the archive is down, or doesn't have a new post yet: read the page
        async with chrome.session(m.group(0), settle=5) as page:
            shown = await page.evaluate(_JS_REDDIT)
        # preview.redd.it/some-title-v0-abc123.jpg?width=640 is i.redd.it/abc123.jpg in full size
        return list(dict.fromkeys(f"https://i.redd.it/{urlparse(x).path.rsplit('/', 1)[-1].rsplit('-v0-', 1)[-1]}" for x in shown))
    order = [i["media_id"] for i in (post.get("gallery_data") or {}).get("items") or []]
    media = post.get("media_metadata") or {}
    photos = [f"https://i.redd.it/{k}.{media[k]['m'].split('/')[-1].replace('jpeg', 'jpg')}" for k in order if media.get(k, {}).get("e") == "Image"]
    return photos or [post["url"]] * bool(re.search(r"\.(?:jpe?g|png|gif|webp)$", post.get("url") or ""))


PHOTO_POSTS = [  # (the post's address, how its photos are listed)
    (r"https?://(?:www\.|mobile\.)?(?:x|twitter|fxtwitter|vxtwitter)\.com/\w+/status/(\d+)", _x),
    (r"https?://bsky\.app/profile/([^/]+)/post/(\w+)", _bluesky),
    (r"https?://(?:www\.)?tumblr\.com/([\w-]+)/(\d+)|https?://([\w-]+)\.tumblr\.com/post/(\d+)", _tumblr),
    (r"https?://(?:www\.)?flickr\.com/photos/[^/]+/\d+", _flickr),
    (r"https?://(?:\w+\.)?pinterest\.[a-z.]+/pin/(?:[\w-]*--)?(\d+)", _pinterest),
    (r"https?://(?:\w+\.)?reddit\.com/(?:r/\w+/comments|gallery)/(\w+)", _reddit)]


def is_post(url: str) -> bool:
    return any(re.match(pattern, url) for pattern, _ in PHOTO_POSTS)


def names_photos(url: str) -> bool:
    """A post of a site that says exactly which photos it has. On the others a video shows a still picture too."""
    return any(re.match(pattern, url) for pattern, listed in PHOTO_POSTS if listed in (_x, _bluesky, _reddit))


async def photos(url: str, folder: Path) -> list[Path]:
    """Every photo of a post, in full size, in order. Empty when the post has none."""
    links, name = [], ""
    for pattern, listed in PHOTO_POSTS:
        m = re.match(pattern, url)
        if m:
            links = await listed(m)
            name = "-".join([listed.__name__.strip("_"), *([g for g in m.groups() if g] or [m.group(0).rsplit("/", 1)[-1]])])
            break
    saved = []
    async with AsyncSession(impersonate="chrome") as s:
        for n, link in enumerate(links, 1):
            r, at = await _open(s, link, {"Referer": url, "Accept": "image/avif,image/webp,image/*,*/*;q=0.8"})
            if r.status_code >= 400 or _is_page(r):
                await r.aclose()
                raise RuntimeError(f"photo {n} of {len(links)}: HTTP {r.status_code}")
            path = await _fetch(s, at, r, folder, None)
            ending = mimetypes.guess_extension((r.headers.get("content-type") or "").split(";")[0]) or path.suffix
            better = _free(folder / f"{re.sub(r'[^\w.-]', '_', name)[:120]}-{n:02}{ending}")
            saved.append(path.replace(better))
            await asyncio.sleep(0.5)
    return saved
