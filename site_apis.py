"""Learned site APIs: the rules that need no browser. A page fills itself by calling its site's own API; this file finds
which recorded answer held what was on the screen, turns that request into a template with parameters, picks the rows and
fields worth returning, and keeps the result as one small JSON recipe per call. site_api.py records, tests and runs them.

A request is a dict: method, origin, path (its segments), query, kind (json | form | text | ""), body, headers. A string that
is itself JSON or a query string (GraphQL variables, Algolia params) is opened, so a parameter inside it is found too.
{{name}} marks a parameter, {{$now}} and {{$now_ms}} the time of the call, {{$live}} a value that belongs to a login or a visit:
those are never written to disk, the page is asked for a fresh one."""
import copy
import html
import json
import math
import re
import time
from datetime import UTC, datetime
from urllib.parse import parse_qsl, quote, unquote, urlencode, urljoin, urlparse

import browser_devtools as bd
import profiles
import store

NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
PARAM = re.compile(r"\{\{([a-z][a-z0-9_]*)\}\}")
LIVE, NOW, NOW_MS = "{{$live}}", "{{$now}}", "{{$now_ms}}"
MAX_FIELDS, MAX_LINKS, MAX_TEXT, ROWS_READ = 12, 2, 300, 50

NOISE = re.compile(r"doubleclick|googlesyndication|googleadservices|google-analytics|googletagmanager|analytics|adnxs|adsrvr|"
                   r"amazon-adsystem|taboola|outbrain|criteo|scorecardresearch|quantserve|hotjar|mixpanel|segment\.(?:io|com)|fullstory|"
                   r"optimizely|facebook\.(?:net|com/tr)|clarity\.ms|newrelic|nr-data|sentry|branch\.io|datadog|onetrust|cookielaw|"
                   r"amplitude|posthog|bugsnag|/(?:beacon|telemetry|collect|pixel|rum|csp-report|heartbeat|cdn-cgi|intl|i18n|locales?|translations?)\b", re.I)
SECRET_NAME = re.compile(r"(?:^|[_-])(?:sid|sig|signature|nonce|key|hmac)$|bogus|mstoken|fingerprint", re.I)
LOGIN_NAME = re.compile(r"password|passwd|^pwd$|^pass$|passphrase|^otp|cvv", re.I)
VOLATILE_HEADER = re.compile(r"^(?:cookie|origin|referer|user-agent|host|connection|content-length|accept-encoding|te|priority|baggage|"
                             r"traceparent|tracestate|newrelic|sentry-trace|if-none-match|if-modified-since|dnt|pragma|cache-control)$|"
                             r"^(?:sec-|proxy-|:|x-datadog|x-b3-)|request-?id$|trace-?id$|correlation-?id$", re.I)
BUILD_HEADER = re.compile(r"version|build|release|revision|commit", re.I)  # which program the page runs: the same for everybody
PAGE_NAME = re.compile(r"^(?:p|pg|pn|page|pages|page_?(?:no|num|number|index)|current_?page)$", re.I)
OFFSET_NAME = re.compile(r"^(?:offset|start|skip|from|first_?result|start_?index)$", re.I)
SIZE_NAME = re.compile(r"^(?:limit|count|size|rows|per_?page|page_?size|hits_?per_?page|results_?per_?page|first|num|take)$", re.I)
CURSOR_NAME = re.compile(r"cursor|^after$|page_?token|continuation|next_?token|scroll_?id", re.I)
LINK_NAME = re.compile(r"ur[li]|link|href|path", re.I)
PICTURE = re.compile(r"\.(?:jpe?g|png|gif|webp|avif|svg|ico)(?:$|\?)|image|thumb|avatar|icon|logo", re.I)
ECHO = re.compile(r"highlight|snippetresult|matched_?words|match_?level", re.I)  # a search engine's marked-up copies of the text
USEFUL_FIELD = re.compile(r"^(?:id|sku|slug|title|name|headline|price|amount|currency|rating|score|points|author|"
                          r"company|brand|location|city|date|description|summary|text)$|(?:date|time|_at|At)$")

WRITES = re.compile(r"\b(?:add|create|delete|remove|update|edit|save|send|post|submit|publish|pay|buy|order|checkout|purchase|book|apply|"
                    r"follow|unfollow|like|unlike|vote|subscribe|unsubscribe|upload|login|logout|signin|signout|signup|register|cancel|"
                    r"confirm|set|mark|share|invite|report|block|mute|accept|reject|transfer|withdraw)\b", re.I)
READS = re.compile(r"\b(?:search|query|queries|list|listing|listings|get|fetch|find|filter|browse|suggest|suggestions|autocomplete|feed|"
                   r"results|lookup|read|load|view|recommend|recommendations|explore|discover|details?|timeline|catalog|products|items|jobs)\b", re.I)


class SiteApiError(Exception):
    """A message written for the agent: what went wrong and what to call next."""


