"""Capability smoke suite: can the server still find everything?

About fifty live cases, one or two per tool and source category: web search, news, images, every
knowledge_search group, papers, fetch_page (a page, a PDF, a Cloudflare-protected page), social, every
live_data and reviews kind, media, jobs, shopping, the agent Chrome, setup_status. Each asserts
non-empty, relevant output within a timeout. Cases run concurrently, one at a time per upstream host
(politeness; the agent Chrome is one host), and a failed case is retried once before it counts.

It imports the server's modules directly, so it tests the code on disk, not a running instance.
Run: uv run capability.py [--fast] [--alert]
  --fast   skip the slow cases and use shorter timeouts (what deploy/update.sh runs)
  --alert  queue a health alert for the failures (alerts.py)
Writes state/capability-latest.json and appends a line to state/capability-history.jsonl.
Exit code 1 when a case fails.
"""
import argparse
import asyncio
import contextlib
import json
import os
import re
import sys
import time
from collections import defaultdict
from datetime import datetime

import server
from store import STATE

FAST_TIMEOUT, FULL_TIMEOUT = 60, 150
LANE_GAP = 1.0  # seconds between two cases on one upstream host
LANE_GAP_FOR = {"searxng": 3.0}  # its engines suspend an IP that bursts (google: access denied, duckduckgo: CAPTCHA)
CONCURRENCY = 6
RESULT_FILE = STATE / "capability-latest.json"
HISTORY_FILE = STATE / "capability-history.jsonl"
CF_PAGE = "https://nowsecure.nl"  # shows a Cloudflare challenge to plain HTTP clients; the fetch ladder gets past it
ANY_URL = r"https?://\S+"


def case(tool, lane, want=(), expect=None, slow=False, after=None, timeout=0, name=None, **args) -> dict:
    """One call of `tool` with `args`. lane: the upstream host it mainly talks to, or several (a case waits
    for every lane it names, one at a time per lane). want: regexes the output must all match.
    expect: for tools that start with a `sources:` line, which sources must have results."""
    lanes = [lane] if isinstance(lane, str) else list(lane)
    return {"tool": tool, "lanes": lanes, "want": tuple(want), "expect": expect, "slow": slow, "after": after,
            "timeout": timeout, "name": name or tool, "args": args}


def knowledge(query, sites, expect, lane, name, slow=False):
    """One knowledge_search call over a group. Every source must be alive (none failed or skipped) and
    `expect` names the ones that must have results."""
    return case("knowledge_search", lane, expect={"names": sites, "min": expect, "strict": True}, slow=slow, name=name,
                query=query, sites=sites, num_results=2)


def media(query, category, expect, name, slow=False):
    """media_search over a whole category. Only the sources in `expect` must answer: the rest are other
    people's torrent sites and shadow libraries, which come and go; their failures are shown, not counted."""
    names = [f.__name__ for f in server.media.SOURCES[category]]
    return case("media_search", "media", expect={"names": names, "min": expect}, name=name, slow=slow,
                query=query, category=category, num_results=2)


def review(kind, query, lane, name=None):
    """reviews over one kind: at least one source must have a matching result, none may have failed or
    need a login."""
    names = [f.__name__ for f in server.reviews_mod.KINDS[kind]]
    return case("reviews", lane, expect={"names": names, "min": {}, "any": 1, "strict": True},
                name=name or f"reviews: {kind}", kind=kind, query=query, num_results=2)


def live(kind, query, want, lane):
    return case("live_data", lane, want=want, name=f"live_data: {kind}", kind=kind, query=query)


