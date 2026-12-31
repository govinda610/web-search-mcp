"""Browser devtools for the action tab: a network log, a console log and JavaScript evaluation over the Chrome
DevTools Protocol (a Playwright CDPSession). A Recorder keeps the last 300 requests and 200 console entries of one
tab and fetches response bodies only on demand. Everything it returns is redacted first: the model never sees
passwords, tokens or cookies. Every message is written for the agent: what happened and what to call next."""
import asyncio
import base64
import json
import re
import time
from collections import deque
from urllib.parse import urlparse

NETWORK_KEEP, CONSOLE_KEEP, EVAL_TIMEOUT = 300, 200, 10
DATA_TYPES = {"Document", "XHR", "Fetch", "EventSource", "WebSocket"}  # what the page's code asked for; the rest is page furniture
REDACTED = "[redacted]"
SECRET_KEY = re.compile(r"password|passwd|pwd|^pass$|^pw$|passphrase|secret|token|session|cookie|csrf|xsrf|auth|"
                        r"api_?key|credential|otp|cvv|card", re.IGNORECASE)
SECRET_HEADER = re.compile(r"token|secret|session|auth|password|passwd|cookie|key", re.IGNORECASE)
PLAIN_HEADERS = {"content-type", "accept", "user-agent", "referer", "origin", "cache-control"}
AUTHOR = re.compile(r"(?:^|[_-])[Aa]uthors?(?![a-z])")
JWT = re.compile(r"\beyJ[\w-]+\.eyJ[\w-]*(?:\.[\w-]*)?")
BEARER = re.compile(r"\b(Bearer\s+)[\w.\-~+/=]{20,}", re.IGNORECASE)
# `key=value`, `key: value` or `"key": "value"`: the key with or without matching quotes, then the value either
# quoted or running up to the next separator. `?` and `#` end a bare value so a URL's query is read as pairs.
PAIR = re.compile(r"""(?P<kq>["']?)(?P<key>[\w.\-\[\]]{1,64})(?P=kq)(?P<sep>\s*[=:]\s*)
                      (?:"(?P<dq>[^"]*)"|'(?P<sq>[^']*)'|(?P<bare>[^&\s,;}?#]*))""", re.VERBOSE)
RETURNS = re.compile(r"\breturn\b")  # a function body; anything else runs like the DevTools console
LEVELS = {"verbose": "debug", "warn": "warning", "err": "error"}  # other spellings a caller may use
KNOWN_LEVELS = {"error", "warning", "info", "debug", "log"}
API_LEVELS = {"log": "log", "info": "info", "warning": "warning", "error": "error", "debug": "debug",  # console.xxx -> our level
              "assert": "error", "dir": "log", "dirxml": "log", "table": "log", "trace": "log", "count": "log", "timeEnd": "log"}
BINARY = ("image/", "audio/", "video/", "font/", "application/octet-stream", "application/zip", "application/wasm",
          "application/pdf")


# --- redaction --------------------------------------------------------------------------------

def _secret(key: str) -> bool:
    """True for keys that hold login secrets. `author`, `post_author`, `authorId` start like `auth` without
    being one (`authorization` and `user_auth` still are)."""
    return not AUTHOR.search(key) and bool(SECRET_KEY.search(key))


def _hide(m: re.Match) -> str:
    if not _secret(m["key"]):
        return m[0]
    quote = '"' if m["dq"] is not None else "'" if m["sq"] is not None else ""
    return f'{m["kq"]}{m["key"]}{m["kq"]}{m["sep"]}{quote}{REDACTED}{quote}'


def redact_text(text: str) -> str:
    """Text with the values of secret-looking `key=value` / `"key": "value"` pairs (form posts, query strings),
    JWTs and long bearer tokens replaced by "[redacted]"."""
    return PAIR.sub(_hide, BEARER.sub(r"\g<1>" + REDACTED, JWT.sub(REDACTED, str(text or ""))))


def redact_json(value):
    """A deep copy of parsed JSON with the value of every secret-looking key replaced by "[redacted]"; strings
    inside are scrubbed by redact_text."""
    if isinstance(value, dict):
        return {k: REDACTED if _secret(str(k)) else redact_json(v) for k, v in value.items()}
    if isinstance(value, list):
        return [redact_json(v) for v in value]
    return redact_text(value) if isinstance(value, str) else value


