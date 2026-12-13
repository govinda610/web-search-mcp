"""Book, comic and paper downloads: LibGen, Z-Library (in the agent Chrome) and Anna's Archive, every file
checked against its md5 and named after its title."""
import asyncio
import hashlib
import html as htmllib
import os
import re
import time
from email.message import Message
from pathlib import Path
from urllib.parse import quote, unquote, urlparse

from curl_cffi import AsyncSession

import fetch
import mirrors
from media_sources import ANNAS_DOMAINS, ZLIB_SEEDS
from net import MAX_DOWNLOAD_BYTES, Download, html_page, http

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
            name = re.sub(r"\s+(\.\w+)$", r"\1", name)
            await dl.save_as(str(save_to))
            await page.evaluate("() => 1")  # let the browser finish the transfer before the tab closes
        finally:
            await page.close()
    digest, size = hashlib.md5(), 0  # noqa: S324 - the file's id, not a security hash
    with save_to.open("rb") as f:  # hashed from disk in chunks: a big comic never sits in memory
        while chunk := f.read(1 << 20):
            digest.update(chunk)
            size += len(chunk)
    if want_md5 and digest.hexdigest() != want_md5.lower():
        raise RuntimeError(f"Z-Library has another file under this md5 ({digest.hexdigest()})")
    if size > MAX_DOWNLOAD_BYTES:
        raise RuntimeError(f"{size:,} bytes exceeds the {MAX_DOWNLOAD_BYTES:,} byte cap")
    headers = {"content-disposition": f'attachment; filename="{name}"' if name else "", "content-type": ""}
    return Download(200, headers, save_to, size, digest.hexdigest())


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


async def _browser_file(page_url: str, file_url: str, save_to: Path, want_md5: str = ""):
    """A file a site only hands to a real browser: open its page (so the site's cookies and checks apply), start the
    download from there and take what the browser receives. The stealth browser first (some sites show the agent Chrome
    a stub but not it), then the agent Chrome."""
    import chrome

    name, errors = "", []
    try:
        name = await fetch.camoufox_download(page_url, file_url, save_to)
    except Exception as e:  # noqa: BLE001 - the agent Chrome may still get it
        errors.append(f"stealth browser: {type(e).__name__}: {e}"[:200])
    if not name:
        try:
            async with chrome.browser() as b:
                page = await chrome.open_tab(b)
                try:
                    await chrome.goto(page, page_url, timeout=40)
                    async with page.expect_download(timeout=300_000) as info:
                        await page.evaluate("u => { location.href = u; }", file_url)
                    dl = await info.value
                    save_to.unlink(missing_ok=True)
                    await dl.save_as(str(save_to))
                    name = dl.suggested_filename
                finally:
                    await page.close()
        except Exception as e:  # noqa: BLE001
            errors.append(f"agent Chrome: {type(e).__name__}: {e}"[:200])
            raise RuntimeError("; ".join(errors)) from e
    digest, size = hashlib.md5(), 0  # noqa: S324 - the file's id, not a security hash
    with save_to.open("rb") as f:
        while chunk := f.read(1 << 20):
            digest.update(chunk)
            size += len(chunk)
    if want_md5 and digest.hexdigest() != want_md5.lower():
        raise RuntimeError(f"the file's md5 is {digest.hexdigest()}, not {want_md5}")
    if size > MAX_DOWNLOAD_BYTES:
        raise RuntimeError(f"{size:,} bytes exceeds the {MAX_DOWNLOAD_BYTES:,} byte cap")
    return Download(200, {"content-disposition": f'attachment; filename="{name}"', "content-type": ""}, save_to, size, digest.hexdigest())


async def _libgen_file(md5: str, save_to: Path):
    async def attempt(base):
        ads = f"{base}/ads.php?md5={md5}"
        page = await html_page(ads, "get.php?md5=")
        link = re.search(r'href="(get\.php\?md5=[0-9a-f]{32}&(?:amp;)?key=\w+)"', page.text)
        if not link:
            raise RuntimeError("no download link on the page")
        file_url = f"{base}/{htmllib.unescape(link.group(1))}"
        if page.via == "http":  # the site talks to plain clients: stream it straight to disk
            got = await http(file_url, timeout=300, save_to=save_to)
            if isinstance(got, Download) and got.size:
                return got
        return await _browser_file(ads, file_url, save_to, md5)  # a stub or a wall for scripts: the real browser gets it
    return await mirrors.call("libgen", mirrors.SEEDS["libgen"], {"slum": "libgen"}, attempt)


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
    return f"saved {size:,} bytes to {path}"
