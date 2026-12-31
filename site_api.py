"""Learn a site's own API by using the site once, then call it directly. Three steps: `learn` looks at what the page asked for
and ranks the answers by how much of the screen they hold; `save` turns one request into a recipe and proves it, with the saved
values and with other ones, before it is written; `call` runs it. The rules are in site_apis.py.

A recipe runs the cheapest way that gave the page's own data, and falls back to the next when the site changes:
- plain: one HTTP request, no browser. Never carries a login.
- page: fetch() inside a background tab of the site, signed in as the user is, with today's tokens from the page's own request.
- listen: the page is opened at an address holding the new values and its own answer is read. For requests only the page can sign.
Only reads: a call that changes something is refused, and one that might is never sent again, only listened to."""
import asyncio
import contextlib
import copy
import json
import re
import time
from urllib.parse import urlparse

import browser_actions as ba
import browser_devtools as bd
import chrome
import fetch
import net
import site_apis as sa
from site_apis import SiteApiError

SHOWN, READ_ANSWERS, BIGGEST = 5, 80, 20_000_000
WAIT_FOR_PAGE = 15  # seconds a page gets to send the request we listen for
FRESH = 600  # seconds the tokens of a page that was opened stay good enough to try
MAX_PAGES = 5  # pages of a list read by one call
WAYS = ("plain", "page", "listen")
SEEN: dict[str, dict] = {}  # client -> what its last learn found: the page's address, its text, the candidates
RESTING: dict[str, float] = {}  # host -> until when it asked to be left alone (HTTP 429)
OPENED: dict = {}  # tab -> (address, when) of the page a call opened in it

# The page's own fetch, so what the site adds to its requests is added to ours. A site's API on another host may refuse cookies.
FETCH = """async ([url, init]) => {
  const send = credentials => fetch(url, {...init, credentials, signal: AbortSignal.timeout(30000)});
  let r; try { r = await send('include'); } catch (e) { if (e.name === 'TimeoutError') throw e; r = await send('omit'); }
  return {status: r.status, text: await r.text(), rest: r.headers.get('retry-after')};
}"""
FORBIDDEN = re.compile(r"^(?:cookie|host|origin|referer|user-agent|accept-encoding|content-length|connection)$|^(?:sec-|proxy-|:)", re.I)


class Fault(Exception):
    """This way of calling did not give the data; another one may."""


# --- learn -----------------------------------------------------------------------------------

async def _answers(rec, after: int = 0) -> list[dict]:
    """The JSON answers a tab received, oldest first: {"ref", "t", "data", "url"}."""
    entries = [e for e in rec.requests if e["seq"] > after and e["type"] in ("XHR", "Fetch", "EventSource", "Other", "Script")
               and e["done"] and 200 <= e["status"] < 300 and not sa.NOISE.search(e["raw"]["url"])
               and (e["type"] in ("XHR", "Fetch") or "json" in e["mime"])][-READ_ANSWERS:]
    out = []
    for e in entries:
        got = await bd.answer(rec, e)
        data = sa.parse_answer(got[0].decode("utf-8", "replace")) if got and not got[1] else None
        if isinstance(data, dict | list) and data:
            t = sa.template(e["method"], e["raw"]["url"], e["raw"]["headers"], await bd.posted(rec, e))
            out.append({"ref": str(e["seq"]), "t": t, "data": data, "url": e["raw"]["url"]})
    return out


async def _page_source(rec, page) -> str:
    """The HTML the site sent, or, when Chrome no longer has it, the page as it is now."""
    for e in reversed(rec.requests):
        if e["type"] == "Document" and e["done"] and e["raw"]["url"].split("#")[0] == page.url.split("#")[0]:
            got = await bd.answer(rec, e)
            if got and got[0]:
                return got[0].decode("utf-8", "replace")
    return await page.content()


def _typed() -> list[str]:
    """What the agent typed into this tab, except secrets: likely values of the request's parameters."""
    out = []
    for step in ba.S.recording.get(ba.S.cur) or []:
        out += [step.get("args", {}).get("text", ""), step.get("args", {}).get("value", "")]
        out += [f["value"] for f in step.get("fields", []) if not f.get("secret")]
    return [v for v in out if isinstance(v, str) and v and "{{" not in v and v not in ba.SH.secrets]


def _rank(found: list[dict], screen: sa.Screen, page_url: str, typed: list[str]) -> list[dict]:
    for i, c in enumerate(found):
        if c["ref"].startswith("page:"):
            c["effect"], c["params"] = "read", {}
        else:
            earlier = [(o["t"], o["data"]) for o in found[:i] if not o["ref"].startswith("page:") and sa.same_call(o["t"], c["t"])]
            c["effect"], c["params"] = sa.effect(c["t"]), sa.suggest(c["t"], page_url, typed, earlier, c["data"])
        asks = any(not p.get("paging") for p in c["params"].values())
        c["score"], c["why"] = sa.judge(c["data"], screen, c["url"], page_url, asks)
    return sorted((c for c in found if c["score"] > 3), key=lambda c: -c["score"])