def redact_headers(headers: dict) -> dict:
    """Headers safe to show: secret-looking names (authorization, cookie, x-api-key, anything with token/secret/
    session/auth/password/key) get "[redacted]" as the value; the rest keep their value, scrubbed of tokens."""
    return {name: REDACTED if name.lower() not in PLAIN_HEADERS and SECRET_HEADER.search(name) else redact_text(str(value))
            for name, value in (headers or {}).items()}


# --- small helpers ----------------------------------------------------------------------------

def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else f"{text[:limit]} ({len(text) - limit} more chars)"


def _size(n: int | None) -> str:
    if n is None:
        return "-"
    return f"{n}B" if n < 1024 else f"{n / 1024:.1f}KB" if n < 1048576 else f"{n / 1048576:.1f}MB"


def _pattern(find: str):
    """The caller's `find` as a case-insensitive regex; text that isn't a valid regex is matched literally."""
    find = find.strip()
    if not find:
        return None
    try:
        return re.compile(find, re.IGNORECASE)
    except re.error:
        return re.compile(re.escape(find), re.IGNORECASE)


def _where(url: str, line=None) -> str:
    """` (file:line)` as the console shows it: the file's last path segment (its host when the path is "/")."""
    if not url:
        return ""
    parts = urlparse(url)
    name = (parts.path.rsplit("/", 1)[-1] or parts.netloc)[:50]
    return f" ({name}:{line})" if line else f" ({name})"


def _compact(value) -> str:
    return json.dumps(redact_json(value), ensure_ascii=False, separators=(",", ":"))


# --- recorder ---------------------------------------------------------------------------------

class Recorder:
    """Per-tab ring buffers of network requests (last 300) and console entries (last 200)."""

    def __init__(self, cdp):
        self.cdp = cdp
        self.requests = deque(maxlen=NETWORK_KEEP)  # oldest first; each request's "seq" is the number the agent sees
        self.console = deque(maxlen=CONSOLE_KEEP)   # oldest first
        self.by_id = {}                             # Chrome requestId -> the request's latest hop
        self.by_seq = {}                            # seq -> request, the same dicts as in requests
        self.seq = 0                                # number given to the last request
        self.dropped = 0                            # requests pushed out of the ring

    def add(self, entry: dict) -> dict:
        if len(self.requests) == self.requests.maxlen:
            self.dropped += 1
            self.by_seq.pop(self.requests[0]["seq"], None)
        self.seq += 1
        entry["seq"] = self.seq
        self.requests.append(entry)
        self.by_seq[self.seq] = entry
        self.by_id[entry["id"]] = entry
        return entry

    def log(self, level: str, text: str, where: str = "", request: str = "") -> None:
        """One console line, redacted and cut; `request` is a Chrome requestId to point at."""
        line = {"level": level, "text": redact_text(text)[:300] + where}
        if request in self.by_id:
            line["text"] += f" -> request {self.by_id[request]['seq']}"
        self.console.append(line)


def reset(rec: Recorder) -> None:
    """Forget everything (the tab moved on or the agent starts over). Numbers restart at 1."""
    rec.requests.clear()
    rec.console.clear()
    rec.by_id.clear()
    rec.by_seq.clear()
    rec.seq = rec.dropped = 0


def _post(req: dict) -> str:
    return redact_text(req.get("postData") or "")[:1500]


def _new_request(rec: Recorder, e: dict) -> None:
    req, prev = e["request"], rec.by_id.get(e["requestId"])
    if prev:  # a redirect: Chrome keeps the requestId for the next hop, so finish the hop that just ended
        r = e["redirectResponse"]
        prev["resp_headers"].update(redact_headers(r.get("headers", {})))  # a login redirect sets cookies here
        prev.update(status=r["status"], status_text=r.get("statusText", ""), mime=r.get("mimeType", ""), size=r.get("encodedDataLength"),
                    timing=_timing(r.get("timing")), done=True)
    entry = rec.add({
        "id": e["requestId"], "method": req["method"], "url": redact_text(req["url"])[:1000], "type": e.get("type") or "Other",
        "status": 0, "status_text": "", "mime": "", "size": None, "error": "", "timing": {}, "total_ms": None, "cache": "", "done": False,
        "req_headers": redact_headers(req.get("headers", {})), "resp_headers": {}, "post": _post(req), "t0": e["timestamp"],
        "prev": prev["seq"] if prev else None, "next": None,
        # as the page sent it, for site_api.py to send again: only ever in memory, never shown (no cookies: Chrome reports those apart)
        "raw": {"url": req["url"], "headers": req.get("headers", {}), "post": req.get("postData") or "", "more": bool(req.get("hasPostData"))}})
    if prev:
        prev["next"] = entry["seq"]


