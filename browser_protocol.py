"""The Chrome DevTools Protocol, for the agent that needs more than the ready-made actions:

* cdp:     one raw protocol call on the page (DOM, CSS, Emulation, Performance, Accessibility, Input...). A short list of
           methods is refused: the ones that read or write cookies, close the browser or its tabs, navigate (open does that,
           with its address check), or that other actions already own (Fetch, Runtime.evaluate, script injection).
* inject:  a script that runs in every new document of this tab before the page's own scripts (patch an API, stub a check,
           set a flag), and right now in the current one.
* rewrite: change what the page receives: replace text in a response (a JSON API, a script), serve a different body or
           status, or block requests. Matches by URL pattern (`*` is a wildcard); only matching requests are touched.

Nothing here is on by default. The browser tool puts all three behind the same approval as `eval` (BROWSER_EVAL), shows the
user the whole call, and lists what is active. This module is plain functions and classes over a CDP session, so it is
tested without a browser.
"""
import asyncio
import base64
import contextlib
import fnmatch
import json
import re

DENIED_METHODS = re.compile(
    r"^(?:Browser\.|Target\.|Fetch\.|IO\.|Storage\.(?:get|set|clear|override)\w*Cookies?|Storage\.clearDataForOrigin|"
    r"Network\.(?:getCookies|getAllCookies|setCookies?|deleteCookies|clearBrowserCookies|loadNetworkResource|"
    r"setRequestInterception|enable|disable)$|Page\.(?:navigate|navigateToHistoryEntry|close|crash|"
    r"addScriptToEvaluateOnNewDocument|removeScriptToEvaluateOnNewDocument|setDocumentContent)$|"
    r"DOM\.setFileInputFiles$|Runtime\.(?:evaluate|callFunctionOn|compileScript|runScript)$|Security\.|SystemInfo\.|Input\.dispatchDragEvent$)",
    re.IGNORECASE)
_OWNER = {"Fetch.": "rewrite", "Runtime.": "eval", "Page.addScript": "inject", "Page.removeScript": "inject",
          "Page.navigate": "open", "DOM.setFileInputFiles": "upload", "Network.enable": "network", "Network.disable": "network"}
MAX_RESULT = 4000
MAX_RULES = 10
MAX_BODY = 5_000_000


def check_method(method: str) -> str:
    """The method, trimmed, if the agent may call it. Raises ValueError with what to use instead."""
    method = (method or "").strip()
    if not re.fullmatch(r"[A-Z][A-Za-z]+\.[a-z][A-Za-z]+", method):
        raise ValueError(f"{method!r} is not a protocol method: it looks like Domain.method, e.g. DOM.getDocument or "
                         "Emulation.setCPUThrottlingRate")
    if DENIED_METHODS.search(method):
        owner = next((v for k, v in _OWNER.items() if method.startswith(k)), "")
        if owner:
            raise ValueError(f"{method} is not allowed here: use browser(action='{owner}') for that")
        raise ValueError(f"{method} is not allowed here (it reads or changes cookies, closes the browser or a tab, or "
                         "changes security settings)")
    return method


def parse_params(code: str) -> dict:
    """The call's params from a JSON object string ('' = none)."""
    if not (code or "").strip():
        return {}
    try:
        params = json.loads(code)
    except ValueError as e:
        raise ValueError(f"params must be a JSON object, e.g. {{\"nodeId\": 1}}: {e}") from e
    if not isinstance(params, dict):
        raise ValueError("params must be a JSON object, e.g. {\"nodeId\": 1}")  # noqa: TRY004 - one error type for every bad argument
    return params


def compact(result, limit: int = MAX_RESULT) -> str:
    """A protocol result as short JSON, cut with a note saying how much was left out."""
    text = json.dumps(result, ensure_ascii=False, separators=(",", ":"), default=str)
    return text if len(text) <= limit else text[:limit] + f"... [{len(text) - limit} more characters: ask for a narrower call]"


class Rule:
    """One rewrite rule: which requests (`match`) and what to do with their responses."""

    def __init__(self, spec: dict):
        if not isinstance(spec, dict) or not spec.get("match"):
            raise ValueError("each rule needs match: a URL pattern such as \"*/api/items*\" (`*` is a wildcard)")
        known = {"match", "find", "replace", "regex", "status", "body", "headers", "content_type", "block"}
        extra = set(spec) - known
        if extra:
            raise ValueError(f"unknown rule field(s) {sorted(extra)}; use {sorted(known)}")
        self.match = str(spec["match"])
        self.find = spec.get("find")
        self.replace = str(spec.get("replace", ""))
        self.regex = bool(spec.get("regex"))
        self.status = int(spec["status"]) if spec.get("status") else 0
        self.body = spec.get("body")
        self.headers = {str(k): str(v) for k, v in (spec.get("headers") or {}).items()}
        self.content_type = str(spec.get("content_type") or "")
        self.block = bool(spec.get("block"))
        if not (self.find is not None or self.body is not None or self.status or self.block or self.headers):
            raise ValueError("a rule needs something to do: find (+replace), body, status, headers or block")
        if self.body is not None and len(str(self.body)) > MAX_BODY:
            raise ValueError("body is too long")
        if self.regex and self.find is not None:
            try:
                re.compile(str(self.find))  # a bad pattern is the agent's error now, not a page that hangs later
            except re.error as e:
                raise ValueError(f"find is not a valid regular expression: {e}") from e
        self.hits = 0

    def matches(self, url: str) -> bool:
        return fnmatch.fnmatchcase(url, self.match)

    def describe(self) -> str:
        what = ("block" if self.block else f"replace {str(self.find)[:40]!r} with {self.replace[:40]!r}" if self.find is not None
                else f"serve {self.status or 200}" + (f" with a {len(str(self.body))}-character body" if self.body is not None else ""))
        return f"{self.match} -> {what} ({self.hits} applied)"