CASES = [
    # search
    case("web_search", "searxng", [ANY_URL, r"(?m)^1\. "], name="web_search",
         query="python asyncio gather tutorial", num_results=5),
    case("web_search", "searxng", [r"https?://([\w-]+\.)?reddit\.com/"], name="web_search: include_domains",
         query="tokio vs async-std", include_domains=["reddit.com"], num_results=5),
    case("news_search", "searxng", [ANY_URL, r"(?m)^  \S[^\n]*\| "], name="news_search",
         query="artificial intelligence", num_results=5, recency="week"),
    case("image_search", "searxng", [r"img: https?://\S+", r"thumb: https?://\S+"], name="image_search",
         query="golden retriever", num_results=5),
    case("reverse_image_search", "yandex.com", [r"== The same picture \(\d+ of [1-9]", r"asked: .*google_lens"], name="reverse_image_search", timeout=70,
         image="https://upload.wikimedia.org/wikipedia/commons/e/e3/Eameslounch.jpg", num_results=5),
    # knowledge_search, one call per README group
    knowledge("python", ["wikipedia", "wikidata", "wiktionary", "devdocs", "suggest", "history"],
              {"wikipedia": 1, "wikidata": 1, "wiktionary": 1, "devdocs": 1, "suggest": 1}, ("wikipedia.org", "searxng"),
              "knowledge: reference"),  # devdocs also asks SearXNG
    knowledge("httpx", ["github", "github_issues", "github_releases", "code", "packages"],
              {"github": 1, "github_issues": 1, "github_releases": 1, "code": 1, "packages": 1}, "api.github.com",
              "knowledge: code and packages"),
    knowledge("rust async", ["stackoverflow", "stackexchange", "hackernews", "hackernews_comments", "lobsters", "lemmy",
                             "discourse", "fourchan", "reddit"],
              {"stackoverflow": 1, "hackernews": 1, "hackernews_comments": 1, "discourse": 1}, ("chrome", "searxng"),
              "knowledge: Q&A and forums"),  # reddit is the agent Chrome, lobsters is SearXNG
    knowledge("startup", ["medium", "substack", "producthunt"], {"medium": 1, "substack": 1, "producthunt": 1},
              "searxng", "knowledge: writing and products"),  # substack and producthunt are site: searches
    knowledge("llm", ["openreview", "huggingface_papers", "huggingface_models"],
              {"openreview": 1, "huggingface_papers": 1, "huggingface_models": 1}, "huggingface.co", "knowledge: ML"),
    knowledge("machine learning", ["youtube", "podcasts"], {"youtube": 1, "podcasts": 1}, "itunes.apple.com",
              "knowledge: video and podcasts"),
    knowledge("insulin", ["clinicaltrials", "openfda", "courtlistener", "federalregister", "patents"],
              {"clinicaltrials": 1, "openfda": 1, "federalregister": 1}, "api.fda.gov", "knowledge: health and US law"),
    knowledge("rate", ["datagovin", "rbi", "indiankanoon"], {"datagovin": 1, "rbi": 1, "indiankanoon": 1},
              "rbi.org.in", "knowledge: India"),
    # papers
    case("paper_search", ("papers", "searxng"), [r"https?://(arxiv\.org|doi\.org|openreview\.net|openalex\.org|semanticscholar\.org)/",
                                   r"attention"], name="paper_search", query="attention is all you need", num_results=5),
    case("paper_fetch", "arxiv.org", [r"attention", r"--- page text ---"], name="paper_fetch (arXiv PDF)",
         ref="1706.03762", max_chars=2000),
    # fetch_page
    case("fetch_page", "example.com", ["Example Domain", r"--- page text ---"], name="fetch_page: HTML",
         url="https://example.com", max_chars=1000),
    case("fetch_page", "arxiv.org", ["attention"], name="fetch_page: PDF",
         url="https://arxiv.org/pdf/1706.03762", max_chars=2000),
    case("fetch_page", "chrome", ["nowsecure"], name="fetch_page: Cloudflare page", url=CF_PAGE, max_chars=1500,
         timeout=120),  # the first line names the stage that got through
    case("site_map", "docs.astral.sh", [r"https?://docs\.astral\.sh/uv/"], name="site_map",
         url="docs.astral.sh/uv", num_results=10),
    case("page_history", "archive.org", [r"web\.archive\.org"], name="page_history",
         url="https://example.com", num_results=5),
    # social
    case("social_fetch", "chrome", [r"reddit\.com/r/LocalLLaMA"], name="social_fetch: reddit",
         target="r/LocalLLaMA", num_results=5),
    case("social_fetch", "api.fxtwitter.com", [r"@DarioAmodei", r"https://x\.com/DarioAmodei/status/"], name="social_fetch: x",
         target="https://x.com/DarioAmodei/status/2127395811915145423", num_results=3),  # a post: profiles 404 at random on fxtwitter
    case("social_fetch", "public.api.bsky.app", [r"https://bsky\.app/"], name="social_fetch: bluesky",
         target="@jay.bsky.team", num_results=3),
    # whole lists: the API sites' paging (one page alone could not return this many) and yt-dlp's playlist paging
    case("social_pages", "public.api.bsky.app", [r"^OK bluesky"], name="social_fetch: bluesky pages (cursor)", kind="bluesky"),
    case("social_pages", "t.me", [r"^OK telegram"], name="social_fetch: telegram pages (?before=)", kind="telegram"),
    case("social_pages", "youtube.com", [r"^OK youtube"], name="social_fetch: youtube playlist (yt-dlp)", kind="youtube"),
    case("social_fetch", "mastodon.social", [r"--- @\w+", r"https://\S+/@"], name="social_fetch: mastodon",
         target="@Gargron@mastodon.social", num_results=3),
    case("youtube_transcript", "youtube.com", [r"\[\d+:\d\d\]", r"never gonna give you up"],
         name="youtube_transcript", url="https://www.youtube.com/watch?v=dQw4w9WgXcQ", max_chars=1500),
    # live_data, every kind
    live("stock", "AAPL", [r"AAPL", r"price: [\d.,]+ USD"], "query1.finance.yahoo.com"),
    live("currency", "USD INR", [r"1 USD = [\d.]+ INR"], "api.frankfurter.app"),
    live("crypto", "bitcoin", [r"Bitcoin \(BTC\)", r"price: \$[\d,.]+ / ₹[\d,.]+"], "api.coingecko.com"),
    live("weather", "Bengaluru", [r"Bengaluru", r"now: [\d.]+°C"], "api.open-meteo.com"),
    live("economy", "India GDP growth", [r"India: GDP growth", r"20\d\d: [\d.-]+"], "api.worldbank.org"),
    live("places", "cafe near Koramangala, Bangalore", [r"https://www\.openstreetmap\.org/"], "nominatim.openstreetmap.org"),
    live("sec_filings", "AAPL 10-K", [r"Apple Inc\.", r"https://www\.sec\.gov/Archives/"], "data.sec.gov"),
    live("flights", "AI101 status", [r"AI101 \(Air India\)"], "api.flightradar24.com"),
    live("sports", "f1 standings", [r"Drivers: 1 ", r"Constructors: 1 "], "api.jolpica.dev"),
    live("weather_alerts", "Delhi", [r"warning", r"\(IMD\)|\(NWS\)|MeteoAlarm"], "api.weather.gov"),
    live("spotify", "track bohemian rhapsody", [r"https://open\.spotify\.com/track/"], "open.spotify.com"),
    live("twitch", "lck", [r"LCK", r"https://www\.twitch\.tv/lck"], "gql.twitch.tv"),
    # reviews, every kind
    review("product", "sony wh-1000xm5", "amazon.in"),
    case("reviews", "chrome", expect={"names": [f.__name__ for f in server.reviews_mod.KINDS["place"] if f.__name__ != "yelp" or os.environ.get("YELP_API_KEY")], "min": {},
                                      "any": 1, "strict": True}, name="reviews: place", slow=True, kind="place",
         query="Toit Bangalore", num_results=2),  # Google Maps in the agent Chrome: the slowest case
    review("film", "Dune Part Two", "www.imdb.com"),
    review("tv", "Severance", "www.imdb.com"),
    review("book", "Dune", "goodreads.com"),
    review("game", "Hollow Knight", "store.steampowered.com"),
    review("app", "Signal", "apps.apple.com"),
    review("employer", "Infosys", "chrome"),
    # media
    media("dune frank herbert", "books", {"goodreads": 1, "openlibrary": 1}, "media_search: books"),  # shares goodreads.com with reviews: book
    media("hollow knight", "games", {"steam": 1}, "media_search: games"),
    media("obsidian", "software", {"homebrew": 1, "winget": 1}, "media_search: software"),
    media("ubuntu", "torrents", {}, "media_search: torrents"),
    media("dune part two", "movies", {"imdb": 1}, "media_search: movies"),
    # jobs, shopping
    case("jobs_search", "ats", [r"== ats ==", (r"https?://(job-boards\.greenhouse\.io|jobs\.lever\.co|jobs\.ashbyhq\.com"
                                              r"|careers\.smartrecruiters\.com|apply\.workable\.com|\w+\.wd\d+\.myworkdayjobs\.com)")],
         name="jobs_search: ATS boards", query="machine learning engineer", sources=["ats"], num_results=10, timeout=150),
    case("jobs_search", "remote", [r"== remotive ==", r"== himalayas ==", ANY_URL], name="jobs_search: remote boards",
         query="python", sources=["hn", "remotive", "himalayas", "remoteok", "arbeitnow"], num_results=5),
    # the job boards the logged-in agent Chrome reads: rows, freshness and one job opened in full
    *[case("jobs_health", "chrome" if b in ("linkedin", "naukri", "indeed") else b, [rf"^OK {b}: \d+ rows"], name=f"jobs: {b} fresh listings + details", board=b, timeout=240)
      for b in os.environ.get("JOBS_HEALTH_BOARDS", "linkedin,naukri,indeed,glassdoor,foundit,shine,hirist,iimjobs,apna,weworkremotely,workingnomads,ycombinator,workatastartup,remoterocketship,builtin,wellfound,"
                                        "timesjobs,reed,dice,bayt,jobstreet,seek,jobup,hellowork,mycareersfuture,naukrigulf,gulftalent").replace(" ", "").split(",") if b],
    case("price_history", "pricehistory.app", [r"wh-1000xm5", r"lowest:", r"average:", r"verdict:", r"amazon\.in"],
         name="price_history", product="https://www.amazon.in/dp/B09Y2MYL5C"),  # the product's name too: one run answered with another product
    case("shop_compare", "chrome", [r"₹"], name="shop_compare", query="sony wh-1000xm5", country="IN", timeout=180),
    # browser, status
    case("browser_open", "chrome", [r"\[ok\] opened \d+ elements", r"\[\d+\] \w+"], name="browser_open",
         url="https://example.com", after="browser_close"),
    case("site_api", "chrome", [r"\] (GET|POST) \S*algolia", r"hits", r"a row: "], name="site_api: learn", action="learn",
         url="https://hn.algolia.com/?q=rust", want=["rust"], slow=True),
    case("setup_status", "local", [r'"status": "(ready|needs_key|needs_login|waiting_for_user|broken|disabled|unknown)"',
                                   r'"group": "infra"'], name="setup_status"),
    case("server_status", "local", [r"provider", r"searxng"], name="server_status"),
]