def _describe(c: dict, screen: sa.Screen) -> str:
    rows_at, rows, _ = sa.pick_rows(c["data"], screen)
    fields = sa.pick_fields(rows, screen)
    shaped = sa.shape_rows(c["data"], rows_at, fields, c["url"]) or [{}]
    where = "in the page's own HTML, " + c["where"] if c["ref"].startswith("page:") else sa.label(c["t"])
    sends = ", ".join(f"{n}={str(p['example'])[:40]!r}" + (f" ({p['paging']})" if p.get("paging") else "") for n, p in c["params"].items())
    left = [sa.dotted(p) for p, v in (sa.row_leaves(rows[0]) if rows else {}).items() if list(p) not in fields.values() and v not in (None, "") and not bd._secret(str(p[-1]))]
    others = [f"{sa.dotted(p)} ({len(r)})" for _, p, r in sa.lists(c["data"], screen) if p != rows_at][:4]
    best = max(shaped, key=lambda r: (sum(bool(screen.wanted(v)) for v in r.values()), len(r)))
    return "\n".join(line for line in (
        f"[{c['ref']}] {where}", f"  why: {'; '.join(c['why'])}", f"  parameters: {sends}" if sends else "",
        "  it may change something: it can only be listened to" if c["effect"] == "unclear" else "",
        "  it changes something: it can't be saved" if c["effect"] == "write" else "",
        f"  a row: {json.dumps(best, ensure_ascii=False)[:500]}", f"  not shown, fields=... takes them too: {', '.join(left[:20])}" if left else "", f"  other lists (rows=PATH picks one): {', '.join(others)}" if others else "") if line)


async def learn(url: str = "", want: list[str] | None = None) -> str:
    """Rank what the page received by how much of the screen it holds. With a url the page is opened first; without, the agent's
    current tab is read as it stands, with everything it did there."""
    before = ba._rec().seq if url and ba.S.page in ba.S.recs else 0  # requests of the pages before this one say nothing about it
    if url:
        await ba.open_url(url)

    async def body(info):
        await ba.tab_ready()
        page, rec = ba.S.page, ba._rec()
        until = time.monotonic() + WAIT_FOR_PAGE
        while True:  # some pages ask for their data only after a check of the browser, seconds later
            screen = sa.Screen(await page.evaluate("document.body ? document.body.innerText : ''"), want)
            found = await _answers(rec, before if rec.seq > before else 0)
            for i, (where, data) in enumerate(sa.embedded(await _page_source(rec, page)), 1):
                found.append({"ref": f"page:{i}", "t": sa.template("GET", page.url), "data": data, "url": page.url, "where": where})
            ranked = await asyncio.to_thread(_rank, found, screen, page.url, _typed())
            if (ranked and (not screen.wants or screen.wanted(json.dumps(ranked[0]["data"], ensure_ascii=False)))) or time.monotonic() >= until:
                break
            await asyncio.sleep(2)
        SEEN[ba.CLIENT.get()] = {"page": page.url, "screen": screen, "found": ranked[:SHOWN * 3], "at": time.time()}
        for old in sorted(SEEN, key=lambda k: SEEN[k]["at"])[:-8]:  # answers can be large: only the latest few clients' are kept
            del SEEN[old]
        missing = [w for w in screen.wants if w not in screen.blob]
        head = f"{page.url[:200]}: {len(ranked)} of {len(found)} answers hold something the page shows."
        if missing:
            head += f" Not on the page as text: {', '.join(missing)[:200]}."
        if not ranked:
            return (f"{head}\nNothing to save yet. Use the page as a person would (search, filter, scroll, open an item) with the "
                    "browser tool, then site_api(action='learn', want=[...]) without a url reads what that brought. A page whose data "
                    "is only in its HTML is read with fetch_page.")
        shown = "\n".join(_describe(c, screen) for c in ranked[:SHOWN])
        other = next((n for n, p in ranked[0]["params"].items() if not p.get("paging")), "q")
        return (f"{head}\n{ba.fence(bd.redact_text(shown))}\nCheck that a row is the data you mean, then save it, with another value to prove it by: "
                f"site_api(action='save', name='search', request='{ranked[0]['ref']}', test={json.dumps({other: 'another value'})}). "
                "params={\"value in the request\": \"name\"} makes a parameter of any other value; fields={\"name\": \"path.in.row\"} picks other fields.")
    return await ba.run("site_api_learn", body)


# --- running a recipe --------------------------------------------------------------------------

async def _allowed(url: str) -> None:
    """The rules every address the browser goes to follows, applied to each request of a recipe."""
    await ba._vet(url)
    if ba.OFF_LIMITS and re.search(ba.OFF_LIMITS, f"{url} call the site's API", re.IGNORECASE):
        raise SiteApiError("this address is off limits for agents on this server (BROWSER_OFF_LIMITS)")
    host = urlparse(url).hostname or ""
    if RESTING.get(host, 0) > time.time():
        raise SiteApiError(f"{host} asked for fewer requests: wait {int(RESTING[host] - time.time()) + 1} s, then call again")


