"""Daily mirror upkeep: find the domains that work today for every site whose domains keep changing, before a user hits a
dead one.

For each site: the candidates are the saved list, the seeds in the code, the maintained lists mirrors.refresh reads (Prowlarr's
indexer definitions, the SLUM uptime monitor, annas-archive.info) and a web search for "<site> mirror / proxy" (hostnames that
contain the site's name only). Every candidate is tested with the site's OWN reader and a real query (mirrors.ONLY makes the
reader try just that domain), so a parked domain or a clone that only answers HTTP 200 never counts. The saved list is then:
working domains, fastest first; then the rest in their old order. A domain that has failed every sweep for DROP_AFTER days and
isn't a seed is dropped. The result goes to state/mirrors-report.json.

    uv run mirror_sweep.py            every site (deploy/update.sh runs this daily)
    uv run mirror_sweep.py libgen     one site
"""
import asyncio
import json
import re
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

import mirrors
from store import STATE, save_json

REPORT = STATE / "mirrors-report.json"
DROP_AFTER = 14 * 86400
PER_DOMAIN = 75  # seconds one domain may take (LibGen goes through a browser)
MAX_CANDIDATES = 12
# site -> (media_sources function name, a query its results always have, category, the word every real domain contains)
CANARIES = {
    "libgen": ("libgen", "dune", "books", "libgen"),
    "annas-archive": ("annas_archive", "dune", "books", "annas-archive"),
    "zlibrary": ("zlibrary", "dune", "books", "z-lib"),
    "1337x": ("x1337", "ubuntu", "", "1337x"),
    "limetorrents": ("limetorrents", "ubuntu", "", "limetorrents"),
    "torrentgalaxy": ("torrentgalaxy", "ubuntu", "", "torrentgalaxy"),
    "torlock": ("torlock", "ubuntu", "", "torlock"),
    "yts": ("yts", "inception", "movies", "yts"),
    "nyaa": ("nyaa", "naruto", "anime", "nyaa"),
    "eztv": ("eztv", "severance", "tv", "eztv"),
    "audiobookbay": ("audiobookbay", "dune", "audiobooks", "audiobookbay"),
    "therarbg": ("therarbg", "ubuntu", "", "therarbg"),
    "rutor": ("rutor", "ubuntu", "", "rutor"),
    "torrent9": ("torrent9", "dune", "", "torrent9"),
    "torrentkitty": ("torrentkitty", "ubuntu", "", "torrentkitty"),
    "bitsearch": ("bitsearch", "ubuntu", "", "bitsearch"),
    "torrentdownload": ("torrentdownload", "ubuntu", "", "torrentdownload"),
    "torrentdownloads": ("torrentdownloads", "ubuntu", "", "torrentdownloads"),
    "ext": ("ext", "ubuntu", "", "ext.to"),
}


