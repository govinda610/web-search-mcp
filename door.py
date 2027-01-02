"""The door: what an agent's tab sends is looked at before it leaves Chrome, whatever was clicked, pressed or run to send it.

A button's name says little ("Next" can hand in an application, Enter can too, a script has no name at all), but for anything to happen
the page must send something. So Chrome holds every writing request of the agents' tabs (Fetch.enable on the whole browser: pages, frames
of other sites, workers, service workers, beacons, new tabs) until somebody who is not the agent says yes: whoever reads /ui/api/door with
the person's own token. With nobody there, or no answer in time, it doesn't leave.

It runs in a thread of its own, so a busy server never leaves a page hanging. Not seen here: WebSocket messages, and data put into the
address of a picture or script. BROWSER_DOOR names the profiles that have one ("owner,wife"); without it browser_actions.gate asks as before."""
import asyncio
import atexit
import contextlib
import json
import os
import re
import secrets
import signal
import threading
import time
import zlib
from base64 import b64decode
from urllib.parse import parse_qsl, unquote_plus, urlparse

KINDS = ("Document", "XHR", "Fetch", "Ping", "Other")
READS = {"GET", "HEAD", "OPTIONS"}
# Proves a browser, measures a visit: never waits. With something of the person's in it, a measuring one is dropped.
PROVES = re.compile(r"^([\w-]+\.)*(recaptcha\.net|hcaptcha\.com|challenges\.cloudflare\.com|arkoselabs\.com|funcaptcha\.com|captcha-delivery\.com|datadome\.co|friendlycaptcha\.(com|eu)|seondnsresolve\.com|px-cloud\.net|protechts\.net|perimeterx\.net)/"
                    r"|^(www\.)?(google|gstatic)\.com/recaptcha/|^[^/]+/cdn-cgi/", re.I)
MEASURES = re.compile(r"(^|\.)(google-analytics\.com|analytics\.google\.com|doubleclick\.net|googlesyndication\.com|googleadservices\.com|googletagmanager\.com|facebook\.net|"
                      r"px\.ads\.linkedin\.com|alb\.reddit\.com|hotjar\.(com|io)|mixpanel\.com|segment\.(io|com)|fullstory\.com|clarity\.ms|sentry\.io|nr-data\.net|datadoghq(-browser-agent)?\.com|"
                      r"browser-intake-[\w-]*datadoghq\.com|amplitude\.com|snowplowanalytics\.com|spl\.greenhouse\.io|events\.framer\.com|usercentrics\.eu|cookielaw\.org|onetrust\.com)$"
                      r"|^www\.google\.(com|co\.\w+)/(g|j|ccm|rmkt|pagead)/|^www\.linkedin\.com/li/track|^www\.facebook\.com/tr/?$", re.I)
SECRET_KEY = re.compile(r"passw|passcode|secret|otp\b|csrf|xsrf|verificationcode|authenticity|captcha|card.?number|cvv|cvc", re.I)
ASK_WAIT = float(os.environ.get("BROWSER_DOOR_WAIT", "45"))  # seconds a page may wait for the answer
NOBODY = 15  # seconds since the last look at the questions: nobody is there to answer
BODY = 60_000  # characters of a request that are shown
UNPACKED = 4_000_000  # bytes of a packed request that are looked at
TREE_FOR = 20  # seconds a frame's tab is remembered
HAND = 45  # seconds after the person's own click or key that what their page sends counts as sent by them (captcha and checks included)
AFTER_US = 5  # ...when their click came this long after the agent's last step: a click to stop it is no yes to what the agent did