# ---------------------------------------------------------------- judging

def source_notes(text: str, names: list[str]) -> dict[str, str]:
    """The `sources:` line that knowledge_search, media_search and reviews start with, per source: what
    follows "name: " up to the next known source (a failure reason has commas and colons of its own)."""
    body = next((line[len("sources: "):] for line in text.splitlines() if line.startswith("sources: ")), "")
    marks = [(m.start(), m[1]) for m in re.finditer(r"(?<![\w-])([\w-]+): ", body) if m[1] in names]
    return {n: body[pos + len(n) + 2:(marks[i + 1][0] if i + 1 < len(marks) else len(body))].rstrip(", ").strip()
            for i, (pos, n) in enumerate(marks)}


def note_value(note: str) -> tuple[int | None, str | None]:
    """A source's note as (results, None), or (None, the problem)."""
    if m := re.fullmatch(r"ok \((\d+)\)|(\d+)", note):
        return int(m[1] or m[2]), None
    if note == "no matching result" or note.startswith("skipped: needs"):  # a source waiting for a key is not broken
        return 0, None
    return None, note or "no status line"


def judge(c: dict, out: str, attempt: int) -> dict:
    problems, soft = [], []
    for pattern in c["want"]:
        if not re.search(pattern, out, re.IGNORECASE):
            problems.append(f"missing {pattern!r}")
    spec = c["expect"]
    if spec:
        notes = source_notes(out, spec["names"])
        counts = [note_value(notes.get(n, "")) for n in spec["names"]]
        for n, (count, problem) in zip(spec["names"], counts):
            if problem and (spec.get("strict") or n in spec["min"]):
                problems.append(f"{n}: {problem}"[:90])
            elif problem:
                soft.append(n)
            elif n in spec["min"] and count < spec["min"][n]:
                problems.append(f"{n}: {count} results, expected >= {spec['min'][n]}")
        if spec.get("any") and sum(count or 0 for count, _ in counts) < spec["any"]:
            problems.append("no source has a matching result")
        detail = next((line for line in out.splitlines() if line.startswith("sources: ")), out[:100])[:110]
        if soft:
            detail += f" [also failing, not counted: {', '.join(soft)}]"
    else:
        first = next((line.strip() for line in out.splitlines() if line.strip()), "")
        detail = f"{len(out)} chars; {first[:95]}"
    if not out.strip():
        problems.append("empty output")
    return {"case": c["name"], "tool": c["tool"], "lanes": c["lanes"], "attempt": attempt,
            "status": "PASS" if not problems else "FAIL", "problems": problems, "detail": detail}


