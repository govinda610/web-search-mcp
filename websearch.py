"""The web_search pipeline: which providers to ask, calling them within quota and health, merging and
de-duplicating their results, an optional LLM answer, and reading the top pages for depth=advanced.
server.py registers the tools; this module does the work."""
import asyncio
import json
import os
import re
from contextvars import ContextVar
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlparse

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError

import chrome
import fetch
import health
import llm
import providers
import quota
import rerank
import social
import sources

CONFIG = json.loads((Path(__file__).with_name("config.json")).read_text())
ENV = {k: os.environ.get(k, "") for k in ["SEARXNG_URL", "TAVILY_API_KEY", "EXA_API_KEY", "FIRECRAWL_API_KEY",
                                          "JINA_API_KEY"]}
TIMEOUT = CONFIG.get("request_timeout_seconds", 15)
TRACKING_PARAMS = re.compile(r"^(utm_\w+|fbclid|gclid|dclid|msclkid|mc_[ce]id|ref|ref_src|igshid|si|spm)$")


def _available_search_providers() -> list[dict]:
    """Enabled providers with quota left, in configured priority order, that we have adapters for."""
    out = []
    for p in CONFIG["search_providers"]:
        if not p["enabled"] or p["name"] not in providers.REGISTRY:
            continue
        if quota.remaining(p["name"], p["monthly_limit"]) == 0:
            continue
        out.append(p)
    healthy = [p for p in out if not health.skipped(p["name"])]  # a dead provider is skipped for a while
    return healthy or out  # every one failing: still try them, rather than report nothing available


async def _search_one(name: str, query: str, n: int, opts=None) -> list[dict]:
    """Call one provider and count the call against its quota (paid APIs bill even for 0 hits)."""
    fn = providers.REGISTRY[name]
    try:
        results = await fn(query, n, ENV, TIMEOUT, opts=opts)
    except Exception as e:  # noqa: BLE001 - any provider failure falls through
        health.record(name, False)
        raise providers.ProviderError(f"{name}: {str(e) or repr(e)}") from e  # timeouts have an empty str()
    health.record(name, True)
    quota.record(name)
    sink = _extras_sink.get()
    if sink is not None:
        for key, values in getattr(results, "extras", {}).items():
            sink.setdefault(key, []).extend(v for v in values if v not in sink.get(key, []))
    return results


# web_search collects SearXNG's related searches, corrections and direct answers here, per request.
_extras_sink: ContextVar[dict | None] = ContextVar("extras_sink", default=None)

_RECENCY_DAYS = {"day": 1, "week": 7, "month": 31, "year": 366}
_RECENCY_PROVIDERS = {"searxng", "tavily", "exa", "firecrawl", "duckduckgo"}
_NATIVE_DOMAINS = {"tavily": ("include_domains", "exclude_domains"), "exa": ("includeDomains", "excludeDomains")}
_SAFESEARCH = {"off": 0, "moderate": 1, "strict": 2}


def _recency_opts(name: str, recency: str) -> dict:
    """Map day|week|month|year to each provider's native date filter."""
    if recency not in _RECENCY_DAYS:
        return {}
    if name in ("searxng", "tavily"):
        return {"time_range": recency}
    if name == "exa":
        return {"startPublishedDate": str(date.today() - timedelta(days=_RECENCY_DAYS[recency]))}
    if name == "firecrawl":
        return {"tbs": "qdr:" + recency[0]}
    if name == "duckduckgo":
        return {"df": recency[0]}
    return {}


def _domain_list(domains: list[str] | None) -> list[str]:
    return [d.strip().lower().removeprefix("https://").removeprefix("http://").removeprefix("www.").strip("/")
            for d in domains or [] if d.strip()]


def _domain_ok(url: str, include: list[str] | None, exclude: list[str] | None) -> bool:
    """include/exclude match a host or any of its subdomains: 'reddit.com' matches old.reddit.com."""
    host = (urlparse(url).hostname or "").lower()

    def matches(domain: str) -> bool:
        return host == domain or host.endswith("." + domain)
    inc, exc = _domain_list(include), _domain_list(exclude)
    if inc and not any(matches(d) for d in inc):
        return False
    return not any(matches(d) for d in exc)


def _url_key(url: str) -> str:
    """Same page, different spelling: ignores scheme, www., trailing slash, #fragment and
    tracking parameters, but keeps real query parameters (?id=, ?v=, ?page=)."""
    p = urlparse(url)
    query = urlencode(sorted((k, v) for k, v in parse_qsl(p.query) if not TRACKING_PARAMS.match(k.lower())))
    host = (p.hostname or "").lower().removeprefix("www.")
    return f"{host}{p.path.rstrip('/')}" + (f"?{query}" if query else "")