def _judge_status(status: int, host: str, rest: str | None = None) -> None:
    if status == 429:
        wait = min(int(rest), 900) if str(rest or "").isdigit() else 60
        RESTING[host] = time.time() + wait
        raise SiteApiError(f"{host} asked for fewer requests (HTTP 429): wait {wait} s, then call again")
    if status >= 400:
        raise Fault(f"HTTP {status}" + (" (signed out, or refused)" if status in (401, 403) else ""))


def _parsed(text: str):
    if len(text) > BIGGEST:
        raise Fault("the answer is over 20 MB")
    data = sa.parse_answer(text)
    if not isinstance(data, dict | list):
        raise Fault("a page came back instead of data" if text.lstrip()[:1] == "<" else "the answer is not JSON")
    return data


def _in_page(source: str, recipe: dict):
    """The block of data a page's HTML carries where the recipe found it, or another of that kind in which its list is."""
    blocks = sa.embedded(source)
    kind = recipe["where"].split(" ")[0]
    for _, data in sorted((b for b in blocks if b[0].split(" ")[0] == kind), key=lambda b: b[0] != recipe["where"]):
        if sa.shape_rows(data, recipe["rows"], recipe["fields"], recipe["page_url"]):
            return data
    raise Fault("the data is no longer in the page's HTML" if blocks else "the page came without its data")


async def _plain(recipe: dict, args: dict):
    t = sa.fill(recipe["request"], recipe["params"], args)
    url = sa.url_of(t)
    await _allowed(url)
    headers = {k: v for k, v in t["headers"].items() if not FORBIDDEN.search(k)} | {"Referer": recipe["page_url"]}
    try:
        r = await net.plain(url, timeout=20, form=sa.body_of(t), headers=headers)
    except fetch.FetchError:
        raise
    except Exception as e:  # noqa: BLE001 - the connection failed: blocked here, too slow
        raise Fault(str(e).splitlines()[0][:120] if str(e) else type(e).__name__) from None
    _judge_status(r.status_code, urlparse(url).hostname or "", r.headers.get("retry-after"))
    return _in_page(r.text, recipe) if recipe.get("where") else _parsed(r.text)


@contextlib.contextmanager
def _own_tab(recipe: dict):
    """Calls run in a tab of their own per site, so they never move the page an agent is working on. The browser tool keeps it, opens
    it again when it is gone and closes it when it goes unused."""
    token = ba.CLIENT.set(f"site-api:{recipe['name'].split('/')[0]}")
    try:
        yield
    finally:
        ba.CLIENT.reset(token)


async def _open(url: str) -> int:
    """Open a page in the tab; returns the number of the last request before it."""
    await _allowed(url)
    page = await ba.tab()
    seq = ba._rec().seq
    await ba._load(page, url)
    await ba._check_page_url()
    if await chrome.is_login_wall(page):
        host = sa.site_of(page.url)
        raise SiteApiError(f"{host} wants a sign-in: ask the user to sign in to {host} in the agent Chrome, then call again")
    for old in [p for p in OPENED if p.is_closed()]:
        del OPENED[old]
    OPENED[page] = (url, time.time())
    return seq


async def _latest(recipe: dict, after: int, wait: float, args: dict | None = None) -> dict | None:
    """The newest request of this call the tab sent (after request number `after`); with args, one that asked for them."""
    until = time.monotonic() + wait
    asks = {tuple(at): v for at, v in sa.slots(recipe["request"]) if isinstance(v, str) and sa.PARAM.search(v)}
    while True:
        rec, alike = ba._rec(), []
        for e in list(rec.requests):
            if e["seq"] > after and e["done"] and 200 <= e["status"] < 300 and e["type"] in ("XHR", "Fetch"):
                t = sa.template(e["method"], e["raw"]["url"], e["raw"]["headers"], await bd.posted(rec, e))
                if sa.same_call(recipe["request"], t):
                    alike.append({"entry": e, "t": t})
        if args is not None:
            wanted = {tuple(at): v for at, v in sa.slots(sa.fill(recipe["request"], recipe["params"], args, alike[-1]["t"]))} if alike else {}
            exact = [a for a in alike if all(sa.norm(sa.get(a["t"], at)) == sa.norm(wanted.get(at)) for at in asks)]
            alike = exact or (alike if time.monotonic() >= until and not asks else [])
        if alike or time.monotonic() >= until:
            return alike[-1] if alike else None
        await asyncio.sleep(0.3)


def _borrowed(recipe: dict, sent: list[dict], after: int = 0) -> dict:
    """The live headers of a recipe as the page last sent them with any request to the same site: an API's calls share their tokens."""
    found: dict[str, str] = {}
    for e in sent:
        if e["seq"] > after and sa.same_site(e["raw"]["url"], recipe["request"]["origin"]):
            found |= {k.lower(): v for k, v in e["raw"]["headers"].items() if recipe["request"]["headers"].get(k.lower()) == sa.LIVE}
    return found