# --- JSON ------------------------------------------------------------------------------------

def norm(text) -> str:
    return " ".join(html.unescape(str(text)).split()).casefold()


def untagged(value):
    """A value written as HTML ("$<span>1,900</span>") as a page shows it: without tags, with a space where a block ends."""
    if not isinstance(value, str) or not re.search(r"</?[a-z][^>]*>", value, re.I):
        return value
    return re.sub(r"<[^>]+>", "", re.sub(r"</?(?:p|div|br|li|ul|td|tr|h[1-6])\b[^>]*>", " ", value, flags=re.I))


def leaves(value, path=()):
    """(path, value) of every plain value inside parsed JSON."""
    if isinstance(value, dict):
        for key, held in value.items():
            yield from leaves(held, (*path, key))
    elif isinstance(value, list):
        for i, held in enumerate(value):
            yield from leaves(held, (*path, i))
    else:
        yield path, value


def get(value, path):
    """What `path` leads to, or None. "*" goes through every member and joins what it finds into one list; "Event:*" through those
    of an object whose key starts so."""
    for i, step in enumerate(path):
        if str(step).endswith("*"):
            members = value if isinstance(value, list) and step == "*" else []
            if isinstance(value, dict):
                members = [held for key, held in value.items() if key.startswith(step[:-1])]
            rest = path[i + 1:]
            if not rest:
                return members
            joined = []
            for found in (get(m, rest) for m in members):
                joined += found if isinstance(found, list) else [] if found is None else [found]
            return joined
        if isinstance(value, dict):
            value = value.get(step)
        elif isinstance(value, list) and str(step).isdigit() and int(step) < len(value):
            value = value[int(step)]
        else:
            return None
    return value


def put(value, path, new) -> None:
    """Set what `path` leads to; objects missing on the way are made."""
    for step in path[:-1]:
        if isinstance(value, dict):
            if not isinstance(value.get(step), dict | list):
                value[step] = {}
            value = value[step]
        elif isinstance(value, list) and isinstance(step, int) and step < len(value) and isinstance(value[step], dict | list):
            value = value[step]
        else:
            return
    if isinstance(value, dict) or (isinstance(value, list) and isinstance(path[-1], int) and path[-1] < len(value)):
        value[path[-1]] = new


def dotted(path) -> str:
    return ".".join(str(step).replace(".", "\\.") for step in path) or "(the whole answer)"


def undotted(text: str) -> list:
    return [s.replace("\\.", ".") for s in re.split(r"(?<!\\)\.", text.strip())] if text.strip() else []


def parse_answer(text: str):
    """The JSON of an answer, or None: plain, behind an anti-hijacking prefix, one value a line, or server-sent events."""
    text = re.sub(r"^\s*(?:\)\]\}'?,?|for\s*\(;;\);|while\s*\(1\);|/\*-secure-)\s*", "", text or "").lstrip("﻿ \r\n\t")
    if text[:1] in ("{", "["):
        try:
            return json.loads(text)
        except ValueError:
            pass
    events = re.findall(r"^data:\s*([{\[].*)$", text, re.M) or ([] if text[:1] != "{" else text.splitlines())
    values = []
    for line in events:
        try:
            values.append(json.loads(line))
        except ValueError:
            return None
    return values or None


_SCRIPT = re.compile(r"<script\b([^>]*)>(.*?)</script>", re.S | re.I)
_STATE = re.compile(r"(?:window|self|globalThis)(?:\.|\[[\"'])([\w$]+)(?:[\"']\])?\s*=\s*(?:JSON\.parse\((?=\")|(?=[{\[]))")


def embedded(page: str) -> list[tuple[str, object]]:
    """The data a page carries in its own HTML, as (where, JSON): __NEXT_DATA__ and other JSON scripts, ld+json, window.X = {...},
    a component's data-props="{...}", and the data Next.js streams through self.__next_f."""
    found, flight, unnamed = [], [], 0
    for attributes, code in _SCRIPT.findall(page or ""):
        if "json" in attributes.lower():
            data = parse_answer(html.unescape(code) if "&quot;" in code else code)
            if isinstance(data, dict | list):
                name = re.search(r"\bid=[\"']?([\w-]+)", attributes)
                unnamed += not name
                found.append((f"#{name[1]}" if name else f"{'ld+json' if 'ld+json' in attributes else 'json'} {unnamed}", data))
            continue
        flight += re.findall(r"self\.__next_f\.push\(\[1,\s*(\"(?:[^\"\\]|\\.)*\")\]\)", code)
        for m in _STATE.finditer(code):
            try:
                value, _ = json.JSONDecoder().raw_decode(code, m.end())
                value = json.loads(value) if isinstance(value, str) else value
            except ValueError:
                continue
            if isinstance(value, dict | list) and value:
                found.append((f"window.{m[1]}", value))
    for name, text in re.findall(r"\s([\w:-]+)=\"((?:\{|\[)&quot;[^\"]{100,})\"", page or ""):  # a component's data: data-props, data-page
        data = parse_answer(html.unescape(text))
        if data:
            found.append((name, data))
    for m in re.finditer(r"^([0-9a-f]+):([\[{].*)$", "".join(json.loads(f) for f in flight), re.M):
        try:
            found.append((f"next_f {m[1]}", json.loads(m[2])))
        except ValueError:
            continue
    return found