# What the page shows around the request: enough to tell step 2 of 6 from the last one, and whom a message is for.
PAGE = r"""(() => {
  const docs = [document]; for (const f of document.querySelectorAll('iframe')) { try { if (f.contentDocument) docs.push(f.contentDocument); } catch (e) {} }
  const all = (s) => docs.flatMap((d) => [...d.querySelectorAll(s)]).filter((e) => e.getClientRects().length), clean = (s) => (s || '').replace(/\s+/g, ' ').trim();
  const words = (s, n, long) => [...new Set(all(s).map((e) => clean(e.innerText || e.value || e.getAttribute('aria-label')).slice(0, long)).filter(Boolean))].slice(0, n);
  const FIELD = 'input:not([type=hidden]),textarea,select', before = (a, b) => a.compareDocumentPosition(b) & 4, ids = (e) => (e.getAttribute('aria-labelledby') || '').split(' ').map((i) => i && e.ownerDocument.getElementById(i)?.innerText || '').join(' ').trim();
  /* the words that stand before a field and belong to no other one */
  const near = (e) => { for (let n = e.parentElement, i = 0; n && i < 5; n = n.parentElement, i++) {
    if ([...n.querySelectorAll(FIELD)].some((f) => f !== e && !e.contains(f) && f.getClientRects().length)) return '';
    const found = [...n.querySelectorAll('label,legend,[class*=label i],[class*=question i],h3,h4')].filter((l) => !l.contains(e) && before(l, e) && clean(l.innerText) && !(l.control && l.control !== e && !e.contains(l.control)));
    if (found.length) return clean(found[found.length - 1].innerText); } return ''; };
  const label = (e) => clean(e.labels?.[0]?.innerText || ids(e) || e.getAttribute('aria-label') || near(e) || e.placeholder || e.name || e.id).slice(0, 200);
  const inside = (g) => { const first = g.querySelector(FIELD + ',button'); return first && [...g.querySelectorAll('label,[class*=label i],[class*=question i],h3,h4')].find((l) => before(l, first) && !l.contains(first) && !l.control && clean(l.innerText))?.innerText; };
  /* a chosen option: the question it answers, and its own words */
  const question = (e) => { const g = e.closest('fieldset,[role=radiogroup],[role=group]');
    return clean(g && (g.querySelector('legend')?.innerText || g.getAttribute('aria-label') || ids(g) || inside(g) || near(g)) || e.name).slice(0, 200); };
  const boxes = all('input,textarea,select,[contenteditable=true]').filter((e) => !['hidden', 'password', 'submit', 'button', 'file', 'image'].includes(e.type)), on = (e) => !['radio', 'checkbox'].includes(e.type) || e.checked;
  const said = boxes.map((e) => e.type === 'radio' ? [question(e), label(e) || e.value] : e.type === 'checkbox' ? [[question(e), label(e)].filter(Boolean).join(': ').slice(0, 300), 'ticked']
      : [label(e), clean(e.tagName === 'SELECT' ? e.selectedOptions[0]?.text : e.value ?? e.innerText).slice(0, 4000)]);
  const values = said.filter(([, v], i) => v && on(boxes[i])).slice(0, 120);
  for (const e of docs.flatMap((d) => [...d.querySelectorAll('[role=radio][aria-checked=true],[role=combobox]:not(input)')]).filter((e) => e.getClientRects().length).slice(0, 60))
    { const v = clean(e.innerText || e.getAttribute('aria-label')).slice(0, 200); if (v) values.push([e.getAttribute('role') === 'radio' ? question(e) : label(e) || question(e), v]); }
  for (const e of all('[aria-pressed=true]')) { const g = e.closest('[role=group],[role=radiogroup],fieldset') || e.parentElement; /* Yes | No as two buttons */
    if (g.querySelectorAll('[aria-pressed]').length > 1 && question(e)) values.push([question(e), clean(e.innerText || e.getAttribute('aria-label')).slice(0, 200)]); }
  for (const e of all('button[aria-haspopup=listbox]')) { const v = clean(e.innerText).slice(0, 200), q = clean(e.labels?.[0]?.innerText || ids(e) || near(e)).slice(0, 200); /* a list that opens from a button (Workday) */
    if (v && q && !/^select( one)?$/i.test(v)) values.push([q, v]); }
  const empty = [...new Set(said.filter(([q, v], i) => !(v && on(boxes[i])) && !values.some(([asked]) => asked === q)).map(([q]) => q))].slice(0, 120); // what was there on an earlier look may have been taken out since
  const talk = docs.flatMap((d) => [...d.querySelectorAll('.msg-overlay-conversation-bubble--is-active, .msg-convo-wrapper, .msg-thread, .artdeco-modal')]).filter((e) => e.getClientRects().length);
  const people = [...new Set(talk.flatMap((e) => [...e.querySelectorAll('a[href*="/in/"]')].map((a) => a.href.split(/[?#]/)[0])))].slice(0, 6);
  return { url: location.href, title: document.title, text: clean(document.body?.innerText).slice(0, 900), headings: words('h1,h2,h3,legend,[aria-current],[role=progressbar],[class*=step][class*=active]', 14, 120), buttons: words('button,input[type=submit],[role=button]', 24, 50), values, empty, people,
    secrets: docs.flatMap((d) => [...d.querySelectorAll('input[type=password]')]).map((e) => e.value).filter((v) => v.length > 2) };
})()"""

