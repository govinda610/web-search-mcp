"""The one HTTP client every source module uses: a Chrome TLS fingerprint, at most one request per second
per host, every hop (redirects included) checked to be a public address, Tor when the ISP blocks a site
(TOR_PROXY, default socks5h://127.0.0.1:9050; remembered for the session), a bot wall solved once in the
agent Chrome (solver.py), and large files streamed to disk. browser_text reads a page in the agent Chrome."""
import asyncio
import hashlib
import os
import time
from pathlib import Path
from urllib.parse import urljoin, urlparse

from curl_cffi import AsyncSession

import fetch
import solver

MAX_DOWNLOAD_BYTES = 1024**3  # 1 GB; book/comic/paper files are never legitimately larger
TOR = os.environ.get("TOR_PROXY", "socks5h://127.0.0.1:9050")
_via_tor: set[str] = set()
_last_hit: dict[str, float] = {}
_host_locks: dict[str, asyncio.Lock] = {}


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
               save_to: Path | None = None, trusted: bool = False, _solved: bool = False):
    """GET (or POST json_body/form) with a Chrome fingerprint (or `impersonate`). Every hop, redirects
    included, must be a public address (fetch.check_url) unless trusted (a service the operator configured,
    e.g. PROWLARR_URL). Falls back to Tor when the connection itself fails, which is what an ISP block looks
    like; a slow site is not retried. A bot wall (403/429/503 or a challenge page) is solved once in the agent
    Chrome and retried. save_to streams the body into that file and returns a Download instead of a response."""
    host = urlparse(url).hostname or ""
    await _polite(host)
    routes = [TOR] if host in _via_tor else [None, TOR]
    error = None
    for proxy in routes:
        try:
            r = await _request(url, json_body, form, cookies, headers, impersonate, proxy,
                               timeout * 2 if proxy else timeout, save_to, trusted)
        except fetch.FetchError:
            raise  # a private address or a redirect loop: never retried
        except Exception as e:
            if not fetch.is_unreachable(e):
                raise
            error = e  # connection cut before any HTTP: try the next route
            continue
        if proxy:
            _via_tor.add(host)
        body = getattr(r, "content", b"")  # a streamed Download keeps its body on disk
        # A bot wall is a web page. A JSON API's 401/403/429 is its answer (a quota, a bad key): solving that in
        # the browser only opens a tab for nothing.
        page = "html" in r.headers.get("content-type", "").lower()
        walled = (r.status_code in fetch.RETRYABLE and page) or (body and fetch.is_challenge(body))
        if (walled and not proxy and not _solved and impersonate and not trusted and solver.enabled()
                and await solver.solve(url)):
            return await http(url, json_body, timeout, form, cookies, headers, impersonate, save_to, trusted, True)
        if r.status_code >= 400:
            raise RuntimeError(f"HTTP {r.status_code}")
        return r
    raise RuntimeError(f"unreachable directly and via Tor: {error}"[:200])


async def _request(url, json_body, form, cookies, headers, impersonate, proxy, timeout, save_to, trusted):
    """One request with redirects followed by hand, each hop address-checked before it is contacted. One session
    for every hop, so cookies a redirect sets reach the next hop (some sites redirect to themselves to set one)."""
    method = "POST" if json_body or form else "GET"
    async with AsyncSession() as s:
        return await _hops(s, url, method, json_body, form, cookies, headers, impersonate, proxy, timeout, save_to,
                           trusted)


async def _hops(s, url, method, json_body, form, cookies, headers, impersonate, proxy, timeout, save_to, trusted):
    for _ in range(fetch.MAX_REDIRECTS + 1):
        if not trusted:
            await fetch.check_url(url)
        jar = solver.entry(url) if not proxy else None  # cookies a browser earned here earlier
        sent = {**(cookies or {}), **(jar[0] if jar else {})}
        hdrs = dict(headers or {})
        if jar and jar[1] and "User-Agent" not in hdrs:
            hdrs["User-Agent"] = jar[1]  # a replayed cf_clearance only works with the UA that earned it
        honest = fetch.wants_plain_ua(url)  # Wikimedia wants a client name, not a browser impersonation
        if honest:
            hdrs.setdefault("User-Agent", fetch.PLAIN_UA)
        kw = {"cookies": sent, "headers": hdrs, "impersonate": None if honest else impersonate, "proxy": proxy,
              "timeout": timeout, "allow_redirects": False}
        if save_to and method == "GET":
            r = await _stream_to_file(s, url, save_to, **kw)
        else:
            r = await s.request(method, url, json=json_body, data=form, **kw)
        location = r.headers.get("location")
        if r.status_code in fetch.REDIRECT_STATUSES and location:
            url = urljoin(url, location)
            if r.status_code in (301, 302, 303):  # browsers turn these into a GET
                method, json_body, form = "GET", None, None
            continue
        return r
    raise fetch.FetchError(f"too many redirects (>{fetch.MAX_REDIRECTS})")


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
