"""Bot-challenge solver and challenge-cookie jar.

Cloudflare and DDoS-Guard answer scripted requests with a challenge page. A real browser passes it once and
gets cookies (cf_clearance, __cf_bm, __ddg...) bound to that browser's user agent and this machine's IP. The
jar remembers those cookies and replays them over plain HTTP with the same user agent, so the site sees the
browser that already proved itself human: one browser visit per host per half hour, not per request.

Only challenge-named cookies are stored, never session or login cookies. Requires the agent Chrome
(CHROME_CDP_URL); SOLVER=0 turns it off.
"""
import asyncio
import json
import os
import random
import re
import time
from urllib.parse import urlparse

import store

JAR_TTL = 1800  # a solved host is replayed for this long, then re-solved if it gets blocked again
FAIL_TTL = 1200  # a host whose challenge was not passed is not retried for this long
SOLVE_TIMEOUT = 45  # seconds the browser may take to pass a challenge
_PATH = store.STATE / "challenge-cookies.json"
# Cookie names these protections set after a pass. Anything else (sessions, logins) is never stored.
_COOKIE_NAMES = re.compile(r"^(?:__cf_|cf_|cf-|__ddg|ddg_|cf_chl|__ddg2|visid_incap|incap_ses|nlbi_|reese84"
                           r"|__diamwall|c_token|bsrv|md-edge-id|md-cf|__pow|pow_|cfchallenge|__clbs)")
_lock = asyncio.Lock()  # one solve at a time: they share the agent Chrome
_inflight: set[str] = set()
_failed: dict[str, float] = {}


def enabled() -> bool:
    return os.environ.get("SOLVER", "1") != "0" and bool(os.environ.get("CHROME_CDP_URL"))


_memo: tuple[float, dict] = (-1.0, {})  # (file mtime, jar): read once per change, not on every request


def _load() -> dict:
    global _memo
    try:
        mtime = _PATH.stat().st_mtime
        if mtime != _memo[0]:
            _memo = (mtime, json.loads(_PATH.read_text()))
        return dict(_memo[1])
    except (OSError, ValueError):
        return {}


def _save(jar: dict) -> None:
    keep = {h: e for h, e in jar.items() if time.time() - e.get("ts", 0) < 2 * JAR_TTL}
    store.save_json(_PATH, keep, private=True)


def entry(url: str) -> tuple[dict, str] | None:
    """(cookies, user agent) stored for this URL's host, or None when absent or stale."""
    host = (urlparse(url).hostname or "").lower()
    jar = _load()
    for domain, e in jar.items():  # a cookie set for .example.com serves api.example.com too
        if host != domain and not host.endswith("." + domain):
            continue
        if time.time() - e.get("ts", 0) > JAR_TTL:
            continue
        return e.get("cookies", {}), e.get("ua", "")
    return None


def _store_cookies(url: str, raw: list[dict], ua: str) -> dict:
    """Keep only challenge cookies, under the host they were seen for."""
    host = (urlparse(url).hostname or "").lower()
    cookies = {c["name"]: c["value"] for c in raw if _COOKIE_NAMES.match(c.get("name", ""))}
    if cookies:
        jar = _load()
        jar[host.removeprefix("www.")] = {"cookies": cookies, "ua": ua, "ts": time.time()}
        _save(jar)
    return cookies


async def harvest(url: str) -> None:
    """Read this host's cookies from the agent Chrome after it visited the page for another reason
    (a render, a download): if the browser passed a challenge there, the jar learns it for free."""
    if not enabled():
        return
    try:
        import chrome

        async with chrome.browser() as b:
            raw = await b.contexts[0].cookies(url)
            pages = [p for ctx in b.contexts for p in ctx.pages]  # never open a tab here: that would raise the window
            ua = await pages[0].evaluate("navigator.userAgent") if pages else ""
    except Exception:  # noqa: BLE001 - a missed harvest only means the next fetch may re-solve
        return
    _store_cookies(url, raw, ua)


_CHALLENGED = """(() => {
    const t = document.title.toLowerCase(), h = document.documentElement.innerHTML.slice(0, 60000).toLowerCase();
    return /just a moment|checking your browser|verify you are human|verifying you|ddos-guard|hello human|cf_chl_opt|__cf_chl|captcha-delivery|px-captcha/.test(t + " " + h);
})()"""

_WIDGET = """(() => {  // the Turnstile checkbox, shadow roots included
    const walk = (root) => {
        for (const el of root.querySelectorAll("*")) {
            if (el.tagName === "IFRAME" && /challenges\\.cloudflare\\.com/.test(el.src || "")) {
                const r = el.getBoundingClientRect();
                if (r.width > 10) return {x: r.x, y: r.y, w: r.width, h: r.height};
            }
            if (el.shadowRoot) { const inner = walk(el.shadowRoot); if (inner) return inner; }
        }
        return null;
    };
    return walk(document);
})()"""