def fail(c: dict, status: str, why: str, seconds: float, attempt: int) -> dict:
    return {"case": c["name"], "tool": c["tool"], "lanes": c["lanes"], "attempt": attempt, "status": status,
            "problems": [why[:200]], "detail": ""}


# ---------------------------------------------------------------- running

async def _jobs_health(board: str) -> str:
    return await server.jobs.health(board)


_PAGED = {  # kind -> (target, items asked for, the count that proves paging worked, how an item starts)
    "bluesky": ("@jay.bsky.team", 120, 110, "\n--- "),
    "telegram": ("t.me/s/durov", 45, 40, "\n--- "),
    "youtube": ("https://www.youtube.com/playlist?list=PLoRl3Ht4JOcdU872GhiYWf6jwrk_SNhz9", 100, 70, "\n- https://www.youtube.com/watch?v="),
}


async def _social_pages(kind: str) -> str:
    """Reads a long list straight through social.read (the tool returns it in windows) and counts the items: more than one
    page of the site's API holds, so a regression to a single page fails here."""
    import social

    target, asked, need, marker = _PAGED[kind]
    text = await social.read(target, asked)
    got = text.count(marker)
    if got < need:
        raise AssertionError(f"{kind}: asked {asked} items, got {got} (need {need}+): paging stopped early")
    return f"OK {kind}: {got} items of {asked} asked"