DOORS: dict[str, "Door"] = {}  # profile -> its door


def wanted(profile: str) -> bool:
    return profile in {name.strip() for name in os.environ.get("BROWSER_DOOR", "").split(",") if name.strip()}


def of(profile: str, url: str = "", **watch) -> "Door | None":
    """This profile's door, opened on first use. None: it has none."""
    if not wanted(profile):
        return None
    if profile not in DOORS and url:
        DOORS[profile] = Door(profile, url, **watch)
        atexit.register(DOORS[profile].shut)
        if threading.current_thread() is threading.main_thread():
            shut_on_signal()
        threading.Thread(target=DOORS[profile].work, name=f"door {profile}", daemon=True).start()
    return DOORS.get(profile)


def same_site(one: str, other: str) -> bool:
    return bool(one) and bool(other) and one.split(".")[-2:] == other.split(".")[-2:]


def body_of(request: dict) -> str:
    parts = b"".join(b64decode(part["bytes"]) for part in request.get("postDataEntries", []) if part.get("bytes"))
    if parts[:2] == b"\x1f\x8b":  # packed by the page itself (LinkedIn does): what leaves is what is inside
        with contextlib.suppress(zlib.error):
            return zlib.decompressobj(31).decompress(parts, UNPACKED).decode("utf-8", "replace")
    return request.get("postData") or parts.decode("utf-8", "replace")


def is_event_log(host: str, path: str, body: str) -> bool:
    """LinkedIn's log of what was looked at and how long it took: {"clientContext", "requests": [{"payload": {"name": "PageViewEvent", "payload": "..."}}]}, sent every few
    seconds to an address of random letters. Nothing it does (a message, an invitation, an application) goes that way."""
    names = re.findall(r'"payload": ?\{"name": ?"(\w+)"', body)
    return host.endswith("linkedin.com") and path.count("/") == 1 and body.startswith('{"clientContext"') and bool(names) and all(name.endswith("Event") for name in names)


def without_secrets(body: str, secret_values: list[str]) -> str:
    """The body as it may be shown: no password, code, or token that only the site needs."""
    for value in secret_values:
        for form in {value, json.dumps(value)[1:-1]}:
            body = body.replace(form, "[hidden]")
    stripped = body.lstrip()
    if stripped[:1] in "{[":
        with contextlib.suppress(ValueError):
            return json.dumps(_hide(json.loads(body)), ensure_ascii=False)
    if "=" in body and "\n" not in body[:200]:
        pairs = parse_qsl(body, keep_blank_values=True)
        if pairs:
            return "&".join(f"{key}={'[hidden]' if SECRET_KEY.search(key) else value}" for key, value in pairs)
    return re.sub(r'(name="[^"]*(?:csrf|captcha|token|passw)[^"]*"\s+)[^\r\n]+', r"\1[hidden]", body, flags=re.I)