async def _click_if_asked(page, attempt: int = 0) -> bool:
    """Click a challenge's own control (the Turnstile box, a verify button) if one is on screen. Only
    called on a page already recognised as a challenge; never clicks ordinary form inputs."""
    if await _click_turnstile(page, attempt):
        return True
    for selector in ("button#verify", "#challenge-stage input[type=checkbox]", "input[type=checkbox][name*=captcha i]"):
        try:
            el = await page.wait_for_selector(selector, timeout=400, state="visible")
        except Exception:  # noqa: BLE001, S112 - not on this page
            continue
        await asyncio.sleep(random.uniform(0.8, 1.6))
        try:
            await el.click(timeout=2000)
            return True
        except Exception:  # noqa: BLE001 - detached mid-click: the page moved on
            return False
    return False


async def _click_turnstile(page, attempt: int) -> bool:
    """The Turnstile box, found by its frame: pages keep it in a closed shadow root, where no selector reaches. Clicked where
    its checkbox is (the left edge, moving the mouse there first); the second attempt clicks its middle."""
    for frame in page.frames:
        if urlparse(frame.url).hostname != "challenges.cloudflare.com":
            continue
        try:
            box = await (await frame.frame_element()).bounding_box()
            if not box or box["width"] < 100 or box["height"] < 40:  # it checks by itself, there is nothing to click
                continue
            left = min(32, box["width"] / 4) if attempt == 0 else box["width"] / 2
            x, y = box["x"] + left + random.uniform(-3, 3), box["y"] + box["height"] / 2 + random.uniform(-3, 3)
            await asyncio.sleep(random.uniform(0.8, 1.6))
            await page.mouse.move(max(1.0, x - random.uniform(60, 140)), max(1.0, y + random.uniform(-40, 40)), steps=8)
            await page.mouse.move(x, y, steps=12)
            await asyncio.sleep(random.uniform(0.15, 0.4))
            await page.mouse.click(x, y)
            return True
        except Exception:  # noqa: BLE001, S112 - the frame was replaced meanwhile
            continue
    return False


_WALL_TITLE = re.compile(r"just a moment|attention required|checking your browser|verify(?:ing)? (?:you are|your browser)|"
                         r"browser verification|ddos-guard|security check|^human\?$|are you a robot", re.IGNORECASE)


async def _probe(page) -> str:
    """challenge, ok or gone: what the tab shows now (gone: reloading, no title yet)."""
    try:
        title = await asyncio.wait_for(page.title(), 4)
        if not title:
            return "gone"
        if _WALL_TITLE.search(title):
            return "challenge"
        return "challenge" if await asyncio.wait_for(page.evaluate(_CHALLENGED), 6) else "ok"
    except Exception:  # noqa: BLE001 - mid-navigation: the context is gone for a moment
        return "gone"


async def solve(url: str, timeout: float = SOLVE_TIMEOUT) -> tuple[dict, str] | None:
    """Open url in the agent Chrome, wait out or click through the challenge, store the cookies.
    None when disabled, already being solved, recently failed, or the challenge was not passed."""
    host = (urlparse(url).hostname or "").lower()
    if not enabled() or _failed.get(host, 0) > time.time() or host in _inflight:
        return None
    import fetch  # lazily: fetch imports this module

    try:
        await fetch.check_url(url)  # the agent Chrome carries the user's logins: public addresses only
    except fetch.FetchError:
        return None
    async with _lock:
        _inflight.add(host)
        try:
            import chrome

            async with chrome.browser() as b:
                page = await chrome.open_tab(b)
                try:
                    try:  # a challenge page may never fire domcontentloaded: commit is enough, we poll
                        await page.goto(url, wait_until="commit", timeout=20000)
                    except Exception:  # noqa: BLE001 - slow or hanging: the polling below decides
                        pass
                    end, clicked, quiet = time.monotonic() + timeout, 0, 0
                    while time.monotonic() < end:
                        await asyncio.sleep(2)
                        new = await _probe(page)
                        if new == "ok":
                            quiet += 1
                            if quiet >= 2:  # stable content, not the page between two reloads
                                break
                            continue
                        quiet = 0
                        if new == "challenge" and clicked < 2 and await _click_if_asked(page, clicked):
                            clicked += 1
                    else:
                        _failed[host] = time.time() + FAIL_TTL
                        return None
                    ua = await page.evaluate("navigator.userAgent")
                    cookies = _store_cookies(url, await page.context.cookies(url), ua)
                    return (cookies, ua) if cookies else None
                finally:
                    await page.close()
        except Exception:  # noqa: BLE001 - Chrome down, a crash, a timeout: the caller's ladder continues
            _failed[host] = time.time() + FAIL_TTL
            return None
        finally:
            _inflight.discard(host)
