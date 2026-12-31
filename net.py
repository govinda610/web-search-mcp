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

import egress
import fetch
import solver

MAX_DOWNLOAD_BYTES = 1024**3  # 1 GB; book/comic/paper files are never legitimately larger
TOR = egress.TOR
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


async def plain(url: str, timeout: int = 12, form: str | None = None, headers: dict | None = None):
    """One GET (or POST of `form`) at the host's pace and nothing more: no exits, no challenge solving. For a site that answers some
    calls with 429 and is fine a few seconds later, and for callers with a browser way of their own (site_api.py)."""
    await _polite(urlparse(url).hostname or "")
    return await _request(url, None, form, None, headers, "chrome", None, timeout, None, False)


async def http(url: str, json_body: dict | None = None, timeout: int = 12, form: dict | None = None,
               cookies: dict | None = None, headers: dict | None = None, impersonate: str = "chrome",
               save_to: Path | None = None, trusted: bool = False, _solved: bool = False):
    """GET (or POST json_body/form) with a Chrome fingerprint (or `impersonate`). Every hop, redirects
    included, must be a public address (fetch.check_url) unless trusted (a service the operator configured,
    e.g. PROWLARR_URL). Falls back to Tor when the connection itself fails, which is what an ISP block looks
    like; a slow site is not retried. A bot wall (403/429/503 or a challenge page) tries configured EGRESS_PROXY
    exits first, then is solved once in the agent Chrome and retried. save_to streams the body into that file and
    returns a Download instead of a response."""
    host = urlparse(url).hostname or ""
    await _polite(host)
    routes = egress.order(host)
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
        body = getattr(r, "content", b"")  # a streamed Download keeps its body on disk
        challenging = bool(body and fetch.is_challenge(body))
        if proxy:
            if r.status_code < 400 and not challenging:
                egress.learn(host, proxy)
            elif r.status_code in (403, 429, 503) or challenging:
                egress.forget(host)
        elif not trusted and (r.status_code in (403, 429, 503) or challenging):
            for alt in egress.configured():
                try:
                    r2 = await _request(url, json_body, form, cookies, headers, impersonate, alt,
                                        timeout * 2, save_to, trusted)
                except fetch.FetchError:
                    raise
                except Exception:
                    continue
                b2 = getattr(r2, "content", b"")
                if r2.status_code < 400 and not (b2 and fetch.is_challenge(b2)):
                    egress.learn(host, alt)
                    return r2
        # A bot wall is a web page. A JSON API's 401/403/429 is its answer (a quota, a bad key): solving that in
        # the browser only opens a tab for nothing.
        page = "html" in r.headers.get("content-type", "").lower()
        walled = (r.status_code in fetch.RETRYABLE and page) or challenging
        if (walled and not proxy and not _solved and impersonate and not trusted and solver.enabled()
                and await solver.solve(url)):
            return await http(url, json_body, timeout, form, cookies, headers, impersonate, save_to, trusted, True)
        if r.status_code >= 400:
            raise RuntimeError(f"HTTP {r.status_code}")
        return r
    raise RuntimeError(f"unreachable directly and via {'/'.join(egress.label(p) for p in routes if p) or 'any exit'}: {error}"[:200])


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


class Html:
    """A page's text, from whichever route got it (`via`): the shape callers of http() use (.text)."""

    def __init__(self, text: str, via: str):
        self.text, self.via = text, via


async def html_page(url: str, marker: str, timeout: int = 12, budget: int = 90) -> Html:
    """The page at `url` that contains `marker` (a string only the real page has). Plain HTTP first; a site that answers
    scripted clients with a stub or a wall (LibGen's "Welcome to nginx!", a Cloudflare check) is read by the stealth
    browser (directly, then through each exit: egress.py), then the agent Chrome. Gives up after `budget` seconds and
    raises with every route's reason."""
    errors: list[str] = []

    async def routes() -> Html:
        try:
            r = await http(url, timeout=timeout)
            if marker in r.text:
                return Html(r.text, "http")
            errors.append("http: not the results page (a stub or a wall)")
        except Exception as e:  # noqa: BLE001 - the next route may still get it
            errors.append(f"http: {e}"[:120])
        host = urlparse(url).hostname or ""
        learned = egress.learned(host)
        for proxy in ([learned] if learned else [None, *egress.exits()]):
            try:
                page = await fetch._escalate(url, 25, proxy, False, None, time.monotonic() + 60,
                                             stages=[("camoufox", fetch._camoufox)])
            except Exception as e:  # noqa: BLE001
                errors.append(f"browser{'+' + egress.label(proxy) if proxy else ''}: {e}"[:120])
                continue
            text = page.body.decode("utf-8", "ignore")
            if marker in text:
                return Html(text, "browser" + (f"+{egress.label(proxy)}" if proxy else ""))
            errors.append("browser: not the results page")
        if os.environ.get("CHROME_CDP_URL"):
            try:
                page = await fetch.fetch(url, 25, interactive=False, deadline=60, method="chrome")
                text = page.body.decode("utf-8", "ignore")
                if marker in text:
                    return Html(text, "chrome")
                errors.append("chrome: not the results page")
            except Exception as e:  # noqa: BLE001
                errors.append(f"chrome: {e}"[:120])
        raise RuntimeError("; ".join(errors)[:300])
    try:
        return await asyncio.wait_for(routes(), budget)
    except TimeoutError as e:
        raise RuntimeError(f"no route showed the page within {budget}s: " + "; ".join(errors)[:240]) from e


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