def _host_ok(url: str, word: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return bool(host) and word.replace("-", "") in host.replace("-", "")


async def from_search(word: str) -> list[str]:
    """Domains a web search names as the site's mirrors or proxies (hostnames containing the site's name only)."""
    import websearch

    found: list[str] = []
    for q in (f"{word} mirror working", f"{word} proxy list"):
        try:
            items, _ = await websearch._search(q, 10, "fallback", None, None, "any", {})
        except Exception:  # noqa: BLE001, S112 - one source of candidates among several
            continue
        for it in items:
            for u in [it.get("url", "")] + re.findall(r"https?://[\w.-]+", it.get("snippet", "")):
                p = urlparse(u)
                base = f"https://{p.hostname}" if p.hostname else ""
                if base and _host_ok(base, word) and base not in found:
                    found.append(base)
    return found


async def _probe(site: str, fn, query: str, category: str, base: str) -> tuple[bool, float, str]:
    token = mirrors.ONLY.set((site, base))
    start = time.monotonic()
    try:
        rows = await asyncio.wait_for(fn(query, 3, category), PER_DOMAIN)
        return bool(rows), time.monotonic() - start, "" if rows else "no results"
    except Exception as e:  # noqa: BLE001 - the reason is the finding
        return False, time.monotonic() - start, f"{type(e).__name__}: {e}"[:120]
    finally:
        mirrors.ONLY.reset(token)


async def sweep_site(site: str) -> dict:
    """Test every candidate for one site and save the new order. Returns the site's report."""
    import media

    name, query, category, word = CANARIES[site]
    fn = getattr(media, name)
    state = mirrors._load()
    entry = state.setdefault(site, {"domains": [], "refreshed": 0})
    if not entry.get("updates"):  # the site hasn't been searched since mirrors.call began recording its seeds: once, normally
        try:
            await asyncio.wait_for(fn(query, 3, category), PER_DOMAIN * 2)
        except Exception:  # noqa: BLE001, S110 - only here to record seeds/updates
            pass
        entry = state.get(site, entry)
    candidates = list(dict.fromkeys(entry.get("domains", []) + entry.get("seeds", [])))
    try:
        candidates += [d for d in await mirrors.refresh(site, entry.get("updates") or {}) if d not in candidates]
    except Exception:  # noqa: BLE001, S110 - the search below still adds candidates
        pass
    candidates += [d for d in await from_search(word) if d not in candidates]
    candidates = [d.rstrip("/") for d in candidates if _host_ok(d, word)][:MAX_CANDIDATES]
    health = entry.setdefault("health", {})
    results = []
    for base in candidates:
        ok, secs, why = await _probe(site, fn, query, category, base)
        h = health.setdefault(base, {})
        now = time.time()
        if ok:
            h.update(ok_at=now, secs=round(secs, 1))
            h.pop("fail_since", None)
        else:
            h.setdefault("fail_since", now)
            h["why"] = why
        results.append({"domain": base, "ok": ok, "secs": round(secs, 1), "why": why})
        await asyncio.sleep(1)
    working = sorted((r for r in results if r["ok"]), key=lambda r: r["secs"])
    seeds = set(entry.get("seeds", []))
    keep = [d for d in candidates if d not in {r["domain"] for r in working}
            and (d in seeds or time.time() - health.get(d, {}).get("fail_since", time.time()) < DROP_AFTER)]
    if working:
        entry["domains"] = [r["domain"] for r in working] + keep
    else:  # nothing works tonight: keep the old order (never empty a list over one bad night), minus the long-dead
        expired = {d for d in candidates if d not in seeds and time.time() - health.get(d, {}).get("fail_since", time.time()) >= DROP_AFTER}
        entry["domains"] = [d for d in entry.get("domains", []) if d not in expired]
    entry["swept"] = time.time()
    mirrors._save(state)
    return {"site": site, "working": [r["domain"] for r in working], "tested": len(results),
            "failing": {r["domain"]: r["why"] for r in results if not r["ok"]}}


async def sweep(sites: list[str] | None = None) -> list[dict]:
    """Every site in CANARIES (or the named ones), one at a time; the report is saved to state/mirrors-report.json."""
    report = []
    for site in sites or list(CANARIES):
        try:
            report.append(await sweep_site(site))
        except Exception as e:  # noqa: BLE001 - one site's problem doesn't stop the others
            report.append({"site": site, "working": [], "tested": 0, "failing": {"sweep": f"{type(e).__name__}: {e}"[:160]}})
    save_json(REPORT, {"at": time.time(), "sites": report})
    return report


def summary(report: list[dict]) -> str:
    lines = [f"{r['site']:14} {len(r['working'])}/{r['tested']} working" + (f": {', '.join(r['working'][:3])}" if r["working"] else
             "  <- NONE WORKING") for r in report]
    dead = [r["site"] for r in report if not r["working"]]
    return "\n".join(lines) + (f"\nmirrors: {len(report) - len(dead)}/{len(report)} sites have a working domain"
                               + (f"; none for {', '.join(dead)}" if dead else ""))


if __name__ == "__main__":
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).with_name(".env"))
    import server  # noqa: F401 - imports the modules in the order the server does (media_sources has an import cycle)

    out = asyncio.run(sweep(sys.argv[1:] or None))
    print(summary(out))
    print(json.dumps({"dead": [r["site"] for r in out if not r["working"]]}))
    sys.exit(1 if all(not r["working"] for r in out) else 0)