def _request_extra(rec: Recorder, e: dict) -> None:
    entry = rec.by_id.get(e["requestId"])
    if entry:  # the headers as actually sent (adds cookie, user-agent... the page's code never set)
        entry["req_headers"].update(redact_headers(e.get("headers", {})))


def _timing(t: dict | None) -> dict:
    """dns / connect / tls / ttfb in ms from CDP's monotonic marks; a cache hit has none."""
    if not t:
        return {}

    def span(a, b):
        return round(t[b] - t[a]) if t.get(a, -1) >= 0 and t.get(b, -1) >= 0 else None
    return {"dns": span("dnsStart", "dnsEnd"), "connect": span("connectStart", "connectEnd"), "tls": span("sslStart", "sslEnd"),
            "ttfb": round(t["receiveHeadersEnd"] - t["sendEnd"]) if t.get("sendEnd", -1) >= 0 else None}


def _response(rec: Recorder, e: dict) -> None:
    entry = rec.by_id.get(e["requestId"])
    if not entry:
        return
    r = e["response"]
    entry["resp_headers"].update(redact_headers(r.get("headers", {})))
    entry.update(type=e.get("type") or entry["type"], status=r["status"], status_text=r.get("statusText", ""), mime=r.get("mimeType", ""),
                 timing=_timing(r.get("timing")),
                 cache="disk cache" if r.get("fromDiskCache") else "service worker" if r.get("fromServiceWorker")
                 else "prefetch cache" if r.get("fromPrefetchCache") else "")


def _response_extra(rec: Recorder, e: dict) -> None:
    entry = rec.by_id.get(e["requestId"])
    if entry:  # the headers as they came off the wire: Set-Cookie is reported only here
        entry["resp_headers"].update(redact_headers(e.get("headers", {})))


def _finished(rec: Recorder, e: dict) -> None:
    entry = rec.by_id.get(e["requestId"])
    if entry:
        entry.update(size=e.get("encodedDataLength"), total_ms=round((e["timestamp"] - entry["t0"]) * 1000), done=True)


def _failed(rec: Recorder, e: dict) -> None:
    entry = rec.by_id.get(e["requestId"])
    if entry and not entry["status"]:  # a 404 script also reports ERR_ABORTED after its response: the status wins
        entry.update(error=e.get("errorText", "failed"), done=True)


def _remote(r: dict) -> str:
    """One console argument as short text: strings as-is, other primitives via JSON, objects by their preview."""
    if "value" in r:
        return redact_text(r["value"]) if isinstance(r["value"], str) else _compact(r["value"])
    if "unserializableValue" in r:
        return r["unserializableValue"]
    preview = r.get("preview") or {}
    props = preview.get("properties") or []
    if props:  # a preview gives numbers and booleans as strings: give them back their type
        items = [_typed(p.get("value"), p.get("type")) for p in props]
        return _compact(items if r.get("subtype") == "array" else {p["name"]: v for p, v in zip(props, items)}) + \
            ("..." if preview.get("overflow") else "")
    return r.get("description") or r.get("type", "")


def _typed(value, kind: str):
    """A preview property as JSON would have it: numbers and booleans arrive as strings, nested objects only as a type."""
    if value is None:
        return kind or "?"
    if kind == "number":
        try:
            return json.loads(value)
        except ValueError:  # NaN, Infinity: JSON has no spelling for them
            return value
    return {"true": True, "false": False}.get(value, value) if kind == "boolean" else value


def _console_api(rec: Recorder, e: dict) -> None:
    level = API_LEVELS.get(e.get("type"))
    if not level:  # groups, clear, profiler: nothing to show
        return
    frames = (e.get("stackTrace") or {}).get("callFrames") or [{}]
    text = " ".join(_remote(a) for a in e.get("args", []))
    rec.log(level, text, _where(frames[0].get("url"), (frames[0]["lineNumber"] + 1) if "lineNumber" in frames[0] else None))


def _exception(rec: Recorder, e: dict) -> None:
    d = e["exceptionDetails"]
    ex = d.get("exception") or {}
    text = str(ex.get("description") or ex.get("value") or d.get("text") or "exception").splitlines()[0]
    if d.get("text") == "Uncaught":
        text = f"Uncaught {text}"
    rec.log("error", text, _where(d.get("url"), d["lineNumber"] + 1 if "lineNumber" in d else None))