async def _tokens(recipe: dict, after: int, wait: float) -> dict | None:
    """The request with today's tokens in it: the page's own latest one of this call, or, when the page sends it only after a click
    or a scroll, the saved one with the headers of the page's other requests. None when the recipe needs none."""
    until, private = time.monotonic() + wait, any(v == sa.LIVE for _, v in sa.slots(recipe["request"]))
    while True:
        if live := await _latest(recipe, after, 0):
            return live["t"]
        needs = {k for k, v in recipe["request"]["headers"].items() if v == sa.LIVE}
        if not needs and not private:
            return None
        found, late = _borrowed(recipe, list(ba._rec().requests), after), time.monotonic() >= until
        if not private and (late or needs <= set(found)):  # one still missing is left out: the site says whether it matters
            headers = {k: found.get(k, v) for k, v in recipe["request"]["headers"].items()}
            return {**recipe["request"], "headers": {k: v for k, v in headers.items() if v != sa.LIVE}}
        if late:
            raise Fault("the page did not send this request by itself, so its tokens can't be had")
        await asyncio.sleep(0.3)


async def _page(recipe: dict, args: dict):
    async def body(info):
        info["api"] = recipe["name"]
        page = ba.S.page if ba.S.page and not ba.S.page.is_closed() else None
        opened, when = OPENED.get(page, ("", 0.0))
        stale = not page or sa.site_of(page.url) != sa.site_of(recipe["page_url"]) or time.time() - when > FRESH or opened != recipe["page_url"]
        after = await _open(recipe["page_url"]) if stale else 0
        page = ba.S.page
        live = None if recipe.get("where") else await _tokens(recipe, after, WAIT_FOR_PAGE if stale and recipe["live"] else 0)
        t = sa.fill(recipe["request"], recipe["params"], args, live)
        url = sa.url_of(t)
        await _allowed(url)
        if not stale:
            await chrome.pace(urlparse(url).hostname or "")
        init = {"method": t["method"], "headers": {k: v for k, v in t["headers"].items() if not FORBIDDEN.search(k)}}
        if t["kind"]:
            init["body"] = sa.body_of(t)
        try:
            r = await page.evaluate(FETCH, [url, init])
        except Exception as e:  # noqa: BLE001 - a script error of the page's fetch: CORS, a policy, a timeout
            raise Fault(f"the page's fetch failed: {str(e).splitlines()[0][:100]}") from None
        _judge_status(r["status"], urlparse(url).hostname or "", r["rest"])
        return {"data": _in_page(r["text"], recipe) if recipe.get("where") else _parsed(r["text"])}
    return await _in_tab(recipe, body)


async def _listen(recipe: dict, args: dict):
    address = sa.url_of(sa.fill(recipe["page"], recipe["params"], args))
    placed = {m for _, v in sa.slots(recipe["page"]) for m in sa.PARAM.findall(str(v))}
    moved = [n for n, v in args.items() if n not in placed and sa.norm(v) != sa.norm(recipe["params"][n]["example"])]
    if moved:
        raise Fault(f"the page's address has no place for {', '.join(moved)}")

    async def body(info):
        info["api"] = recipe["name"]
        after = await _open(address)
        if recipe.get("where"):
            return {"data": _in_page(await _page_source(ba._rec(), ba.S.page), recipe)}
        got = await _latest(recipe, after, WAIT_FOR_PAGE, args)
        if not got:
            raise Fault("the page did not send this request")
        answer = await bd.answer(ba._rec(), got["entry"])
        if not answer:
            raise Fault("Chrome no longer had the answer")
        return {"data": _parsed(answer[0].decode("utf-8", "replace"))}
    return await _in_tab(recipe, body)


async def _in_tab(recipe: dict, body):
    """Run body in the recipe's own tab through the browser tool: one at a time, never while the person holds the browser, audited.
    The browser tool words any other error for its agent, so ours are carried out in the result."""
    async def caught(info):
        try:
            return await body(info)
        except (Fault, SiteApiError) as e:
            return {"error": e}
    with _own_tab(recipe):
        got = await ba.run("site_api", caught)
    if "error" in got:
        raise got["error"]
    return got["data"]


async def run(recipe: dict, way: str, args: dict) -> tuple[object, list[dict]]:
    """One request, one way. Returns the answer and its rows. Fault when it does not hold what it held when it was saved."""
    given = {n: p["example"] for n, p in recipe["params"].items()} | args
    data = await {"plain": _plain, "page": _page, "listen": _listen}[way](recipe, given)
    rows = sa.shape_rows(data, recipe["rows"], recipe["fields"], recipe["page_url"])
    if why := sa.broken(recipe.get("shape", {}), rows):
        raise Fault(why)
    return data, rows


# --- save ------------------------------------------------------------------------------------