# --- what the page showed --------------------------------------------------------------------

class Screen:
    """The text a page showed, to tell which values of an answer the reader saw."""

    def __init__(self, text: str, wants: list[str] | None = None):
        self.lines = {norm(line) for line in text.splitlines() if line.strip()}
        self.blob = norm(text)
        self.numbers = {re.sub(r"[,\s]", "", n) for n in re.findall(r"\d[\d,]*(?:\.\d+)?", self.blob)}
        self.wants = [norm(w) for w in wants or [] if w.strip()]

    def shows(self, value) -> bool:
        if isinstance(value, bool) or value is None:
            return False
        if isinstance(value, int | float):
            return len(str(value)) >= 3 and (str(value) in self.numbers or f"{value:g}" in self.numbers)
        text = norm(untagged(value))
        return len(text) >= 3 and (text in self.lines or (len(text) >= 6 and text in self.blob))

    def wanted(self, value) -> set[str]:
        """Which of the wanted texts this value is or holds."""
        if isinstance(value, bool) or value is None:
            return set()
        text = norm(untagged(value))
        if re.match(r"https?://|/[\w-]+/", text) and not any(re.match(r"https?://|/", w) for w in self.wants):
            return set()  # an address repeats the words of its page; the text itself is another field
        digits = re.sub(r"[^\d.]", "", text).strip(".")
        return {w for w in self.wants if w in text or (len(text) >= 8 and text in w)
                or (digits and isinstance(value, int | float) and digits == re.sub(r"[^\d.]", "", w).strip("."))}


def _rows_in(value, path=()):
    """(path, rows) of every list of records, at any depth. Alike records inside alike records are joined with "*"."""
    if isinstance(value, dict):
        records = [v for v in value.values() if isinstance(v, dict) and v]
        if len(records) >= 3 and len(records) == len(value) and len(set.intersection(*(set(r) for r in records))) >= 2:
            yield (*path, "*"), records
            return
        kinds: dict[str, list] = {}  # an Apollo cache: {"Event:12": {...}, "Event:13": {...}, "Group:7": {...}}
        for key, held in value.items():
            if isinstance(held, dict) and held and (kind := re.match(r"\w+:(?=.)", key)):
                kinds.setdefault(kind[0], []).append(held)
        for kind, held in kinds.items():
            if len(held) >= 3:
                yield (*path, f"{kind}*"), held
        for key, held in value.items():
            yield from _rows_in(held, (*path, key))
    elif isinstance(value, list):
        records = [v for v in value if isinstance(v, dict | list) and v]
        if records and len(records) >= 0.6 * len(value):
            yield path, value
        if records and all(isinstance(r, dict) for r in records):
            joined: dict[tuple, list] = {}
            for record in records[:ROWS_READ]:
                for inner, rows in _rows_in(record):
                    joined.setdefault(inner, []).extend(rows)
            for inner, rows in joined.items():
                yield (*path, "*", *inner), rows
        else:
            for i, held in enumerate(value[:40]):
                yield from _rows_in(held, (*path, i))


def row_leaves(row, path=()) -> dict[tuple, object]:
    """The plain values of one record by path; a list of plain values is one value, a list of records gives its first."""
    if isinstance(row, dict):
        out = {}
        for key, held in row.items():
            out |= row_leaves(held, (*path, key)) if len(path) < 7 else {}
        return out
    if isinstance(row, list) and path:
        if row and all(not isinstance(v, dict | list) for v in row) and any(isinstance(v, str) for v in row) and len(row) <= 12:
            return {path: ", ".join(str(v) for v in row if v is not None)}
        if row and all(isinstance(v, dict) for v in row):
            return row_leaves(row[0], (*path, 0))
    if isinstance(row, list):
        out = {}
        for i, held in enumerate(row[:60]):
            out |= row_leaves(held, (*path, i)) if len(path) < 7 else {}
        return out
    return {path: row}


def lists(data, screen: Screen) -> list[tuple[tuple[int, float], list, list]]:
    """((wanted texts found in one row, how much of the rows the page showed), path, rows) of the lists the page showed, best first."""
    out = []
    for path, rows in _rows_in(data):
        together, shown, seen_in = 0, 0, 0
        for row in rows[:ROWS_READ]:
            values = list(row_leaves(row).values()) if isinstance(row, dict | list) else [row]
            seen = len({norm(v) for v in values if screen.shows(v)})
            shown, seen_in = shown + (seen > 0), seen_in + min(seen, 4)
            if screen.wants:
                together = max(together, len(set().union(*(screen.wanted(v) for v in values))))
        if together or shown:
            out.append(((together, float(seen_in)), list(path), rows))
    return sorted(out, key=lambda x: (x[0], len(x[2])), reverse=True)