async def _answer(query: str, items: list[dict], ctx: Context | None) -> str:
    """An LLM answer citing the numbered results, or "" if no model answers.
    The token budget is generous because these are reasoning models: thinking eats it first."""
    if not (llm.llm_available() or llm.can_sample(ctx)):
        return ""
    numbered = "\n".join(f"[{i + 1}] {r['title']} | {r['url']} | {(r.get('content') or r.get('snippet', ''))[:600]}"
                          for i, r in enumerate(items[:12]))
    answer = await llm.ask(f"Answer using ONLY the numbered results; cite as [n]. Query: {query}\n\n{numbered}",
                           max_tokens=2000, ctx=ctx)
    return f"ANSWER (LLM-written, [n] = result number):\n{answer}\n\n" if answer else ""


def _text_key(r: dict) -> str | None:
    """Same page under two URLs (/a-b and /a_b, mirrors, AMP) has the same title and snippet."""
    if not r.get("snippet"):
        return None  # a bare title like "Home" isn't enough to call two pages the same
    return re.sub(r"\W+", "", f"{r['title']} {r['snippet'][:120]}".lower())


_TABLE_ROW = re.compile(r"^\s*\|.*\|\s*$")
_BOILERPLATE = re.compile(r"press enter to search|skip to (main )?content|accept (all )?cookies|we use cookies|sign in to", re.IGNORECASE)


def _short(text: str, limit: int = 220) -> str:
    """One line of snippet: markdown table rows and boilerplate lines dropped, whitespace collapsed."""
    lines = (l for l in text.splitlines() if not _TABLE_ROW.match(l) and not (len(l) < 100 and _BOILERPLATE.search(l)))
    text = re.sub(r"\s+", " ", " ".join(lines)).strip()
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0] + "…"


_ARXIV_ID = re.compile(r"arxiv\.org/(?:abs|html|pdf)/(\d{4}\.\d{4,5})|^\[(\d{4}\.\d{4,5})\]", re.IGNORECASE)
_DOI = re.compile(r"\b(10\.\d{4,9}/[^\s?#]+)", re.IGNORECASE)


def _title_key(title: str) -> tuple[str, bool]:
    """Alphanumeric start of a title without a leading [arXiv id] or a trailing " | Site", and
    whether the engine cut it short with an ellipsis."""
    cut = bool(re.search(r"(\.\.\.|…)\s*$", title))
    title = re.sub(r"^\[[^\]]*\]\s*|\s*(\.\.\.|…)$", "", title.strip())
    title = re.split(r" [|\\—–] ", title)[0]
    return re.sub(r"[^a-z0-9]", "", title.lower())[:60], cut


class _Seen:
    """Remembers results so the same page, paper or article under another URL is dropped."""

    def __init__(self):
        self.keys: set[str] = set()
        self.titles: list[tuple[str, bool]] = []

    def is_new(self, r: dict) -> bool:
        arxiv = _ARXIV_ID.search(r["url"]) or _ARXIV_ID.search(r["title"])
        doi = _DOI.search(r["url"])
        keys = {_url_key(r["url"]), _text_key(r),
                arxiv and "arxiv:" + (arxiv.group(1) or arxiv.group(2)), doi and "doi:" + doi.group(1).lower()} - {None, ""}
        title, cut = _title_key(r["title"])
        # 20+ characters keep "Home" and "Overview" apart; a title cut short matches the start of the full one
        same_title = len(title) >= 20 and any(
            title == t or (cut and t.startswith(title)) or (t_cut and title.startswith(t)) for t, t_cut in self.titles)
        if keys & self.keys or same_title:
            return False
        self.keys |= keys
        if len(title) >= 20:
            self.titles.append((title, cut))
        return True


def _interleave(runs: list[list[dict]], limit: int) -> list[dict]:
    """Each run's best, then each one's second best, ... deduped, so every run is represented."""
    out, seen = [], _Seen()
    for rank in range(max((len(r) for r in runs), default=0)):
        for run in runs:
            if rank < len(run) and seen.is_new(run[rank]):
                out.append(run[rank])
    return out[:limit]