def _next_args(recipe: dict, args: dict, data, rows: list[dict]) -> dict | None:
    """The arguments that ask for the page after this one, or None when the recipe knows no way to turn pages or there is no next."""
    for name, p in recipe["params"].items():
        if p.get("paging") in ("page", "offset"):
            now = args.get(name, p["example"])
            return {**args, name: int(now) + (1 if p["paging"] == "page" else max(len(rows), 1))}
    for name, p in recipe["params"].items():
        if p.get("paging") == "cursor" and p.get("next"):
            cursor = sa.get(data, p["next"])
            return {**args, name: cursor} if cursor and cursor != args.get(name) else None
    return None


async def _public_values(recipe: dict, found: dict) -> bool:
    """Tokens and keys a signed-out visitor gets too are the site's public ones, not the user's: compare with a clean browser that has no
    logins, and keep those. True when nothing private is left, so the call needs no browser."""
    async with chrome.clean_session(recipe["page_url"], settle=0) as page:
        rec = await bd.attach(await page.context.new_cdp_session(page))
        await page.reload(wait_until="domcontentloaded")
        until = time.monotonic() + WAIT_FOR_PAGE / 2
        while time.monotonic() < until:
            for name, value in _borrowed(recipe, list(rec.requests)).items():
                if value == found["t"]["headers"].get(name):
                    recipe["request"]["headers"][name] = value
            if sa.LIVE not in json.dumps(recipe["request"]):
                return True
            for e in list(rec.requests):
                t = sa.template(e["method"], e["raw"]["url"], e["raw"]["headers"], await bd.posted(rec, e))
                if not sa.same_call(recipe["request"], t):
                    continue
                for at, value in list(sa.slots(recipe["request"])):
                    if value == sa.LIVE and sa.get(t, at) is not None and sa.get(t, at) == sa.get(found["t"], at):
                        sa.put(recipe["request"], at, sa.get(t, at))
                return sa.LIVE not in json.dumps(recipe["request"])
            await asyncio.sleep(0.4)
    return False


def _first(p: dict, number: bool):
    """What a parameter is when a caller leaves it out. One that turns pages starts at the first, whichever page was recorded (a "load
    more" button asks for the second): without a cursor, at offset 0, at page 1 unless the site was seen to count from 0."""
    if p.get("paging") == "cursor":
        return None
    start = {"page": 1, "offset": 0}.get(p.get("paging"))
    return p["example"] if start is None or int(p["example"]) <= start else start if number else str(start)


def _recipe(c: dict, seen: dict, name: str, params: dict[str, str], fields: dict | list | None, rows: str, about: str) -> dict:
    """The recipe for one candidate, not yet proven."""
    t, meta = c["t"], {}
    values, chosen = {str(v) for _, v in sa.slots(t)}, {}
    for a, b in params.items():  # {"value": "name"}; a model often writes it the other way round
        turned = str(a) not in values and str(b) in values
        chosen[str(b) if turned else str(a)] = sa._slug(str(a) if turned else str(b))
    named, used = sa.parametrise(t, chosen)
    if unused := set(chosen.values()) - used:
        sent = ", ".join(f"{sa.slot_name(at)}={str(v)[:40]!r}" for at, v in sa.slots(t) if v not in (None, "") and not sa.is_secret(sa.slot_name(at), v))
        raise SiteApiError(f"no value in the request for {', '.join(sorted(unused))}. params is {{\"value in the request\": \"name\"}}; it sends: {sent[:1200]}")
    for value, param in chosen.items():
        number = any(isinstance(v, int) and not isinstance(v, bool) and str(v) == value for _, v in sa.slots(t))
        kind = next((sa.paging_of(sa.slot_name(at), v) for at, v in sa.slots(t) if str(v) == value and sa.paging_of(sa.slot_name(at), v)), "")
        meta[param] = {"example": value, "number": number} | ({"paging": kind} if kind else {})
    for param, p in c["params"].items():
        if "{{" in str(sa.get(named, p["at"])) or param in meta:
            continue
        sa.put(named, p["at"], "{{" + param + "}}")
        number = isinstance(p["example"], int) and not isinstance(p["example"], bool)
        meta[param] = {k: v for k, v in p.items() if k in ("paging", "next")} | {"example": _first(p, number), "number": number}
    page = sa.template("GET", seen["page"])
    asks = {str(p["example"]): n for n, p in meta.items() if not p.get("paging") and p["example"]}
    page, _ = sa.parametrise(page, asks)
    for at, value in list(sa.slots(page)):
        turning = sa.paging_of(sa.slot_name(at), value)
        match = next((n for n, p in meta.items() if turning and p.get("paging") == turning), "")
        if match:
            sa.put(page, at, "{{" + match + "}}")
    request, live = (page, []) if c["ref"].startswith("page:") else sa.prepare(named)
    screen = seen["screen"]
    rows_at, records, _ = sa.pick_rows(c["data"], screen)
    if rows:
        rows_at, records = sa.undotted(rows), sa.get(c["data"], sa.undotted(rows))
        if not isinstance(records, list | dict) or not records:
            raise SiteApiError(f"there is no list at {rows!r}. Lists in this answer: "
                               + ", ".join(f"{sa.dotted(p)} ({len(r)})" for p, r in list(sa._rows_in(c['data']))[:12]))
        records = list(records.values()) if isinstance(records, dict) else records
    if isinstance(fields, list):
        fields = {re.sub(r"\W+", "_", str(f).rsplit(".", 1)[-1]): f for f in fields}
    picked = {str(n): sa.undotted(str(p)) for n, p in (fields or {}).items()} or sa.pick_fields(records, screen)
    recipe = {"name": sa.full_name(name, seen["page"]), "about": about.strip()[:200], "page_url": seen["page"], "page": page,
              "request": request, "params": meta, "live": live, "rows": rows_at, "fields": picked}
    if c.get("where"):
        recipe["where"] = c["where"]
        if missing := set(meta) - {m for _, v in sa.slots(page) for m in sa.PARAM.findall(str(v))}:
            raise SiteApiError(f"the page's address has no place for {', '.join(missing)}")
    return recipe