LOCAL = {"jobs_health": _jobs_health, "social_pages": _social_pages}  # checks that aren't a tool of their own, run by the same framework


async def run_case(c: dict, timeout: int, attempt: int = 1) -> dict:
    """Call the tool with the case's arguments and judge the output. `after` names a cleanup call
    (browser_close after browser_open)."""
    fn = LOCAL.get(c["tool"]) or getattr(server, c["tool"], None)
    if fn is None:
        return fail(c, "FAIL", f"server.{c['tool']} does not exist", 0, attempt)
    start = time.monotonic()
    try:
        out = await asyncio.wait_for(fn(**c["args"]), c["timeout"] or timeout)
        result = judge(c, out, attempt)
    except TimeoutError:
        result = fail(c, "TIMEOUT", f"no answer within {c['timeout'] or timeout}s", time.monotonic() - start, attempt)
    except Exception as e:  # noqa: BLE001 - a tool's error is the finding
        result = fail(c, "ERROR", f"{type(e).__name__}: {e}", time.monotonic() - start, attempt)
    if c["after"]:
        with contextlib.suppress(Exception):  # the cleanup is not what is being tested
            await getattr(server, c["after"])()
    result["seconds"] = round(time.monotonic() - start, 1)
    return result


async def run(cases: list[dict], timeout: int) -> list[dict]:
    """Every case at once, except that one lane (one upstream host) runs one case at a time, with a
    pause between them. A case that fails runs once more, alone, before it counts."""
    lanes = defaultdict(asyncio.Semaphore)
    window = asyncio.Semaphore(CONCURRENCY)
    results = {}

    async def one(c: dict) -> None:
        async with window:  # lanes are taken in one fixed order, so two cases sharing lanes can't deadlock
            for lane in sorted(c["lanes"]):
                await lanes[lane].acquire()
            try:
                results[c["name"]] = await run_case(c, timeout)
                await asyncio.sleep(max(LANE_GAP_FOR.get(lane, LANE_GAP) for lane in c["lanes"]))
            finally:
                for lane in c["lanes"]:
                    lanes[lane].release()

    await asyncio.gather(*(one(c) for c in cases))
    for c in cases:
        if results[c["name"]]["status"] != "PASS":
            results[c["name"]] = await run_case(c, timeout, attempt=2)
    return [results[c["name"]] for c in cases]