async def _search(query: str, num_results: int, strategy: str, include: list[str] | None,
                  exclude: list[str] | None, recency: str, extra: dict) -> tuple[list[dict], list[str]]:
    """One query through the providers. Returns (items, errors).
    extra: SearXNG-only options (pageno, language, safesearch); set, they limit the run to SearXNG."""
    avail = _available_search_providers()
    if recency in _RECENCY_DAYS:
        avail = [p for p in avail if p["name"] in _RECENCY_PROVIDERS]
    if extra:
        avail = [p for p in avail if p["name"] == "searxng"]
    if not avail:
        return [], [("No search providers available for these options (quota exhausted, none enabled, "
                     "or page/language/safesearch need the local SearXNG).")]

    sites, blocked = _domain_list(include), _domain_list(exclude)

    def call(name: str):
        opts = {**_recency_opts(name, recency), **(extra if name == "searxng" else {})}
        q = query
        if name in _NATIVE_DOMAINS:  # these APIs filter by domain themselves
            inc_key, exc_key = _NATIVE_DOMAINS[name]
            opts.update({k: v for k, v in ((inc_key, sites), (exc_key, blocked)) if v})
        elif sites:  # tell the engines which sites we want; filtering afterwards alone often leaves nothing
            q = f"{query} " + " OR ".join(f"site:{d}" for d in sites)
        return _search_one(name, q, num_results, opts)

    def keep(name: str, raw: list[dict]) -> list[dict]:
        return [{**r, "via": name} for r in raw if _domain_ok(r["url"], include, exclude)]

    errors = []
    if strategy in ("merge", "exhaustive"):
        names = [p["name"] for p in avail if strategy == "exhaustive" or p["name"] in CONFIG["merge_providers"]]
        results = await asyncio.gather(*(call(n) for n in names), return_exceptions=True)
        runs = []
        for name, res in zip(names, results):
            if isinstance(res, Exception):
                errors.append(str(res))
            else:
                runs.append(keep(name, res))
        items, per_domain = [], {}
        for r in _interleave(runs, num_results * len(runs)):
            dom = urlparse(r["url"]).netloc
            if per_domain.get(dom, 0) >= 2 and not sites:  # diversity cap, unless specific sites were asked for
                continue
            per_domain[dom] = per_domain.get(dom, 0) + 1
            items.append(r)
        return items[:num_results], errors
    # Fallback: move on when a provider errors, finds nothing, or finds fewer than `floor` on-topic results
    # (rerank's relevance floor), keeping what each one found.
    pool, floor = [], min(providers.THIN_BELOW, num_results)
    for p in avail:
        try:
            items = keep(p["name"], await call(p["name"]))
        except providers.ProviderError as e:
            errors.append(str(e))
            continue
        if not items:
            errors.append(f"{p['name']}: 0 results after filtering")
            continue
        seen = {r["url"] for r in pool}
        pool += [r for r in items if r["url"] not in seen]
        if not await asyncio.to_thread(providers.is_thin, query, pool, floor):
            return pool[:num_results], errors
        errors.append(f"{p['name']}: fewer than {floor} on-topic results, trying the next provider")
    return pool[:num_results], errors


async def _read_url(url: str, interactive: bool = True, max_age: int | None = None, on_stage=None,
                    method: str = "auto") -> tuple[str, str]:
    """(via, text) for any URL, routed to the right reader. Reddit is never scraped directly
    (it bans the IP); social posts use their public APIs, falling back to the page fetcher."""
    kind = sources.classify(url)
    if kind == "reddit":
        return "reddit", await sources.reddit_fetch(url)
    if kind == "youtube" and social.is_social(url):  # a playlist, channel or library page: the whole list
        return "youtube list", await social.read(url, 200)
    if kind == "youtube":
        return "youtube transcript", await sources.youtube_transcript(url)
    if social.is_social(url):
        try:
            return "social", await social.read(url)
        except chrome.LoginRequired as e:
            raise ToolError(str(e)) from e
        except Exception:  # noqa: BLE001 - e.g. Instagram's rate limit: the page fetcher may still work
            pass
    via, text = await fetch.fetch_text(url, TIMEOUT, max_age=max_age, interactive=interactive,
                                       on_stage=on_stage, method=method)
    if kind == "instagram" and re.search(r"log ?in|sign up", text[:1500], re.IGNORECASE):
        raise ToolError("Instagram showed its login wall to an anonymous request. For indexed posts use "
                        "web_search(include_domains=['instagram.com']).")
    return via, text


async def _add_page_content(query: str, items: list[dict], top: int = 5) -> None:
    """depth=advanced: fetch the top pages in parallel and attach their most relevant passages.
    Never opens a visible browser window, and gives each page at most FETCH_DEADLINE seconds."""
    async def one(r):
        try:
            _, text = await asyncio.wait_for(_read_url(r["url"], interactive=False), fetch.FETCH_DEADLINE)
            r["content"] = await asyncio.to_thread(rerank.best_passages, text, query)
        except Exception as e:  # noqa: BLE001 - a failed page keeps its search snippet
            r["content"] = ""
            r["fetch_error"] = (str(e) or type(e).__name__)[:120]
    await asyncio.gather(*(one(r) for r in items[:top]))