def _log_entry(rec: Recorder, e: dict) -> None:
    """What the browser itself reports (404s, CORS, mixed content...); console calls come from Runtime only."""
    entry = e["entry"]
    rec.log(LEVELS.get(entry.get("level"), entry.get("level", "log")), entry.get("text", ""), _where(entry.get("url"), entry.get("lineNumber")),
            entry.get("networkRequestId", ""))


async def attach(cdp) -> Recorder:
    """Start recording the tab behind cdp (enable the Network, Runtime and Log domains). Call it before the page
    loads: Chrome reports requests and console output only from then on."""
    rec = Recorder(cdp)
    for event, handler in (("Network.requestWillBeSent", _new_request), ("Network.requestWillBeSentExtraInfo", _request_extra),
                           ("Network.responseReceived", _response), ("Network.responseReceivedExtraInfo", _response_extra),
                           ("Network.loadingFinished", _finished),
                           ("Network.loadingFailed", _failed), ("Runtime.consoleAPICalled", _console_api),
                           ("Runtime.exceptionThrown", _exception), ("Log.entryAdded", _log_entry)):
        cdp.on(event, lambda e, handler=handler: handler(rec, e))
    # Chrome keeps response bodies for getResponseBody; cap them (20 MB per tab, 5 MB per response) so a long
    # session on a heavy site doesn't grow the agent Chrome without bound
    await cdp.send("Network.enable", {"maxTotalBufferSize": 20_000_000, "maxResourceBufferSize": 5_000_000})
    for domain in ("Runtime", "Log"):
        await cdp.send(f"{domain}.enable")
    return rec


# --- reading ----------------------------------------------------------------------------------

def _line(e: dict) -> str:
    return f'{e["seq"]} {e["method"]} {e["error"] or e["status"] or "..."} {e["type"].lower()} {e["mime"] or "-"} {_size(e["size"])} {e["url"][:150]}'


def network(rec: Recorder, find: str = "", all_types: bool = False, start: int = 0, limit: int = 40) -> str:
    """The requests as numbered lines, oldest first. Numbers never change: browser(action='request', value=N) uses
    them. Only what the page's code asked for unless all_types; `find` is a regex over "method url mime"."""
    pattern = _pattern(find)
    rows = [e for e in rec.requests if (all_types or e["type"] in DATA_TYPES)
            and (not pattern or pattern.search(f'{e["method"]} {e["url"]} {e["mime"]}'))]
    others = [e for e in rec.requests if not all_types and e["type"] not in DATA_TYPES]
    lines = [_line(e) for e in rows[start:start + max(limit, 0)]]
    head = f"{len(rows)} requests" + (f" matching {find.strip()!r}" if pattern else "")
    if rec.dropped:
        head += f" (the {rec.dropped} oldest are gone: the log keeps {NETWORK_KEEP})"
    out = [head] + (lines or ["(none)"])
    if len(rows) > start + len(lines):
        out.append(f"({len(rows) - start - len(lines)} more: browser(action='network', start={start + limit}))")
    if others:
        out.append(f"({len(others)} {', '.join(sorted({e['type'].lower() for e in others}))} hidden: "
                   "browser(action='network', all=true) shows them)")
    out.append("One request in detail: browser(action='request', value=N). To find the one that brought the data and call it directly from "
               "then on: site_api(action='learn', want=['a text on the page']).")
    return "\n".join(out)


def console(rec: Recorder, level: str = "", limit: int = 50) -> str:
    """The console, oldest first, the newest `limit` entries; one level only when given (error|warning|info|debug|log)."""
    want = LEVELS.get(level.strip().lower(), level.strip().lower())
    if want and want not in KNOWN_LEVELS:
        return f"Unknown console level {level.strip()!r}. Use error, warning, info, debug or log, or leave it out for all."
    matching = [c for c in rec.console if not want or c["level"] == want]
    shown = matching[-limit:] if limit > 0 else []
    head = f"console: {len(shown)} {want + ' ' if want else ''}entries"
    if len(rec.console) > len(matching):
        head += f" ({len(rec.console) - len(matching)} other levels not shown)"
    if len(matching) > len(shown):
        head += (f" ({len(matching) - len(shown)} earlier not shown; "
                 "browser(action='console', value='error') narrows it to errors)")
    return "\n".join([head] + [f'[{c["level"]}] {c["text"]}' for c in shown])


def _timing_text(e: dict) -> str:
    t = e["timing"]
    parts = [f"{name} {v}ms" for name, v in (("dns", t.get("dns")), ("connect", t.get("connect")), ("tls", t.get("tls")),
                                             ("ttfb", t.get("ttfb")), ("total", e["total_ms"])) if v is not None]
    return f" ({', '.join(parts)})" if parts else ""