def parse_rules(code: str) -> list[Rule]:
    """Rules from JSON: one object or a list of them."""
    try:
        data = json.loads(code)
    except ValueError as e:
        raise ValueError(f"rules must be JSON, e.g. {{\"match\": \"*/api/items*\", \"find\": \"sold out\", \"replace\": \"in stock\"}}: {e}") from e
    specs = data if isinstance(data, list) else [data]
    if not 0 < len(specs) <= MAX_RULES:
        raise ValueError(f"give 1 to {MAX_RULES} rules")
    return [Rule(s) for s in specs]


_DROP_HEADERS = {"content-length", "content-encoding", "transfer-encoding"}


def changed_body(rule: Rule, raw: bytes) -> bytes | None:
    """The response body after a find/replace rule, or None when it isn't text or nothing matched."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    new = re.sub(str(rule.find), rule.replace, text) if rule.regex else text.replace(str(rule.find), rule.replace)
    return None if new == text else new.encode("utf-8")


class Rewriter:
    """Applies Rules to the responses of one tab through the Fetch domain. Only requests that match a rule are paused;
    anything that goes wrong lets the original response through, so a bad rule never leaves a page hanging."""

    def __init__(self, cdp, rules: list[Rule]):
        self.cdp, self.rules = cdp, rules
        self._listener = lambda event: asyncio.ensure_future(self._paused(event))

    async def attach(self) -> None:
        self.cdp.on("Fetch.requestPaused", self._listener)
        await self.cdp.send("Fetch.enable", {"patterns": [{"urlPattern": r.match, "requestStage": "Response"} for r in self.rules]})

    async def detach(self) -> None:
        with contextlib.suppress(Exception):
            await self.cdp.send("Fetch.disable")
        with contextlib.suppress(Exception):
            self.cdp.remove_listener("Fetch.requestPaused", self._listener)

    async def _paused(self, event: dict) -> None:
        rid, url = event["requestId"], event["request"]["url"]
        rule = next((r for r in self.rules if r.matches(url)), None)
        try:
            redirect = str(event.get("responseStatusCode", 0)).startswith("3")
            if rule is None or (redirect and not rule.block):
                await self.cdp.send("Fetch.continueResponse", {"requestId": rid})  # a redirect or no rule: untouched
                return
            if rule.block:
                rule.hits += 1
                await self.cdp.send("Fetch.failRequest", {"requestId": rid, "errorReason": "BlockedByClient"})
                return
            headers = [h for h in event.get("responseHeaders", []) if h["name"].lower() not in _DROP_HEADERS]
            status = event.get("responseStatusCode", 200)
            if rule.body is not None or (rule.status and rule.find is None):
                body = str(rule.body or "").encode("utf-8")
                status = rule.status or 200
                if rule.content_type:
                    headers = [h for h in headers if h["name"].lower() != "content-type"] + [{"name": "Content-Type", "value": rule.content_type}]
            else:
                got = await self.cdp.send("Fetch.getResponseBody", {"requestId": rid})
                raw = base64.b64decode(got["body"]) if got.get("base64Encoded") else got["body"].encode("utf-8")
                body = changed_body(rule, raw) if rule.find is not None else raw
                if body is None:
                    await self.cdp.send("Fetch.fulfillRequest", {"requestId": rid, "responseCode": status, "responseHeaders": headers,
                                                                 "body": base64.b64encode(raw).decode()})
                    return
                status = rule.status or status
            override = {k.lower() for k in rule.headers}
            headers = [h for h in headers if h["name"].lower() not in override] + [{"name": k, "value": v} for k, v in rule.headers.items()]
            rule.hits += 1
            await self.cdp.send("Fetch.fulfillRequest", {"requestId": rid, "responseCode": status, "responseHeaders": headers,
                                                         "body": base64.b64encode(body).decode()})
        except Exception:  # noqa: BLE001 - never leave the page waiting on a request we failed to answer
            with contextlib.suppress(Exception):
                await self.cdp.send("Fetch.continueResponse", {"requestId": rid})

    def summary(self) -> str:
        return "\n".join(f"  {r.describe()}" for r in self.rules)