async def _prove(recipe: dict, way: str, test: dict, held: list[dict], recorded: dict) -> tuple[list[dict], list[dict], float, list[str]]:
    """Run a recipe one way with its own values and with others. Returns both answers' rows, how much of what the page got comes back
    (asked for as it was recorded, when that was not the first page), and notes. Fault when it does not hold up. A parameter
    that turns pages but brings the same page again is dropped."""
    data, rows = await run(recipe, way, {})
    if not rows:
        raise Fault("it brought no rows")
    same, notes, other = sa.overlap(held, (await run(recipe, way, recorded))[1] if recorded else rows), [], []
    if test:
        _, other = await run(recipe, way, test)
        if not other:
            raise Fault(f"it brought no rows for {json.dumps(test, ensure_ascii=False)[:100]}")
        if sa.overlap(other, rows) > 0.9:
            raise Fault(f"it gave the same rows for {json.dumps(test, ensure_ascii=False)[:100]}: the site ignores that value here")
    turning = _next_args(recipe, {}, data, rows)
    if turning:
        try:
            _, after = await run(recipe, way, turning)
            turns = bool(after) and sa.overlap(after, rows) < 0.9
        except Fault:
            turns = False
        if turns:
            notes.append("turning pages works")
        else:
            notes.append("the next page brought nothing new, so one page is all it gives")
    return rows, other, same, notes


async def _find_paging(recipe: dict, way: str, rows: list[dict]) -> dict | None:
    """The recipe with a parameter that turns pages, for a list whose first page was asked for without one. A usual name counts only
    when the second page brings other rows and the first the same ones: most sites just ignore a name they don't know."""
    first = {json.dumps(r, sort_keys=True) for r in rows}
    for name, start, following in (("page", 1, 2), ("offset", 0, len(rows))):
        if name in recipe["request"]["query"] or name in recipe["params"]:
            continue
        trial = copy.deepcopy(recipe)
        trial["params"][name] = {"example": str(start), "number": False, "paging": name}
        for t in ("request", "page") if recipe.get("where") else ("request",):
            trial[t]["query"][name] = "{{" + name + "}}"
        try:
            _, second = await run(trial, way, {name: following})
            if sum(json.dumps(r, sort_keys=True) in first for r in second) * 2 < len(second) and sa.overlap(rows, (await run(trial, way, {}))[1]) > 0.9:
                return trial
        except Fault:  # refused, or an error: it has no such parameter
            continue
    return None