def table(results: list[dict]) -> str:
    lines = [f"{'CASE':<34} {'STATUS':<8} {'SECS':>5}  DETAIL"]
    for r in results:
        detail = "; ".join(r["problems"]) if r["status"] != "PASS" else r["detail"]
        lines.append(f"{r['case'][:34]:<34} {r['status']:<8} {r['seconds']:>5}  {detail[:150]}")
    return "\n".join(lines)


def save(results: list[dict], fast: bool, skipped: list[str], duration: float) -> dict:
    passed = sum(r["status"] == "PASS" for r in results)
    summary = {"ran_at": datetime.now().isoformat(timespec="seconds"), "fast": fast, "duration_s": round(duration),
               "passed": passed, "failed": len(results) - passed, "skipped": skipped}
    RESULT_FILE.write_text(json.dumps({**summary, "results": results}, indent=1, ensure_ascii=False) + "\n")
    with HISTORY_FILE.open("a") as f:
        f.write(json.dumps({**summary, "failed_cases": [{"case": r["case"], "problems": r["problems"]}
                                                        for r in results if r["status"] != "PASS"]}) + "\n")
    return summary


async def alert(summary: dict, results: list[dict]) -> str:
    """Queue one health alert for the failures (the queue the server's alerts tool reads)."""
    import alerts

    failed = [r for r in results if r["status"] != "PASS"]
    if not failed:
        return "nothing to alert"
    await alerts.add(alerts.HEALTH, f"capability check: {len(failed)} of {len(results)} cases failed",
                     "\n".join(f"- {r['case']}: {'; '.join(r['problems'])}" for r in failed)[:3000])
    return f"queued a health alert for {len(failed)} failed case(s)"


def main() -> int:
    parser = argparse.ArgumentParser(description="Can the server still find everything? Live smoke test of every tool.")
    parser.add_argument("--fast", action="store_true", help="skip the slow cases and use shorter timeouts")
    parser.add_argument("--alert", action="store_true", help="queue a health alert for the failures (alerts.py)")
    parser.add_argument("only", nargs="*", help="run just the cases whose name contains this text")
    opts = parser.parse_args()
    cases = [c for c in CASES if not (opts.fast and c["slow"]) and (not opts.only or any(t in c["name"] for t in opts.only))]
    skipped = [c["name"] for c in CASES if c not in cases and not opts.only]
    print(f"capability: {len(cases)} cases ({'fast' if opts.fast else 'full'} mode, timeout "
          f"{FAST_TIMEOUT if opts.fast else FULL_TIMEOUT}s){'; skipped: ' + ', '.join(skipped) if skipped else ''}",
          flush=True)
    start = time.monotonic()
    results = asyncio.run(run(cases, FAST_TIMEOUT if opts.fast else FULL_TIMEOUT))
    passed, duration = sum(r["status"] == "PASS" for r in results), round(time.monotonic() - start)
    if opts.only:  # a selection run is for looking at one thing: the result files are left to a whole run
        summary = {"passed": passed, "failed": len(results) - passed, "duration_s": duration}
    else:
        summary = save(results, opts.fast, skipped, duration)
    note = asyncio.run(alert(summary, results)) if summary["failed"] and opts.alert else ""
    print(table(results))
    print(f"\ncapability: {passed}/{len(results)} passed in {duration} s" + (f"; {note}" if note else "")
          + ("" if opts.only else f"; {RESULT_FILE}"))  # the last line: deploy/update.sh logs it
    return 1 if summary["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