def pick_rows(data, screen: Screen) -> tuple[list, list, int]:
    """(path, rows, wanted texts found in one row): the list whose records the page showed; the whole answer as one record when
    no list was."""
    whole = set().union(*(screen.wanted(v) for _, v in leaves(data))) if screen.wants else set()
    found = lists(data, screen)
    if not found or found[0][0][0] < len(whole):
        return [], [data], len(whole)
    return found[0][1], found[0][2], found[0][0][0]


def _is_link(path, value) -> bool:
    """A web address or a path on the site, but not a picture's."""
    return (isinstance(value, str) and bool(re.match(r"https?://|/[\w-]", value)) and " " not in value
            and bool(LINK_NAME.search(dotted(path))) and not PICTURE.search(f"{dotted(path)} {value}"))


def pick_fields(rows: list, screen: Screen) -> dict[str, list]:
    """The fields worth returning: those the page showed or that were asked for, then ids, links, dates and the like."""
    sample = [row_leaves(r) for r in rows[:ROWS_READ] if isinstance(r, dict | list)]
    count: dict[tuple, dict] = {}
    for row in sample:
        for path, value in row.items():
            if value in (None, "", False, True) or bd._secret(str(path[-1])) or len(str(value)) > 20_000 or ECHO.search(dotted(path)):
                continue
            c = count.setdefault(path, {"filled": 0, "shown": 0, "wanted": 0, "values": set()})
            c["filled"], c["shown"] = c["filled"] + 1, c["shown"] + screen.shows(value)
            c["wanted"] += bool(screen.wanted(value))
            c["values"].add(norm(_text(value))[:200])
    ranked = []
    for at, (path, c) in enumerate(count.items()):
        last = next((str(s) for s in reversed(path) if isinstance(s, str)), "")
        shown = c["shown"] >= max(1, 0.3 * c["filled"]) and (len(c["values"]) > 1 or len(sample) == 1)
        useful = bool(USEFUL_FIELD.search(last) or _is_link(path, next(iter(c["values"])))) and c["filled"] >= 0.5 * len(sample) and len(path) <= (2 if last == "id" else 4)
        if c["wanted"] or shown or useful:
            ranked.append((-bool(c["wanted"]), -shown, -useful, len(path), at, path, c["values"]))
    chosen: dict[str, list] = {}
    taken: list[set] = []
    links = 0
    for *_, path, values in sorted(ranked, key=lambda r: r[:5]):
        if any(values == t for t in taken) and len(sample) > 1:
            continue  # the same value again under another name
        if _is_link(path, next(iter(values))):
            links += 1
            if links > MAX_LINKS:
                continue
        named = [str(s) for s in path if isinstance(s, str)] or [f"value_{'_'.join(map(str, path))}"]
        name = next((n for k in range(1, len(named) + 1) if (n := "_".join(named[-k:])) not in chosen), dotted(path))
        chosen[name] = list(path)
        taken.append(values)
        if len(chosen) == MAX_FIELDS:
            break
    return chosen


def judge(data, screen: Screen, url: str, site: str, sends_ask: bool) -> tuple[float, list[str]]:
    """How likely an answer is the one behind the page, with the reasons an agent can check."""
    values = [v for _, v in leaves(data)][:40_000]
    seen = len({norm(v) for v in values if screen.shows(v)})
    found = set().union(*(screen.wanted(v) for v in values)) if screen.wants else set()
    path, rows, together = pick_rows(data, screen)
    score, why = 3 * math.log1p(seen), [f"{seen} of its values were on the page"]
    if screen.wants:
        score += 12 * len(found) / len(screen.wants) + 4 * (together == len(screen.wants)) - 10 * (not found)
        why.insert(0, f"holds {len(found)} of the {len(screen.wants)} wanted texts" + (", together in one row" if together > 1 else ""))
    if path and len(rows) >= 3:
        score += 2
        why.append(f"{len(rows)} rows at {dotted(path)}")
    if sends_ask:
        score += 3
        why.append("the request sends what the page was asked")
    if same_site(url, site):
        score += 1
    return score, why


def same_site(url: str, other: str) -> bool:
    def base(u):
        parts = (urlparse(u).hostname or u).lower().split(".")
        return ".".join(parts[-3:] if len(parts) > 2 and len(parts[-2]) <= 3 and len(parts[-1]) == 2 else parts[-2:])
    return base(url) == base(other)


# --- requests as templates -------------------------------------------------------------------

_FORM_LIKE = re.compile(r"[\w.\[\]%-]+=[^&\s]*(?:&[\w.\[\]%-]+=[^&\s]*)+")