def _headers(name: str, headers: dict) -> list:
    return [f"{name}:"] + [f"  {k}: {v}" for k, v in headers.items()] if headers else []


async def answer(rec: Recorder, e: dict) -> tuple[bytes, bool] | None:
    """A request's response body and whether it is binary, unredacted; None when Chrome no longer has it (the page navigated, memory
    was needed, it was never stored)."""
    try:
        r = await rec.cdp.send("Network.getResponseBody", {"requestId": e["id"]})
    except Exception:  # noqa: BLE001 - see above
        return None
    raw = base64.b64decode(r.get("body", "")) if r.get("base64Encoded") else (r.get("body") or "").encode()
    return raw, bool(r.get("base64Encoded")) and (e["mime"].startswith(BINARY) or b"\x00" in raw[:1024])


async def posted(rec: Recorder, e: dict) -> str:
    """The body a request sent, unredacted. Chrome leaves a long one out of its report and gives it on demand."""
    raw = e["raw"]
    if raw["more"] and not raw["post"]:
        try:
            raw["post"] = (await rec.cdp.send("Network.getRequestPostData", {"requestId": e["id"]})).get("postData", "")
        except Exception:  # noqa: BLE001, S110 - gone, or a file: there is nothing to send again
            pass
    return raw["post"]


async def _body(rec: Recorder, e: dict, max_chars: int) -> str:
    if e["error"] or not e["done"] or e["status"] < 200 or e["type"] == "WebSocket" or e["next"]:
        return "response body: none (the request failed, is still loading, is a redirect, or carries no body)."
    got = await answer(rec, e)
    if got is None:
        return ("response body: Chrome no longer has it (it keeps bodies only until the page navigates or memory is "
                f"needed). Reload the page, then browser(action='network') and browser(action='request', value={e['seq']}) again.")
    raw, binary = got
    if binary:
        return f"response body: binary ({e['mime'] or 'type unknown'}, {_size(len(raw))}), not shown."
    text = raw.decode("utf-8", errors="replace")
    if "json" in e["mime"] or text.lstrip()[:1] in ("{", "["):
        try:
            text = json.dumps(redact_json(json.loads(text)), indent=2, ensure_ascii=False)
        except ValueError:
            pass
    return f"response body ({e['mime'] or 'text'}, {_size(len(raw))}):\n{_cut(redact_text(text), max_chars)}"


async def request(rec: Recorder, index: int, max_chars: int = 4000) -> str:
    """One request in detail: status, timing, headers (redacted), post data and the response body, which Chrome
    keeps only for a while."""
    e = rec.by_seq.get(index)
    if not e:
        known = f"The log holds requests {rec.requests[0]['seq']}-{rec.seq}." if rec.requests else "The log is empty."
        return f"No request {index}. {known} browser(action='network') lists them."
    lines = [f'request {index}: {e["method"]} {e["url"][:300]}']
    if e["error"]:
        lines.append(f'failed: {e["error"]}. The console usually says why: browser(action="console", value="error")')
    else:
        state = "still loading" if not e["done"] else f'{e["status"]} {e["status_text"]}'.strip()
        extra = (f", {_size(e['size'])} transferred" if e["size"] is not None else "") + _timing_text(e) + \
            (f", from {e['cache']}" if e["cache"] else "")
        lines.append(f"status: {state}{extra}")
    lines.append(f'type: {e["type"].lower()}' + (f", {e['mime']}" if e["mime"] else ""))
    if e["next"]:
        lines.append(f"redirected ({e['status']}) to request {e['next']}")
    if e["prev"]:
        lines.append(f"arrived here through the redirect of request {e['prev']}")
    lines += _headers("request headers", e["req_headers"]) + _headers("response headers", e["resp_headers"])
    if e["post"]:
        lines.append(f"post data: {e['post']}")
    lines.append(await _body(rec, e, max_chars))
    return "\n".join(lines)


# --- JavaScript -------------------------------------------------------------------------------

def _render(r: dict) -> str:
    """A CDP RemoteObject as compact text: strings as-is, JSON values compact, DOM nodes and functions by name."""
    if r.get("subtype") == "node":
        return f"<{r.get('description') or r.get('className') or 'node'}>"
    if "value" in r:
        v = r["value"]
        return redact_text(v) if isinstance(v, str) else json.dumps(redact_json(v), ensure_ascii=False, separators=(",", ":"))
    if "unserializableValue" in r:
        return r["unserializableValue"]
    return r.get("description") or r.get("type", "")