async def save(name: str, request: str, params: dict | None = None, fields: dict | list | None = None, test: dict | None = None,
               rows: str = "", about: str = "") -> str:
    """Turn one request of the last learn into a saved API, proven to answer with its own values and with others."""
    seen = SEEN.get(ba.CLIENT.get())
    if not seen:
        raise SiteApiError("nothing has been learned yet: site_api(action='learn', url=PAGE, want=[a text you see on it]) comes first")
    c = next((c for c in seen["found"] if c["ref"] == str(request).strip()), None)
    if not c:
        raise SiteApiError(f"no request {str(request)[:20]!r} in the last learn. It found: {', '.join(c['ref'] for c in seen['found'])}")
    if c["ref"].startswith("page:") and not c["params"]:
        c = {**c, "params": sa.suggest(c["t"], seen["page"], [], [])}
    if c["effect"] == "write":
        raise SiteApiError("this request changes something on the site. Only reads are saved; do it with the browser tool")
    test = {str(k): v for k, v in (test or {}).items()}
    params = dict(params or {})
    for wanted in set(test) - set(c["params"]) - set(map(str, params.values())):  # a value of the request, named as the request names it
        value = next((v for at, v in sa.slots(c["t"]) if sa._slug(sa.slot_name(at)) == wanted and v not in (None, "") and not isinstance(v, bool)), None)
        if value is not None and not sa.is_secret(wanted, value):
            params[str(value)] = wanted
    recipe = _recipe(c, seen, name, params, fields, rows, about)
    held = sa.shape_rows(c["data"], recipe["rows"], recipe["fields"], seen["page"]) or []
    if not held:
        raise SiteApiError("none of the chosen fields is in the answer. A path is one of: "
                           + ", ".join(sa.dotted(p) for p in list(sa.row_leaves(sa.pick_rows(c['data'], seen['screen'])[1][0]))[:60]))
    asked = [n for n, p in recipe["params"].items() if not p.get("paging")]
    if unknown := set(test) - set(recipe["params"]):
        raise SiteApiError(f"test names {', '.join(unknown)}, but the parameters are: {', '.join(recipe['params']) or 'none'}. "
                           "params={\"value in the request\": \"name\"} adds one")
    if asked and not test:
        example = {asked[0]: "another value"}
        raise SiteApiError(f"give test={json.dumps(example)}: other values than {', '.join(repr(recipe['params'][n]['example']) for n in asked)[:200]}, "
                           "so the saved API is proven to answer other questions too")
    ways = ["listen"] if c["effect"] == "unclear" else list(WAYS)
    if recipe["live"] and "plain" in ways:
        try:
            public = await _public_values(recipe, c)
        except Exception:  # noqa: BLE001 - no clean browser, or the page wants a login: the values stay the page's
            public = False
        ways = ways if public else ["page", "listen"]
        recipe["live"] = [] if public else recipe["live"]
    recorded = {n: p["example"] for n, p in c["params"].items() if n in recipe["params"] and p["example"] != recipe["params"][n]["example"]}
    failed, best = [], None
    for way in ways:
        try:
            got = await _prove(recipe, way, test, held, recorded)
        except Fault as e:
            failed.append(f"{way}: {e}")
            continue
        if best is None or got[2] > best[1][2] + 0.3:
            best = (way, got)
        if got[2] >= 0.5:
            break
        failed.append(f"{way}: only {got[2]:.0%} of what the page showed")
    if not best:
        raise SiteApiError(f"not saved: no way of calling it held up. {'; '.join(failed)}. Another request may do; "
                           "for one the page signs, use a page whose address holds the search (example.com/search?q=...)")
    way, (got, other, same, notes) = best
    recipe |= {"run": way, "ways": ways, "shape": sa.shape_of(got), "test": test, "saved": sa.today(), "worked": sa.today()}
    if notes and notes[0].startswith("the next page"):
        for n in [n for n, p in recipe["params"].items() if p.get("paging") in ("page", "offset", "cursor")]:
            example = recipe["params"].pop(n)["example"]
            for t in (recipe["request"], recipe["page"]):
                for at, value in list(sa.slots(t)):
                    if value == "{{" + n + "}}":
                        sa.put(t, at, example)
    if not notes and len(got) >= 5 and way != "listen" and c["t"]["method"] == "GET" and (paged := await _find_paging(recipe, way, got)):
        recipe = paged
        notes.append(f"turning pages works: {next(reversed(recipe['params']))}, which the page did not send, was tried and brings other rows")
    if same < 0.5:
        notes.append(f"only {same:.0%} of the page's rows came back: a list that changes often, or one made for the signed-in user")
    replaced = any(r["name"] == recipe["name"] for r in sa.saved())
    sa.write(recipe)
    how = {"plain": "without the browser", "page": "from a background tab, with the browser's login",
           "listen": "by opening the page and reading what it receives"}[way]
    tried = f" (tried {', '.join(json.dumps(t, ensure_ascii=False) for t in ({}, test) if t)}: {len(other)} rows)" if test else ""
    sample = ba.fence(bd.redact_text("\n".join(json.dumps(r, ensure_ascii=False) for r in (other or got)[:2])))
    return (f"[ok] {'replaced' if replaced else 'saved'} {recipe['name']}. It runs {how}; {len(got)} rows with the page's own values{tried}."
            + "".join(f"\n{n[0].upper()}{n[1:]}." for n in notes) + f"\n{sample}\nUse it: {sa.usage(recipe)}")


# --- call ------------------------------------------------------------------------------------

async def _any_way(recipe: dict, args: dict) -> tuple[object, list[dict], str]:
    """Run a recipe the way that worked last, then the others it may use. A way that works is remembered."""
    ways, failed = [recipe["run"], *(w for w in recipe["ways"] if w != recipe["run"])], []
    own = all(sa.norm(args.get(n, p["example"])) == sa.norm(p["example"]) for n, p in recipe["params"].items())
    for way in ways:
        try:
            data, rows = await run(recipe, way, args)
            if not rows and own:
                raise Fault("it brought no rows, even for the values it was saved with")
        except Fault as e:
            failed.append(f"{way}: {e}")
            continue
        if way != recipe["run"] or recipe.get("failing") or recipe["worked"] != sa.today():
            recipe |= {"run": way, "worked": sa.today()}
            recipe.pop("failing", None)
            sa.write(recipe)
        return data, rows, way
    if own:  # with the caller's own values the fault may be theirs: an id that doesn't exist, a word the site refuses
        recipe.setdefault("failing", sa.today())
        sa.write(recipe)
    raise SiteApiError(f"{recipe['name']} did not answer as it did when it was saved ({'; '.join(failed)}). "
                       + ("The site has probably changed" if own else "The values may be wrong, or the site has changed; site_api(action='check', "
                          f"name='{recipe['name']}') tells which")
                       + f". Learn it again from {recipe['page_url'][:200]} and save it under the same name, or read the page with the browser tool.")