def _opened(text):
    """A string that is JSON or a query string, as {"$json": ...} or {"$form": {...}}; anything else unchanged."""
    if isinstance(text, str) and len(text) > 1 and text.strip()[:1] in ("{", "["):
        try:
            return {"$json": json.loads(text)}
        except ValueError:
            return text
    return {"$form": _pairs(text)} if isinstance(text, str) and _FORM_LIKE.fullmatch(text) else text


def _open_all(value):
    if isinstance(value, dict):
        return {k: _open_all(v) for k, v in value.items()}
    return [_open_all(v) for v in value] if isinstance(value, list) else _opened(value)


def _closed(value):
    if isinstance(value, dict):
        if set(value) == {"$json"}:
            return json.dumps(_closed(value["$json"]), separators=(",", ":"), ensure_ascii=False)
        if set(value) == {"$form"}:
            return urlencode(_closed(value["$form"]), doseq=True, quote_via=quote)
        return {k: _closed(v) for k, v in value.items()}
    return [_closed(v) for v in value] if isinstance(value, list) else value


def _pairs(text: str) -> dict:
    out: dict = {}
    for name, value in parse_qsl(text, keep_blank_values=True):
        value = _opened(value)
        out[name] = value if name not in out else [*(out[name] if isinstance(out[name], list) else [out[name]]), value]
    return out


def template(method: str, url: str, headers: dict | None = None, post: str = "") -> dict:
    """A recorded request taken apart. Headers the browser writes itself are left out."""
    parts = urlparse(url)
    t = {"method": method.upper(), "origin": f"{parts.scheme}://{parts.netloc}", "path": [unquote(s) for s in parts.path.split("/")[1:]],
         "query": _pairs(parts.query), "kind": "", "body": None,
         "headers": {k.lower(): v for k, v in (headers or {}).items() if not VOLATILE_HEADER.search(k)}}
    if post:
        data = _open_all(parse_answer(post)) if post.lstrip()[:1] in ("{", "[") else None
        if data is not None:
            t.update(kind="json", body=data)
        elif "form-urlencoded" in str(t["headers"].get("content-type", "")) or _FORM_LIKE.fullmatch(post.strip()):
            t.update(kind="form", body=_pairs(post.strip()))
        else:
            t.update(kind="text", body=post)
    return t


def url_of(t: dict) -> str:
    query = urlencode(_closed(t["query"]), doseq=True, quote_via=quote)
    return t["origin"] + "/" + "/".join(quote(str(s), safe="!$&'()*+,;=:@~") for s in t["path"]) + (f"?{query}" if query else "")


def body_of(t: dict) -> str | None:
    if t["kind"] == "json":
        return json.dumps(_closed(t["body"]), separators=(",", ":"), ensure_ascii=False)
    return urlencode(_closed(t["body"]), doseq=True, quote_via=quote) if t["kind"] == "form" else t["body"]


def slots(t: dict):
    """(path, value) of everything a request sends that may change from call to call."""
    for part in ("path", "query", "body"):
        yield from leaves(t[part], (part,))


def slot_name(at) -> str:
    return next((str(s) for s in reversed(at[1:]) if isinstance(s, str) and not s.startswith("$")), "")


def _slug(text: str) -> str:
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", text)
    text = re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")[:40]
    return text if text[:1].isalpha() else f"p_{text}".rstrip("_") or "value"


def _opaque(text) -> bool:
    """An id or token no person would type: a long run of mixed letters and digits."""
    return isinstance(text, str) and bool(re.fullmatch(r"[\w+/=.~-]{16,}", text) and re.search(r"\d", text) and re.search(r"[A-Za-z]", text))


def is_secret(name: str, value) -> bool:
    if not isinstance(value, str) or len(value) < 8 or CURSOR_NAME.search(name) or value.startswith("{{"):
        return False
    return bool(bd._secret(name) or SECRET_NAME.search(name) or bd.JWT.search(value) or bd.BEARER.search(value))


def operation(t: dict) -> str:
    """The GraphQL operation a request runs, "" when it isn't GraphQL. One address serves them all, so this tells them apart."""
    body = t["body"] if isinstance(t["body"], dict) else {}
    for source in (body, t["query"]):
        for key in ("operationName", "fb_api_req_friendly_name", "opname", "queryName"):
            if isinstance(source.get(key), str) and source[key]:
                return source[key]
        text = source.get("query")
        if isinstance(text, str) and (m := re.match(r"\s*(?:query|mutation|subscription)\s+(\w+)", text)):
            return m[1]
    return ""


def label(t: dict) -> str:
    return f"{t['method']} {urlparse(t['origin']).netloc}/{'/'.join(map(str, t['path']))}"[:120] + (f" {operation(t)}" if operation(t) else "")