async def read_only(cdp, code: str, object_id: str | None = None, max_chars: int = 4000) -> str | None:
    """What the script returns when Chrome itself proves that it changes nothing (throwOnSideEffect stops it at the first click,
    request or change of the page); None when it would, or when that can't be told: then the person is asked."""
    code = code.strip().rstrip(";").strip()
    if re.search(r"\bawait\b", code):
        return None
    options = {"returnByValue": True, "throwOnSideEffect": True}
    for body in (f"return ({code});", code):  # an expression, else the body of a function
        try:
            r = await asyncio.wait_for(cdp.send("Runtime.callFunctionOn", {"objectId": object_id, "functionDeclaration": f"function(el) {{ {body} }}", "arguments": [{"objectId": object_id}], **options})
                                       if object_id else cdp.send("Runtime.evaluate", {"expression": f"(() => {{ {body} }})()", "timeout": EVAL_TIMEOUT * 1000, **options}), EVAL_TIMEOUT)
        except Exception:  # noqa: BLE001 - whatever it was, it is not proven
            return None
        problem = str(((r.get("exceptionDetails") or {}).get("exception") or {}).get("description", ""))
        if not problem.startswith("SyntaxError"):
            break
    return None if r.get("exceptionDetails") or r["result"].get("subtype") == "promise" else _cut(_render(r["result"]), max_chars)


async def evaluate(cdp, code: str, object_id: str | None = None, max_chars: int = 4000) -> str:
    """Run code in the page and return its value compactly. `code` is an expression (document.title, may use
    `await`) or a function body with `return` / `;`. With object_id (from DOM.resolveNode) the element is `this`
    and `el`. A script error comes back as "the script threw: ..." instead of a Python exception."""
    code, started = code.strip().rstrip(";").strip(), time.monotonic()
    is_body = bool(RETURNS.search(code))
    if object_id:  # no repl mode on an element: an expression is returned; statements without return give undefined
        wrapped = code if is_body or ";" in code else f"return ({code});"
        call = cdp.send("Runtime.callFunctionOn", {
            "objectId": object_id, "functionDeclaration": f"async function(el) {{ {wrapped} }}",
            "arguments": [{"objectId": object_id}], "returnByValue": True, "awaitPromise": True})
    else:
        single = ";" not in code and "\n" not in code  # one expression: awaited, so a returned Promise is resolved

        def evaluate_as(expression: str, repl: bool):
            return cdp.send("Runtime.evaluate", {"expression": expression, "returnByValue": True, "awaitPromise": True,
                                                 "replMode": repl, "timeout": EVAL_TIMEOUT * 1000})
        # several statements: repl mode, like the DevTools console (top-level await, the last value comes back)
        call = evaluate_as(f"(async () => {{ {code} }})()", False) if is_body else (
            evaluate_as(f"(async () => ({code}))()", False) if single else evaluate_as(code, True))
    try:
        r = await asyncio.wait_for(call, EVAL_TIMEOUT + 2)
        if not object_id and single and not is_body and "SyntaxError" in str(
                (r.get("exceptionDetails") or {}).get("exception", {}).get("description", "")):
            r = await asyncio.wait_for(evaluate_as(code, True), EVAL_TIMEOUT + 2)  # a statement, not an expression
    except Exception as ex:  # noqa: BLE001 - Chrome's own timeout surfaces as a protocol error; or the page moved on
        if time.monotonic() - started >= EVAL_TIMEOUT - 0.5:
            if isinstance(ex, TimeoutError) and object_id:  # callFunctionOn has no CDP timeout: stop the script ourselves
                await cdp.send("Runtime.terminateExecution")
            return f"the script did not finish within {EVAL_TIMEOUT} s and was stopped"
        hint = " The element may be gone: browser(action='state') gives fresh refs." if object_id else ""
        return f"the script could not run: {str(ex).splitlines()[0][:200]}.{hint}"
    if r.get("exceptionDetails"):
        d = r["exceptionDetails"]
        ex = d.get("exception") or {}
        if "terminated" in d.get("text", "").lower():
            return f"the script did not finish within {EVAL_TIMEOUT} s and was stopped"
        text = str(ex.get("description") or ex.get("value") or d.get("text") or "error")
        return "the script threw: " + redact_text(text.splitlines()[0][:300])
    return _cut(_render(r["result"]), max_chars)