def _hide(value, key=""):
    if isinstance(value, dict):
        return {name: _hide(inner, name) for name, inner in value.items()}
    if isinstance(value, list):
        return [_hide(inner, key) for inner in value]
    return "[hidden]" if isinstance(value, str) and value and SECRET_KEY.search(key) else value


def carried(values: list, body: str) -> list[int]:
    """[how many of the answers on the page leave with this request, how many there are]. Ticks and one-letter answers don't count."""
    plain = " ".join(body.replace("\\n", " ").split()).lower()
    plain += " " + unquote_plus(body).lower()
    counted = {" ".join(value.split()).lower() for _, value in values if len(value) > 2 and value != "ticked"}
    return [sum(value[:200] in plain or json.dumps(value[:200])[1:-1] in plain for value in counted), len(counted)]


class Door:
    def __init__(self, profile: str, url: str, tabs, tell):
        """tabs() -> the Chrome ids of the agents' tabs; tell(tab, text): a note for the agent there."""
        self.profile, self.url, self.tabs, self.tell = profile, url.rstrip("/"), tabs, tell
        self.up = False
        self.ws = None
        self.calls: dict[int, asyncio.Future] = {}
        self.number = 0
        self.targets: dict[str, dict] = {}  # everything open in Chrome: id -> {"type", "opener", "parent"}
        self.frames: dict[str, tuple[float, str]] = {}  # a frame inside a tab -> (when looked up, its tab)
        self.waiting: dict[str, int] = {}  # tab -> requests held now
        self.passed: set[str] = set()  # requests let out with a yes: where a redirect sends them is the same step
        self.out: dict[str, str] = {}  # request -> the question whose answer (the site's) is reported
        self.questions: dict[str, dict] = {}
        self.news: list[dict] = []  # what became of requests that were let out, until somebody reads it
        self.looked = 0.0
        self.did: dict[str, str] = {}  # tab -> the agent's last step there
        self.before: dict[str, dict] = {}  # tab -> its page right before that step
        self.stepped: dict[str, float] = {}  # tab -> when that was
        self.touched: dict[str, float] = {}  # tab -> when the person clicked or typed there
        self.trail: dict[str, list[str]] = {}  # tab -> the pages it came through since an address was typed: a form is often on another site than the posting
        self.files: dict[str, dict[str, dict]] = {}  # tab -> where a file was attached -> {"name", "sha256"}
        self.held: set[str] = set()  # requests Chrome holds for us now
        self.closing = False
        self.loop = None
        self.looking: set = set()

    # ------------------------------------------------------------ for the rest of the server, from any thread

    def answer(self, number: str, allow: bool, why: str = "", final: bool = False, watch: bool = False) -> bool:
        """final: say afterwards what the site answered. watch: say what the page shows a few seconds later."""
        question = self.questions.get(number)
        if not question or question["said"].is_set():
            return False
        question.update(allow=bool(allow), why=str(why)[:900], final=bool(final), watch=bool(watch))
        question["said"].set()
        return True

    def asked(self) -> dict:
        """The questions nobody has taken yet, and news of those let out. Reading them is being there."""
        self.looked = time.time()
        fresh = [item for item in self.questions.values() if not item["taken"]]
        for item in fresh:
            item["taken"] = True
        news, self.news = self.news, []
        return {"questions": [{"id": item["id"], **item["facts"]} for item in fresh], "news": news}

    async def step(self, tab: str, did: str) -> None:
        """An agent is about to do this in its tab."""
        self.did[tab], self.stepped[tab] = did[:300], time.time()

        async def look():
            with contextlib.suppress(Exception):
                self.before[tab] = await self._read_tab(tab)
        if self.loop and tab:
            await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(look(), self.loop))

    def touch(self, tab: str) -> None:
        """The person clicked or typed in this tab themselves."""
        self.touched[tab] = time.time()

    def by_hand(self, tab: str) -> bool:
        """Whether the person, not the agent, made this tab send something. That they stopped the agent, or only look on, doesn't make it theirs."""
        last = self.touched.get(tab, 0)
        return time.time() - last < HAND and last > self.stepped.get(tab, 0) + AFTER_US

    def attached_file(self, tab: str, where: str, name: str, digest: str) -> None:
        files = self.files.setdefault(tab, {})
        files.pop(where, None)
        files[where] = {"name": name, "sha256": digest}  # the latest last

    def typed_address(self, tab: str) -> None:
        """The agent opens an address of its own choice: what came before is no way to it."""
        self.trail[tab] = []
        self.files.pop(tab, None)

    def shut(self) -> None:
        """The server stops: Chrome would send what it still holds as soon as our line is gone, so that is thrown away first."""
        self.closing = True  # and what comes now is not asked about any more

        async def drop():
            await asyncio.gather(*(self.call("Fetch.failRequest", requestId=number, errorReason="Aborted") for number in list(self.held)), return_exceptions=True)
        if self.up and self.loop and self.held:
            with contextlib.suppress(Exception):
                asyncio.run_coroutine_threadsafe(drop(), self.loop).result(3)

    def busy(self, tabs) -> bool:
        return any(self.waiting.get(tab) for tab in tabs)

    # ------------------------------------------------------------ Chrome

    def work(self) -> None:
        asyncio.run(self._stay())

    async def _stay(self) -> None:
        self.loop = asyncio.get_running_loop()
        while True:
            with contextlib.suppress(Exception):  # Chrome isn't running, or went away: until it is back nobody is let through on the strength of this door
                await self._attached()
            self.up = False
            await asyncio.sleep(0.5)

    async def _attached(self) -> None:
        import httpx
        import websockets  # installed with playwright

        async with httpx.AsyncClient(timeout=5) as client:
            address = (await client.get(f"{self.url}/json/version")).json()["webSocketDebuggerUrl"]
        async with websockets.connect(address, max_size=None, ping_interval=10, ping_timeout=20) as self.ws:
            self.calls, self.targets, self.frames, self.waiting, self.held = {}, {}, {}, {}, set()
            reading = asyncio.ensure_future(self._listen())
            try:
                await self.call("Target.setDiscoverTargets", discover=True)
                await self.call("Fetch.enable", patterns=[{"urlPattern": "http*", "resourceType": kind, "requestStage": "Request"} for kind in KINDS])
                await self._renew()
                self.up = True
                await reading
            finally:
                self.up = False
                reading.cancel()
                for call in self.calls.values():
                    call.cancel()

    async def _renew(self) -> None:
        """What is open already keeps the line to the network it got before the door was there, and would send past it (only a change of page would be held).
        Turning Chrome's holding on and off for that page alone makes it build a new one, which goes through here."""
        for target in [one for one in (await self.call("Target.getTargets"))["targetInfos"] if one["type"] in ("page", "iframe", "worker", "shared_worker", "service_worker") and one["url"].startswith("http")]:
            with contextlib.suppress(Exception):  # closed meanwhile
                async with self._inside_of(target["targetId"]) as ask:
                    await ask("Fetch.enable", patterns=[{"urlPattern": "http://nothing.invalid/"}])
                    await ask("Fetch.disable")

    async def _listen(self) -> None:
        jobs = set()
        async for raw in self.ws:
            message = json.loads(raw)
            if "id" in message:
                call = self.calls.pop(message["id"], None)
                if call and not call.done():
                    call.set_exception(RuntimeError(message["error"].get("message", "refused"))) if "error" in message else call.set_result(message["result"])
                continue
            method, params = message["method"], message["params"]
            if method == "Fetch.requestPaused":
                job = asyncio.ensure_future(self._paused(params))
                jobs.add(job)
                job.add_done_callback(jobs.discard)
            elif method in ("Target.targetCreated", "Target.targetInfoChanged"):
                info = params["targetInfo"]
                self.targets[info["targetId"]] = {"type": info["type"], "opener": info.get("openerId") or "", "parent": info.get("parentFrameId") or info.get("openerFrameId") or "", "url": info.get("url") or ""}
                if info["type"] == "page" and info.get("url", "").startswith("http"):
                    way = self.trail.setdefault(info["targetId"], list(self.trail.get(info.get("openerId") or "", [])))
                    if info["url"] not in way[-1:]:
                        way.append(info["url"][:1000])
                        del way[:-15]
            elif method == "Target.targetDestroyed":
                self.targets.pop(params["targetId"], None)
                for of_tab in (self.did, self.before, self.stepped, self.touched, self.trail, self.files):
                    of_tab.pop(params["targetId"], None)

    async def call(self, name: str, session: str = "", **params):
        self.number += 1
        number, found = self.number, asyncio.get_running_loop().create_future()
        self.calls[number] = found
        await self.ws.send(json.dumps({"id": number, "method": name, "params": params, **({"sessionId": session} if session else {})}))
        return await asyncio.wait_for(found, 20)

    @contextlib.asynccontextmanager
    async def _inside_of(self, target: str):
        """A line to one page, for a moment."""
        session = (await self.call("Target.attachToTarget", targetId=target, flatten=True))["sessionId"]
        try:
            yield lambda name, **params: asyncio.wait_for(self.call(name, session, **params), 3)
        finally:
            with contextlib.suppress(Exception):
                await self.call("Target.detachFromTarget", sessionId=session)

    # ------------------------------------------------------------ whose request it is

    async def _tab_of(self, event: dict) -> str:
        """The agents' tab a request comes from, "" when it is somebody else's. What can't be told and looks like theirs counts as theirs."""
        ours, frame = set(self.tabs()), event.get("frameId") or ""
        target, seen = frame, set()
        while target in self.targets and target not in seen:  # a frame of another site hangs under its page, a window under the one that opened it
            seen.add(target)
            if target in ours:
                return target
            above = self.targets[target]["opener"] or self.targets[target]["parent"]
            target = above if above in self.targets else await self._inside(above, ours) if above else ""
        if frame in self.targets:
            return ""
        found = await self._inside(frame, ours) if frame else ""
        if found:
            return found if found in ours else ""
        headers = {name.lower(): value for name, value in event["request"]["headers"].items()}  # a worker has no frame: by the site it runs on
        site = urlparse(headers.get("origin") or headers.get("referer") or event["request"]["url"]).hostname or ""
        return next((tab for tab in ours if same_site(site, urlparse(self.targets.get(tab, {}).get("url", "")).hostname or "")), "")

    async def _inside(self, frame: str, ours: set) -> str:
        """The open page that holds this frame."""
        at, tab = self.frames.get(frame, (0, ""))
        if time.time() - at < TREE_FOR and (tab or frame == ""):
            return tab

        def every(tree):
            yield tree["frame"]["id"]
            for child in tree.get("childFrames", []):
                yield from every(child)
        for page in sorted((one for one, info in list(self.targets.items()) if info["type"] in ("page", "iframe")), key=lambda one: one not in ours):
            with contextlib.suppress(Exception):
                async with self._inside_of(page) as ask:
                    for inner in every((await ask("Page.getFrameTree"))["frameTree"]):
                        self.frames[inner] = (time.time(), page)
            if frame in self.frames and self.frames[frame][1] == page:
                return page
        return ""

    # ------------------------------------------------------------ one request

    async def _paused(self, event: dict) -> None:
        number, request = event["requestId"], event["request"]
        self.held.add(number)
        try:
            if "responseStatusCode" in event or "responseErrorReason" in event:  # the site's answer to one that was let out as the last step
                self.news.append({"id": self.out.pop(number, ""), "status": event.get("responseStatusCode") or 0})
                return await self.call("Fetch.continueResponse" if "responseStatusCode" in event else "Fetch.continueRequest", requestId=number)
            tab = await self._tab_of(event)
            if not tab or not await self._waits(event, tab):
                return await self.call("Fetch.continueRequest", requestId=number)
            await self._ask(event, tab)
        except Exception as error:  # noqa: BLE001 - whatever went wrong, nothing leaves by mistake
            print(f"door {self.profile}: {request['method']} {request['url'][:120]}: {error!r}", flush=True)
            with contextlib.suppress(Exception):
                await self.call("Fetch.failRequest", requestId=number, errorReason="Aborted")
        finally:
            self.held.discard(number)

    async def _waits(self, event: dict, tab: str) -> bool:
        request, place = event["request"], urlparse(event["request"]["url"])
        where = f"{place.hostname}{place.path}"
        if PROVES.search(where):
            return False
        if event.get("redirectedRequestId") in self.passed and (request["method"] in READS or same_site(place.hostname or "", urlparse(request["headers"].get("Origin") or "").hostname or place.hostname or "")):
            return False  # where the site sends them on to
        if request["method"] in READS:  # a form can also put the answers into the address
            return event["resourceType"] == "Document" and len(parse_qsl(place.query)) > 2 and (await self._page(event, tab))["carries"][0] > 1
        return True

    async def _page(self, event: dict, tab: str) -> dict:
        """The page a request comes from, and how much of what stands in it leaves."""
        if "seen" not in event:
            request = event["request"]
            page = None
            if event["resourceType"] != "Document":  # while Chrome holds a change of page, that page doesn't answer: then as it was before the step
                with contextlib.suppress(Exception):
                    page = await self._read_tab(tab)
            page = page or self.before.get(tab) or {"url": self.targets.get(tab, {}).get("url", ""), "title": "", "headings": [], "buttons": [], "values": [], "empty": [], "people": [], "secrets": [], "text": ""}
            event["seen"] = {**page, "carries": carried(page["values"], body_of(request) or urlparse(request["url"]).query)}
        return event["seen"]

    async def _read_tab(self, tab: str) -> dict:
        """A tab with the frames in it that hold a form, also those of other sites."""
        async with self._inside_of(tab) as ask:
            page = await self._read(ask)
            frames = [child["frame"]["id"] for child in (await ask("Page.getFrameTree"))["frameTree"].get("childFrames", [])][:6]
            for frame in frames:
                with contextlib.suppress(Exception):
                    self._add(page, await self._read(ask, frame))
        for target, info in list(self.targets.items()):
            if info["type"] == "iframe" and info["parent"] in (tab, *frames):
                with contextlib.suppress(Exception):
                    async with self._inside_of(target) as ask:
                        self._add(page, await self._read(ask))
        return page

    @staticmethod
    async def _read(ask, frame: str = "") -> dict:
        where = {"contextId": (await ask("Page.createIsolatedWorld", frameId=frame))["executionContextId"]} if frame else {}
        return (await ask("Runtime.evaluate", expression=PAGE, returnByValue=True, timeout=2000, **where))["result"]["value"]

    @staticmethod
    def _add(page: dict, inner: dict) -> None:
        if inner["values"] or inner["secrets"]:
            for key in ("headings", "buttons", "values", "empty", "people", "secrets"):
                page[key] += [one for one in inner[key] if one not in page[key]]

    async def _ask(self, event: dict, tab: str) -> None:
        number, request, place = event["requestId"], event["request"], urlparse(event["request"]["url"])
        if self.closing:
            return await self.call("Fetch.failRequest", requestId=number, errorReason="Aborted")
        self.waiting[tab] = self.waiting.get(tab, 0) + 1
        try:
            page = await self._page(event, tab)
            if MEASURES.search(place.hostname or "") or MEASURES.search(f"{place.hostname}{place.path}") or is_event_log(place.hostname or "", place.path, body_of(request)):
                if page["carries"][0]:
                    return await self.call("Fetch.failRequest", requestId=number, errorReason="BlockedByClient")
                return await self.call("Fetch.continueRequest", requestId=number)
            mine = self.by_hand(tab)
            headers = {name.lower(): value for name, value in request["headers"].items()}
            facts = {"tab": tab, "trail": self.trail.get(tab, [])[-15:], "files": list(self.files.get(tab, {}).values()), "page": {key: page[key] for key in ("url", "title", "headings", "buttons", "people")}, "values": page["values"], "empty": page["empty"], "carries": page["carries"], "did": self.did.get(tab, ""),
                     "method": request["method"], "url": without_query_secrets(request["url"]), "kind": event["resourceType"], "type": headers.get("content-type", "").split(";")[0],
                     "body": without_secrets(body_of(request), page["secrets"])[:BODY], "by_hand": mine}
            if mine:  # the person presses themselves: nothing to ask, but worth knowing
                facts |= {"values": [], "body": ""}
            question = {"id": secrets.token_hex(5), "facts": facts, "taken": False, "said": threading.Event(), "allow": mine, "why": "", "final": mine, "watch": False, "at": time.time()}
            self.questions[question["id"]] = question
            if not mine:
                await self._answered(question)
            if question["allow"]:
                self.passed.add(event.get("networkId") or number)
                self.passed.add(number)
                if len(self.passed) > 5000:
                    self.passed.clear()
                if question["final"]:
                    self.out[number] = question["id"]
                if question["watch"]:
                    self.looking.add(job := asyncio.ensure_future(self._afterwards(question["id"], tab, page)))
                    job.add_done_callback(self.looking.discard)
                return await self.call("Fetch.continueRequest", requestId=number, interceptResponse=bool(question["final"]))
            self.tell(tab, f"HELD AT THE DOOR: {request['method']} {place.hostname}{place.path[:80]} did not leave the browser. {question['why'] or 'Nobody was there to allow it.'}")
            await self.call("Fetch.failRequest", requestId=number, errorReason="Aborted")
        finally:
            self.waiting[tab] -= 1
            for old in [key for key, item in self.questions.items() if time.time() - item["at"] > 300]:
                del self.questions[old]

    async def _afterwards(self, number: str, tab: str, before: dict) -> None:
        """What the page says after a step that was let out as no last one. Nothing when it stayed as it was."""
        await asyncio.sleep(5)
        with contextlib.suppress(Exception):
            page = await self._read_tab(tab)
            if (page["url"], page["title"], page["text"]) != (before["url"], before["title"], before.get("text")):
                self.news.append({"id": number, "after": {key: page[key] for key in ("url", "title", "headings", "buttons", "text")}})

    async def _answered(self, question: dict) -> None:
        until = time.time() + ASK_WAIT
        while time.time() < until and not question["said"].is_set():
            if time.time() - max(self.looked, question["at"]) > NOBODY:
                return
            await asyncio.sleep(0.03)


def without_query_secrets(url: str) -> str:
    return re.sub(r"(?i)([?&][^=&]*(?:token|key|secret|sig|auth|code)[^=&]*=)[^&#]+", r"\1[hidden]", url)[:2000]


def shut_on_signal() -> None:
    """A service is stopped with SIGTERM, and uvicorn then ends the process without Python's goodbye (atexit): the doors are shut in the signal itself, then it goes on as before."""
    before = signal.getsignal(signal.SIGTERM)
    if getattr(before, "shuts_doors", False):
        return

    def stop(number, frame):
        for one in DOORS.values():
            one.shut()
        if callable(before):
            return before(number, frame)
        signal.signal(number, signal.SIG_DFL)
        os.kill(os.getpid(), number)
    stop.shuts_doors = True
    signal.signal(signal.SIGTERM, stop)