def _same_host(a: str, b: str) -> bool:
    """One service: the same host, one with another number (api2.), or a mirror (abc123xyz-1.algolianet.com, abc123xyz-dsn.algolia.net)."""
    first, second = (urlparse(o).hostname or "" for o in (a, b))
    stems = first.split(".")[0].rsplit("-", 1)[0], second.split(".")[0].rsplit("-", 1)[0]
    return re.sub(r"\d+", "0", first) == re.sub(r"\d+", "0", second) or (stems[0] == stems[1] and len(stems[0]) >= 8 and bool(re.search(r"\d", stems[0])))


def same_call(a: dict, b: dict) -> bool:
    """Whether two requests are the same call with other values. A parameter, a number or an opaque id (a build's or a query's
    hash) in the path may differ."""
    if (a["method"], operation(a), len(a["path"])) != (b["method"], operation(b), len(b["path"])) or not _same_host(a["origin"], b["origin"]):
        return False
    return all(x == y or "{{" in f"{x}{y}" or (str(x).isdigit() and str(y).isdigit()) or (_opaque(x) and _opaque(y))
               for x, y in zip(a["path"], b["path"]))


def effect(t: dict) -> str:
    """"read", "write" or "unclear". A read may be sent again; a write never is; an unclear one is left for the page itself to send."""
    if any(LOGIN_NAME.search(slot_name(at)) and v for at, v in slots(t)):
        return "write"
    body = t["body"] if isinstance(t["body"], dict) else {}
    document = next((s["query"] for s in (body, t["query"]) if isinstance(s.get("query"), str) and "{" in s["query"]), "")
    if re.search(r"(?:^|\})\s*mutation\b", document):
        return "write"
    if re.match(r"\s*(?:query\b|\{)", document):
        return "read"

    def words(text):
        return re.sub(r"[^a-z]+", " ", re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", str(text)).lower())
    name = words(operation(t) or " ".join(str(s) for s in t["path"][-2:]))
    if t["method"] in ("GET", "HEAD"):
        first = words(operation(t) or t["path"][-1]).split()[:1]
        return "write" if first and re.fullmatch(WRITES, first[0]) and first[0] not in ("order", "book", "post", "like", "report", "share", "set", "mark") else "read"
    if t["method"] != "POST" or WRITES.search(name):
        return "write" if t["method"] != "POST" or not READS.search(name) else "unclear"
    return "read" if READS.search(name) else "unclear"


# --- parameters ------------------------------------------------------------------------------

def paging_of(name: str, value) -> str:
    """"page", "offset", "size" or "cursor" when a slot turns the pages of a list, else ""."""
    number = isinstance(value, int) or (isinstance(value, str) and value.isdigit())
    if number and not isinstance(value, bool):
        return next((kind for kind, names in (("page", PAGE_NAME), ("offset", OFFSET_NAME), ("size", SIZE_NAME)) if names.search(name)), "")
    return "cursor" if CURSOR_NAME.search(name) and (value is None or isinstance(value, str)) else ""


def parametrise(t: dict, values: dict[str, str]) -> tuple[dict, set[str]]:
    """The request with each value in `values` ({value: name}) replaced by {{name}}, whole or inside a longer text; and the names
    that were found."""
    t, used = copy.deepcopy(t), set()
    for at, held in list(slots(t)):
        if held is None or isinstance(held, bool) or "{{" in str(held):
            continue
        for value, name in sorted(values.items(), key=lambda p: -len(p[0])):
            mark = "{{" + name + "}}"
            if norm(held) == norm(value):
                put(t[at[0]], at[1:], mark)
            elif isinstance(held, str) and len(value) >= 3 and at[0] != "path" and "{" not in held:  # not inside a GraphQL document
                new = re.sub(rf"(?<!\w){re.escape(value)}(?!\w)", lambda _, mark=mark: mark, held, flags=re.I)
                if new == held:
                    continue
                put(t[at[0]], at[1:], new)
            else:
                continue
            used.add(name)
            break
    return t, used


def _next_in(answer) -> list | None:
    """Where an answer keeps the cursor of the page after it: endCursor, next_page_token... and not one of a single row's."""
    paths = [path for path, value in leaves(answer) if isinstance(value, str) and value and not any(isinstance(s, int) for s in path)
             and re.fullmatch(r"(?:end|next)_?cursor|next_?(?:page_?)?token|continuation(?:_?token)?|scroll_?id|cursor|after", str(path[-1]), re.I)]
    return list(min(paths, key=lambda p: (not re.match(r"end|next", str(p[-1]), re.I), len(p)))) if paths else None


def suggest(t: dict, page_url: str, typed: list[str], earlier: list[tuple[dict, object]], answer=None) -> dict[str, dict]:
    """Parameters a request most likely has, {name: {"at", "example", "paging"?, "next"?}}: values the page's address or the agent
    put there, the ones that turn pages, and what changed since the page sent the same call before (`earlier`: those requests,
    each with its answer, newest last; `answer`: this request's own)."""
    page = template("GET", page_url)
    asked = {norm(v): slot_name(at) for at, v in slots(page) if at[0] == "query" and v and not str(at[1]).startswith("utm_")}
    asked |= {norm(v): "" for v in typed if len(v) >= 2}
    ids = {norm(s) for s in page["path"] if s.isdigit() or _opaque(s)}
    last = norm(next((s for s in reversed(page["path"]) if s), "")).replace("-", " ")  # /photos/red-lamp may ask for q=red lamp
    out: dict[str, dict] = {}

    def add(name, at, value, **more):
        name = _slug(name or slot_name(at) or "value")
        while name in out:
            name = f"{name}_2" if not name[-1].isdigit() else name[:-1] + str(int(name[-1]) + 1)
        out[name] = {"at": list(at), "example": value, **more}

    before = {tuple(at): v for at, v in slots(earlier[-1][0])} if earlier else {}
    old_answer = {str(v): list(path) for path, v in leaves(earlier[-1][1]) if isinstance(v, str) and len(v) >= 4} if earlier else {}
    for at, value in slots(t):
        name = slot_name(at)
        if isinstance(value, bool) or (at[0] == "path" and not (norm(value) in ids or (before and before.get(tuple(at)) != value))):
            continue
        paging = paging_of(name, value)
        moved = bool(before) and before.get(tuple(at)) != value
        if moved and isinstance(value, str) and value in old_answer:
            add(name, at, value, paging="cursor", next=old_answer[value])
        elif paging:
            add(name, at, value, paging=paging, **({"next": after} if paging == "cursor" and (after := _next_in(answer)) else {}))
        elif is_secret(name, value) or value in (None, "") or _clock(value):
            continue
        elif norm(value) in asked:
            add(asked[norm(value)], at, value)
        elif at[0] != "path" and len(last) >= 3 and norm(value).replace("-", " ") == last:
            add(name, at, value)
        elif norm(value) in ids or (moved and not _opaque(value) and len(str(value)) <= 200):
            add(t["path"][at[1] - 1].rstrip("s") + "_id" if at[0] == "path" and at[1] else name, at, value)
    return out


def _clock(value) -> str:
    """{{$now}} or {{$now_ms}} when a value is the time it was sent (within a day), else ""."""
    if isinstance(value, bool) or not str(value).isdigit():
        return ""
    now = time.time()
    return NOW if abs(int(value) - now) < 86400 else NOW_MS if abs(int(value) / 1000 - now) < 86400 else ""


def prepare(t: dict) -> tuple[dict, list[str]]:
    """The request as it may be written to disk: secrets become {{$live}}, clocks {{$now}}. Also returns which slots are live."""
    t, live = copy.deepcopy(t), []
    for at, value in list(slots(t)):
        mark = LIVE if is_secret(slot_name(at), value) else _clock(value)
        if mark:
            put(t[at[0]], at[1:], mark)
        if mark == LIVE:
            live.append(dotted(at))
    for name, value in t["headers"].items():
        if (bd.SECRET_HEADER.search(name) and name not in bd.PLAIN_HEADERS) or bd.JWT.search(value) or (_opaque(value) and not BUILD_HEADER.search(name)):
            t["headers"][name] = LIVE
            live.append(f"header {name}")
    return t, live


def fill(t: dict, params: dict, args: dict, live: dict | None = None) -> dict:
    """The request to send: each {{param}} replaced by its argument, clocks by now. With `live` (the page's own latest request of
    this call) everything but the parameters is taken from it, so tokens, hashes and headers are today's."""
    out = copy.deepcopy(live or t)
    for at, value in list(slots(t)):
        if not isinstance(value, str) or "{{" not in value:
            continue
        if value == LIVE:
            if not live:
                raise SiteApiError(f"{slot_name(at)} belongs to a login or a visit: only the page can send it")
            continue
        if value in (NOW, NOW_MS):
            new = int(time.time() * (1000 if value == NOW_MS else 1))
            put(out[at[0]], at[1:], new if t["kind"] == "json" and at[0] == "body" else str(new))
            continue
        whole = PARAM.fullmatch(value)
        if whole and args.get(whole[1]) is None:  # not given and without an example: sent as the page sends its first page
            put(out[at[0]], at[1:], None if at[0] == "body" or "$json" in at else "")
            continue
        new = PARAM.sub(lambda m: str(args.get(m[1], "")), value)
        if whole and params.get(whole[1], {}).get("number"):
            try:
                new = int(new)
            except ValueError:
                raise SiteApiError(f"{whole[1]} is a number, got {new[:40]!r}") from None
        put(out[at[0]], at[1:], new)
    if not live and LIVE in out["headers"].values():
        raise SiteApiError("a header belongs to a login or a visit: only the page can send it")
    out["query"] = {k: v for k, v in out["query"].items() if v != "" or t["query"].get(k) == ""}
    return out


# --- answers ---------------------------------------------------------------------------------

def _text(value):
    if not isinstance(value, str):
        return value
    value = " ".join(html.unescape(untagged(value)).split())
    return value if len(value) <= MAX_TEXT else value[:MAX_TEXT] + "…"


def shape_rows(data, rows_at: list, fields: dict[str, list], page: str) -> list[dict] | None:
    """The answer's records with only the chosen fields; None when the list is no longer where it was."""
    rows = get(data, rows_at) if rows_at else [data]
    if not isinstance(rows, list | dict):
        return None
    out = []
    for row in rows.values() if isinstance(rows, dict) else rows:
        if not isinstance(row, dict | list):
            continue
        flat, one = {dotted(at): value for at, value in row_leaves(row).items()}, {}
        for name, path in fields.items():
            value = flat.get(dotted(path))
            if value not in (None, ""):
                one[name] = urljoin(page, value) if _is_link(path, value) else _text(value)
        if one:
            out.append(one)
    return out


def shape_of(rows: list[dict]) -> dict:
    """What is kept of a good answer to notice a broken one later: how many rows, how often each field is filled. No values."""
    names = {n for r in rows for n in r}
    return {"rows": len(rows), "filled": {n: round(sum(n in r for r in rows) / len(rows), 2) for n in sorted(names)}}


def broken(before: dict, rows: list[dict] | None) -> str:
    """Why an answer shows that the site changed, "" when it looks as it did. Few or no rows are an answer, not a fault."""
    if rows is None:
        return "the list is no longer where it was in the answer"
    if len(rows) < 3:
        return ""
    now = shape_of(rows)["filled"]
    usual = [n for n, share in before.get("filled", {}).items() if share >= 0.5]
    gone = [n for n in usual if not now.get(n)]
    return f"{', '.join(gone)} came back empty in every row" if len(gone) * 2 >= max(2, len(usual)) else ""


def overlap(a: list[dict], b: list[dict]) -> float:
    """How much of `a` is also in `b` (0-1), by their values."""
    def values(rows):
        return {norm(v) for r in rows for v in r.values() if len(str(v)) >= 3}
    mine = values(a)
    return len(mine & values(b)) / len(mine) if mine else 0.0


# --- the saved recipes -----------------------------------------------------------------------

def _folder():
    return profiles.state_dir() / "site-apis"


def site_of(url: str) -> str:
    return (urlparse(url).hostname or "").lower().removeprefix("www.")


def saved(site: str = "") -> list[dict]:
    found = [store.load_json(p) for p in sorted(_folder().glob("*/*.json")) if not site or p.parent.name == site]
    return [{**r, "fields": dict(r["fields"])} for r in found if r.get("name")]


def find(name: str) -> dict:
    """The recipe called `site/name`, or just `name` when only one site has it."""
    name = name.strip().lower()
    hits = [r for r in saved() if r["name"] == name or r["name"].split("/", 1)[1] == name]
    if len(hits) == 1:
        return hits[0]
    known = ", ".join(r["name"] for r in (hits or saved())) or "none yet: site_api(action='learn', url=PAGE) starts one"
    raise SiteApiError(f"{'several saved APIs are' if hits else 'no saved API is'} called {name[:60]!r}. Saved: {known}")


def full_name(name: str, page: str) -> str:
    name = name.strip().lower().rsplit("/", 1)[-1]
    if not NAME.fullmatch(name):
        raise SiteApiError(f"a name is lowercase letters, digits, - or _ (got {name[:40]!r}), e.g. search")
    return f"{site_of(page)}/{name}"


def _file(name: str):
    site, short = name.split("/", 1)
    if not re.fullmatch(r"[a-z0-9.-]+", site) or not NAME.fullmatch(short) or site.startswith("."):
        raise SiteApiError(f"not a saved API's name: {name[:80]!r}")
    return _folder() / site / f"{short}.json"


def write(recipe: dict) -> None:
    # the store sorts an object's keys; the order of the fields is the order they are shown in
    store.save_json(_file(recipe["name"]), {**recipe, "fields": list(recipe["fields"].items())}, private=True)


def remove(name: str) -> None:
    _file(name).unlink(missing_ok=True)


def today() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d")


def usage(recipe: dict) -> str:
    """The call an agent makes, with the arguments it can give."""
    args = {n: p["example"] for n, p in recipe["params"].items() if p.get("paging") not in ("size", "cursor") and p["example"] not in (None, "")}
    return f"site_api(action='call', name='{recipe['name']}', args={json.dumps(args, ensure_ascii=False)})"


def line(recipe: dict) -> str:
    state = f"failing since {recipe['failing']}" if recipe.get("failing") else f"worked {recipe['worked']}"
    return f"{recipe['name']}: {recipe.get('about') or ', '.join(recipe['fields'])} [{state}]\n  {usage(recipe)}"