def _checked_args(recipe: dict, args: dict) -> dict:
    args = {str(k): v for k, v in args.items() if v is not None}
    if unknown := set(args) - set(recipe["params"]):
        takes = ", ".join(f"{n} (e.g. {str(p['example'])[:40]!r})" if p["example"] is not None else n for n, p in recipe["params"].items())
        raise SiteApiError(f"{recipe['name']} has no {', '.join(sorted(unknown))}. It takes: {takes or 'nothing'}")
    return args


async def call(name: str, args: dict | None = None, num_results: int = 20, raw: bool = False, max_chars: int = 6000) -> str:
    """The saved API's rows for these arguments, one JSON object a line; more pages are read until there are enough. raw: the whole
    answer of one request."""
    recipe = sa.find(name)
    args = _checked_args(recipe, args or {})
    data, rows, way = await _any_way(recipe, args)
    if raw:
        text = json.dumps(bd.redact_json(data), ensure_ascii=False)
        return ba.scrub(f"{recipe['name']} ({way}), the whole answer:\n{ba.fence(fetch.window(text, 0, max_chars))}")
    seen, asked, note = {json.dumps(r, sort_keys=True) for r in rows}, args, ""
    for _ in range(MAX_PAGES - 1):
        asked = _next_args(recipe, asked, data, rows[-max(recipe["shape"]["rows"], 1):]) if rows and len(rows) < num_results else None
        if not asked:
            break
        try:
            data, more = await run(recipe, way, asked)
        except (Fault, SiteApiError) as e:
            note = f"\n(the next page failed: {e})"
            break
        fresh = [r for r in more if json.dumps(r, sort_keys=True) not in seen]
        if not fresh:
            break
        seen |= {json.dumps(r, sort_keys=True) for r in fresh}
        rows = rows + fresh
    head = f"{recipe['name']} ({way}): {min(len(rows), num_results)} of {len(rows)} rows read"
    if not rows:
        return f"{recipe['name']} ({way}): no rows for these values.{note}"
    if len(rows) < num_results and len(rows) >= recipe["shape"]["rows"] and not any(p.get("paging") in ("page", "offset", "cursor") for p in recipe["params"].values()):
        note += f"\n(this saved API gives one page of {len(rows)}; for more, learn it again from the page after a scroll or its page 2)"
    lines, used = [], 0
    for row in rows[:num_results]:
        text = bd.redact_text(json.dumps(row, ensure_ascii=False))
        if lines and used + len(text) > max_chars:
            note += f"\n({min(len(rows), num_results) - len(lines)} more cut at max_chars={max_chars})"
            break
        lines.append(text)
        used += len(text)
    return ba.scrub(f"{head}\n{ba.fence(chr(10).join(lines))}{note}")


async def check(name: str) -> str:
    """Whether a saved API still answers as it did, with its own values and the ones it was proven with."""
    recipe = sa.find(name)
    _, rows, way = await _any_way(recipe, {})
    if recipe.get("test"):
        _, other, _ = await _any_way(recipe, recipe["test"])
        if other and sa.overlap(other, rows) > 0.9:
            raise SiteApiError(f"{recipe['name']} gives the same rows whatever it is asked: learn it again from {recipe['page_url'][:200]}")
    return f"[ok] {recipe['name']} works ({way}): {len(rows)} rows, every field it had when it was saved on {recipe['saved']}"


def listing() -> str:
    recipes = sa.saved()
    if not recipes:
        return "No site API has been saved yet. site_api(action='learn', url=PAGE, want=[texts you see on it]) finds the one behind a page."
    return f"{len(recipes)} saved site APIs:\n" + "\n".join(sa.line(r) for r in recipes)


def show(name: str) -> str:
    recipe = sa.find(name)
    fields = "\n".join(f"  {n}: {sa.dotted(p)}" for n, p in recipe["fields"].items())
    params = "\n".join(f"  {n}: e.g. {p['example']!r}" + ({"size": ", rows a page", None: ""}.get(p.get("paging"), f", turns pages ({p.get('paging')})")) for n, p in recipe["params"].items())
    return (f"{sa.line(recipe)}\nfrom: {recipe['page_url']}\nrequest: {sa.label(recipe['request'])}\nruns: {recipe['run']} (may use: {', '.join(recipe['ways'])})\n"
            f"parameters:\n{params or '  none'}\nrows: {sa.dotted(recipe['rows'])}\nfields:\n{fields}\nsaved {recipe['saved']}")


def remove(name: str) -> str:
    recipe = sa.find(name)
    sa.remove(recipe["name"])
    return f"[ok] removed {recipe['name']}"
