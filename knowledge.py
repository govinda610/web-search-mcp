"""Keyless APIs for knowledge an agent often needs directly: encyclopedia, developer Q&A,
code, tech discussion, ML papers and models, packages.

Each source is one small async function: query -> list of {source, title, url, snippet, date, info}.
Requests go through net.http, so they share its politeness (1 request/second/host) and
Tor fallback.
"""
import asyncio
import html as htmllib
import json
import os
import re
import textwrap
import time
from email.utils import parsedate, parsedate_to_datetime
from urllib.parse import quote, urlparse
from xml.etree import ElementTree

import httpx

import health
import index
import providers
import sources
import transcribe
from net import html_page, http

_UA = "web-search-mcp/1.0 (+https://github.com/govinda610/web-search-mcp)"


def _clean(text: str, limit: int = 300) -> str:
    text = re.sub(r"</?(?:span|a|b|i|em|strong|mark|code|sup|sub)\b[^>]*>", "", text or "")  # inside words
    return re.sub(r"\s+", " ", htmllib.unescape(re.sub(r"<[^>]+>", " ", text))).strip()[:limit]


_TLDS = {"com", "org", "net", "io", "dev", "md", "co", "ai", "app", "me", "info", "edu", "gov", "fm", "sh", "so",
         "tv", "cc", "us", "uk", "de", "fr", "in", "es", "it", "nl", "eu", "jp", "cn", "au", "ca", "br", "ru", "kr",
         "tw", "hk", "sg", "za", "nz", "ch", "at", "be", "se", "no", "fi", "dk", "pl", "cz", "pt", "tr", "forum",
         "community", "social", "club", "site", "online", "tech", "space", "website", "blog", "page", "cloud",
         "host", "today", "world", "life", "news", "am", "to", "gg", "one", "moe", "jobs", "help", "live", "fyi"}


def _host_prefix(query: str) -> tuple[str, str] | None:
    """("forum.example.com", "the rest of the query") when the query starts with a host name, else None."""
    m = re.match(r"(?:https?://)?((?:[\w-]+\.)+[\w-]+)(?:/\S*)?(?:\s+(\S.*))?", query)
    if m and m[1].rsplit(".", 1)[1].lower() in _TLDS:
        return m[1].lower(), m[2] or ""
    return None


def _title_hits(title: str, query: str) -> int:
    """How many query words the title contains, to rank results from several sites against each other."""
    return sum(w in title.lower() for w in set(re.findall(r"[a-z0-9]+", query.lower())))


def _interleave(lists: list, key=None) -> list[dict]:
    """Merge lists that each hold one site's results in relevance order: results whose title has more query
    words (_hits) first, then every site's best match ahead of its next, ties by result[key] (bigger first).
    A failed site (an Exception) is dropped, and so are _hits and key."""
    rows = [(-r.get("_hits", 0), rank, -r.get(key, 0), r) for lst in lists if isinstance(lst, list)
            for rank, r in enumerate(lst)]
    for *_, r in rows:
        r.pop("_hits", None)
        r.pop(key, None)
    return [r for *_, r in sorted(rows, key=lambda row: row[:3])]


async def _site_search(source: str, domain: str, query: str, limit: int, note: str = "via SearXNG") -> list[dict]:
    """A site:-restricted query through the local SearXNG, for sites with no keyless search API of their own.
    SearXNG's engines don't always honour site:, so only results on that domain are kept."""
    hits = await providers.search_searxng(f"site:{domain} {query}", limit * 3, os.environ, 20)
    return [{"source": source, "title": h["title"], "url": h["url"], "snippet": _clean(h["snippet"]),
             "date": h.get("published", ""), "info": note}
            for h in hits if (urlparse(h["url"]).hostname or "").endswith(domain)][:limit]


def _feed_items(content: bytes) -> list[ElementTree.Element]:
    return list(ElementTree.fromstring(content.lstrip(b"\xef\xbb\xbf")).iter("item"))


def _feed_date(item: ElementTree.Element) -> str:
    """An RSS item's pubDate as YYYY-MM-DD (empty when missing or unparseable)."""
    try:
        return parsedate_to_datetime(item.findtext("pubDate") or "").strftime("%Y-%m-%d")
    except ValueError:
        return ""


async def wikipedia(query: str, limit: int) -> list[dict]:
    r = await http(f"https://en.wikipedia.org/w/rest.php/v1/search/page?q={quote(query)}&limit={limit}")
    return [{"source": "wikipedia", "title": p["title"], "url": f"https://en.wikipedia.org/wiki/{quote(p['key'])}",
             "snippet": _clean(p.get("excerpt")), "date": "", "info": p.get("description") or ""}
            for p in r.json().get("pages", [])]


async def hackernews(query: str, limit: int) -> list[dict]:
    r = await http(f"https://hn.algolia.com/api/v1/search?query={quote(query)}&tags=story&hitsPerPage={limit}")
    return [{"source": "hackernews", "title": h.get("title") or "", "url": h.get("url") or
             f"https://news.ycombinator.com/item?id={h['objectID']}",
             "snippet": _clean(h.get("story_text")), "date": (h.get("created_at") or "")[:10],
             "info": f"{h.get('points', 0)} points · {h.get('num_comments', 0)} comments · "
                     f"https://news.ycombinator.com/item?id={h['objectID']}"}
            for h in r.json().get("hits", [])]


async def hackernews_comments(query: str, limit: int) -> list[dict]:
    """Hacker News comments matching the words (Algolia): the comment text and the thread it sits in."""
    r = await http(f"https://hn.algolia.com/api/v1/search?query={quote(query)}&tags=comment&hitsPerPage={limit}")
    return [{"source": "hackernews_comments", "title": f"comment on: {h.get('story_title') or 'a deleted story'}",
             "url": f"https://news.ycombinator.com/item?id={h['objectID']}",
             "snippet": _clean(h.get("comment_text")), "date": (h.get("created_at") or "")[:10],
             "info": f"by {h.get('author')} · thread https://news.ycombinator.com/item?id={h.get('story_id')}"}
            for h in r.json().get("hits", [])]


async def stackoverflow(query: str, limit: int) -> list[dict]:
    r = await http("https://api.stackexchange.com/2.3/search/advanced?order=desc&sort=relevance"
                   f"&site=stackoverflow&pagesize={limit}&q={quote(query)}")
    return [{"source": "stackoverflow", "title": _clean(q["title"]), "url": q["link"], "snippet": "",
             "date": time.strftime("%Y-%m-%d", time.gmtime(q.get("creation_date", 0))),
             "info": f"score {q.get('score', 0)} · {q.get('answer_count', 0)} answers"
                     f"{' · accepted answer' if q.get('accepted_answer_id') else ''} · {', '.join(q.get('tags', [])[:4])}"}
            for q in r.json().get("items", [])]


_SE_SITES = ["superuser", "serverfault", "askubuntu", "unix", "math", "stats", "datascience", "softwareengineering",
             "security", "dba"]
_se_urls: dict[str, str] = {}  # API site parameter -> site_url, from /sites on first use


async def _se_site_urls() -> dict[str, str]:
    if not _se_urls:
        items = (await http("https://api.stackexchange.com/2.3/sites?pagesize=500")).json().get("items", [])
        _se_urls.update({s["api_site_parameter"]: s["site_url"] for s in items})
    return _se_urls


async def stackexchange(query: str, limit: int) -> list[dict]:
    """Questions and answers across the Stack Exchange network: ten sites by default, or one with
    "site:dba query" (any name from /sites). Without a key the API allows 300 requests/day per IP, shared with
    the stackoverflow source; STACKEXCHANGE_KEY (free, from stackapps.com) raises that."""
    urls = await _se_site_urls()
    m = re.match(r"site:([\w.-]+)\s+(.+)", query)
    if m:
        if m[1] not in urls:
            raise ValueError(f"{m[1]!r} is not a Stack Exchange site")
        sites, q = [m[1]], m[2]
    else:
        sites, q = _SE_SITES, query
    key = f"&key={os.environ['STACKEXCHANGE_KEY']}" if os.environ.get("STACKEXCHANGE_KEY") else ""

    async def site_search(site: str) -> list[dict]:
        items = (await http(f"https://api.stackexchange.com/2.3/search/excerpts?order=desc&sort=relevance&site={site}"
                            f"&pagesize={limit}&q={quote(q)}{key}")).json().get("items", [])
        out = []
        for it in items:
            answer = it["item_type"] == "answer"
            kind = (f"answer{', accepted' if it.get('is_accepted') else ''}" if answer
                    else f"{it.get('answer_count', 0)} answers{', has accepted answer' if it.get('has_accepted_answer') else ''}")
            out.append({"source": "stackexchange", "title": ("A: " if answer else "") + _clean(it.get("title", "")),
                        "url": f"{urls[site].rstrip('/')}/{'a' if answer else 'q'}/{it.get('answer_id') if answer else it['question_id']}",
                        "snippet": _clean(it.get("excerpt", "")),
                        "date": time.strftime("%Y-%m-%d", time.gmtime(it.get("creation_date", 0))),
                        "info": " · ".join(x for x in (site, kind, f"score {it.get('score', 0)}",
                                                        ", ".join(it.get("tags", [])[:3])) if x),
                        "_hits": _title_hits(it.get("title", ""), q), "score": it.get("score", 0)})
        return out

    runs = await asyncio.gather(*(site_search(s) for s in sites), return_exceptions=True)
    if all(isinstance(r, Exception) for r in runs):
        raise runs[0]
    return _interleave(runs, "score")[:limit]


async def github(query: str, limit: int) -> list[dict]:
    r = await http(f"https://api.github.com/search/repositories?q={quote(query)}&per_page={limit}",
                   headers={"Accept": "application/vnd.github+json"})
    return [{"source": "github", "title": g["full_name"], "url": g["html_url"], "snippet": _clean(g.get("description")),
             "date": "", "info": f"{g.get('stargazers_count', 0):,} stars · {g.get('language') or '?'} · "
                                 f"last push {(g.get('pushed_at') or '')[:10]}"}
            for g in r.json().get("items", [])]


def _github_headers() -> dict:
    headers = {"Accept": "application/vnd.github+json"}
    token = os.environ.get("GITHUB_TOKEN")  # without one: 10 searches a minute, 60 other requests an hour
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


async def github_issues(query: str, limit: int) -> list[dict]:
    """Issues and pull requests; GitHub's own query syntax works (repo:owner/name is:pr is:open label:bug)."""
    r = await http(f"https://api.github.com/search/issues?q={quote(query)}&per_page={limit}", headers=_github_headers())
    return [{"source": "github_issues", "title": f"{it['repository_url'].split('/repos/')[-1]}#{it['number']}: {_clean(it['title'])}",
             "url": it["html_url"], "snippet": _clean(it.get("body") or ""), "date": (it.get("created_at") or "")[:10],
             "info": " · ".join(x for x in ("PR" if it.get("pull_request") else "issue", it["state"],
                                            f"{it['comments']} comments", (it.get("user") or {}).get("login", ""),
                                            ", ".join(l["name"] for l in it.get("labels", [])[:4])) if x)}
            for it in r.json().get("items", [])]


async def github_releases(query: str, limit: int) -> list[dict]:
    """Releases of "owner/repo", or of the top repository a plain search finds."""
    headers = _github_headers()
    repo = query.strip() if re.fullmatch(r"[\w.-]+/[\w.-]+", query.strip()) else next(
        (g["full_name"] for g in (await http(f"https://api.github.com/search/repositories?q={quote(query)}&per_page=1",
                                               headers=headers)).json().get("items", [])), "")
    if not repo:
        return []
    r = await http(f"https://api.github.com/repos/{repo}/releases?per_page={limit}", headers=headers)
    return [{"source": "github_releases", "title": f"{repo} {rel['tag_name']}" + (" (prerelease)" if rel.get("prerelease") else ""),
             "url": rel["html_url"], "snippet": _clean(rel.get("body") or "", 400),
             "date": (rel.get("published_at") or rel.get("created_at") or "")[:10],
             "info": " · ".join(x for x in (rel["name"] if rel.get("name") != rel["tag_name"] else "",
                                            f"by {rel['author']['login']}" if rel.get("author") else "",
                                            f"{len(rel['assets'])} assets" if rel.get("assets") else "") if x)}
            for rel in r.json()]


async def openreview(query: str, limit: int) -> list[dict]:
    r = await http(f"https://api2.openreview.net/notes/search?term={quote(query)}&limit={limit * 2}&source=forum")
    out = []
    for n in r.json().get("notes", []):
        c = n.get("content", {})
        title = (c.get("title") or {}).get("value")
        if not title:
            continue  # reviews and comments, not papers
        out.append({"source": "openreview", "title": title, "url": f"https://openreview.net/forum?id={n['forum']}",
                    "snippet": _clean((c.get("abstract") or {}).get("value")),
                    "date": time.strftime("%Y-%m-%d", time.gmtime((n.get("pdate") or n.get("cdate") or 0) / 1000)),
                    "info": (c.get("venue") or {}).get("value", "")})
    return out[:limit]


async def huggingface_papers(query: str, limit: int) -> list[dict]:
    r = await http(f"https://huggingface.co/api/papers/search?q={quote(query)}")
    return [{"source": "hf-papers", "title": _clean(p["title"]), "url": f"https://huggingface.co/papers/{p['id']}",
             "snippet": _clean(p.get("summary")), "date": (p.get("publishedAt") or "")[:10],
             "info": f"arXiv {p['id']} · {p.get('upvotes', 0)} upvotes"
                     + (f" · code {p['githubRepo']}" if p.get("githubRepo") else "")}
            for p in (x["paper"] for x in r.json()[:limit])]


async def huggingface_models(query: str, limit: int) -> list[dict]:
    r = await http(f"https://huggingface.co/api/models?search={quote(query)}&sort=downloads&limit={limit}")
    return [{"source": "hf-models", "title": m["id"], "url": f"https://huggingface.co/{m['id']}", "snippet": "",
             "date": "", "info": f"{m.get('downloads', 0):,} downloads · {m.get('likes', 0)} likes · "
                                 f"{m.get('pipeline_tag') or ''}"}
            for m in r.json()]


async def lemmy(query: str, limit: int) -> list[dict]:
    r = await http(f"https://lemmy.world/api/v3/search?q={quote(query)}&type_=Posts&sort=TopAll&limit={limit}",
                   timeout=25)  # lemmy.world's search is slow
    return [{"source": "lemmy", "title": p["post"]["name"], "url": p["post"]["ap_id"],
             "snippet": _clean(p["post"].get("body")), "date": p["post"].get("published", "")[:10],
             "info": f"c/{p['community']['name']} · score {p['counts'].get('score', 0)} · "
                     f"{p['counts'].get('comments', 0)} comments" + (f" · links {p['post']['url']}" if p["post"].get("url") else "")}
            for p in r.json().get("posts", [])]


async def packages(query: str, limit: int) -> list[dict]:
    """npm, crates.io, Maven Central, Docker Hub and Go search, plus PyPI when the query is an exact package name."""
    async def pypi():
        try:
            info = (await http(f"https://pypi.org/pypi/{quote(query.strip())}/json")).json()["info"]
        except Exception:  # noqa: BLE001 - PyPI has no search API; only exact names resolve
            return []
        return [{"source": "pypi", "title": f"{info['name']} {info['version']}", "url": info.get("project_url") or
                 f"https://pypi.org/project/{info['name']}/", "snippet": _clean(info.get("summary")), "date": "",
                 "info": f"requires python {info.get('requires_python') or '?'}"}]

    async def npm():
        r = await http(f"https://registry.npmjs.org/-/v1/search?text={quote(query)}&size={limit}")
        return [{"source": "npm", "title": f"{o['package']['name']} {o['package'].get('version', '')}",
                 "url": f"https://www.npmjs.com/package/{o['package']['name']}",
                 "snippet": _clean(o["package"].get("description")), "date": o["package"].get("date", "")[:10],
                 "info": f"{o.get('downloads', {}).get('monthly', '?')} downloads/month"}
                for o in r.json().get("objects", [])]

    async def crates():
        r = await http(f"https://crates.io/api/v1/crates?q={quote(query)}&per_page={limit}",
                       headers={"User-Agent": "web-search-mcp (personal research tool)"})
        return [{"source": "crates", "title": f"{c['name']} {c.get('max_version', '')}",
                 "url": f"https://crates.io/crates/{c['name']}", "snippet": _clean(c.get("description")),
                 "date": (c.get("updated_at") or "")[:10], "info": f"{c.get('downloads', 0):,} downloads"}
                for c in r.json().get("crates", [])]
    async def maven():
        r = await http(f"https://search.maven.org/solrsearch/select?q={quote(query)}&rows={limit}&wt=json")
        return [{"source": "maven", "title": f"{d['id']} {d.get('latestVersion', '')}",
                 "url": f"https://central.sonatype.com/artifact/{d['g']}/{d['a']}", "snippet": "",
                 "date": time.strftime("%Y-%m-%d", time.gmtime(d["timestamp"] / 1000)) if d.get("timestamp") else "",
                 "info": f"{d.get('versionCount', '?')} versions"}
                for d in r.json()["response"]["docs"]]

    async def docker():
        r = await http(f"https://hub.docker.com/v2/search/repositories/?query={quote(query)}&page_size={limit}")
        return [{"source": "dockerhub", "title": x["repo_name"] + (" (official)" if x.get("is_official") else ""),
                 "url": "https://hub.docker.com/" + (f"_/{x['repo_name']}" if "/" not in x["repo_name"]
                                                     else f"r/{x['repo_name']}"),
                 "snippet": _clean(x.get("short_description")), "date": "",
                 "info": f"{x.get('pull_count', 0):,} pulls, {x.get('star_count', 0)} stars"}
                for x in r.json().get("results", [])]

    async def golang():
        html = (await http(f"https://pkg.go.dev/search?q={quote(query)}&m=package")).text
        out = []
        for block in html.split('<div class="SearchSnippet"')[1:limit + 1]:
            path = re.search(r'data-clicked-package="([^"]+)"', block)
            if not path:
                continue
            synopsis = re.search(r'data-test-id="snippet-synopsis">\s*(.*?)\s*</p>', block, re.S)
            version = re.search(r"<strong>(v[^<]+)</strong> published on", block)
            imported = re.search(r"Imported by </span><strong>([^<]+)</strong>", block)
            out.append({"source": "go", "title": f"{path[1]} {version[1] if version else ''}".strip(),
                        "url": f"https://pkg.go.dev/{path[1]}", "snippet": _clean(synopsis[1]) if synopsis else "",
                        "date": "", "info": f"imported by {imported[1]}" if imported else ""})
        return out
    runs = await asyncio.gather(pypi(), npm(), crates(), maven(), docker(), golang(), return_exceptions=True)
    return [r for run in runs if isinstance(run, list) for r in run]


# property -> label, for the compact fact line rendered per wikidata entity
_WD_CLAIMS = {"P31": "instance of", "P17": "country", "P571": "inception", "P112": "founded by",
              "P169": "CEO", "P856": "website", "P1082": "population", "P569": "born",
              "P570": "died", "P106": "occupation"}


def _wd_value(claim: dict, labels: dict) -> str | None:
    snak = claim.get("mainsnak", {}).get("datavalue", {})
    kind, value = snak.get("type"), snak.get("value")
    if kind == "wikibase-entityid":
        return labels.get(value["id"], value["id"])
    if kind == "time":
        return (value.get("time") or "").lstrip("+").split("T")[0]
    if kind == "quantity":
        return value.get("amount", "").lstrip("+")
    if kind == "string":
        return value
    return None


async def wikidata(query: str, limit: int) -> list[dict]:
    hits = (await http("https://www.wikidata.org/w/api.php?action=wbsearchentities&format=json"
                       f"&language=en&limit={limit}&search={quote(query)}")).json().get("search", [])
    if not hits:
        return []
    ids = "|".join(h["id"] for h in hits)
    entities = (await http(f"https://www.wikidata.org/w/api.php?action=wbgetentities&format=json"
                           f"&ids={ids}&props=labels|descriptions|claims&languages=en")).json().get("entities", {})
    ref_ids = {v["mainsnak"]["datavalue"]["value"]["id"]
              for ent in entities.values() for pid in _WD_CLAIMS
              for v in ent.get("claims", {}).get(pid, [])
              if v.get("mainsnak", {}).get("datavalue", {}).get("type") == "wikibase-entityid"}
    labels = {}
    if ref_ids:
        ref_entities = (await http("https://www.wikidata.org/w/api.php?action=wbgetentities&format=json"
                                   f"&ids={'|'.join(ref_ids)}&props=labels&languages=en")).json().get("entities", {})
        labels = {rid: (e.get("labels", {}).get("en", {}).get("value") or rid) for rid, e in ref_entities.items()}
    out = []
    for h in hits:
        ent = entities.get(h["id"], {})
        facts = []
        for pid, label in _WD_CLAIMS.items():
            for claim in ent.get("claims", {}).get(pid, [])[:1]:
                v = _wd_value(claim, labels)
                if v:
                    facts.append(f"{label}: {v}")
        out.append({"source": "wikidata", "title": h.get("label", h["id"]),
                    "url": f"https://www.wikidata.org/wiki/{h['id']}",
                    "snippet": h.get("description", ""), "date": "", "info": " · ".join(facts[:6])})
    return out[:limit]


# ---------------------------------------------------------------- domain-specific

class SkipSource(Exception):
    """A source that cannot run without an optional key. It is reported as skipped, not failed:
    the other sources still answer the query."""


async def clinicaltrials(query: str, limit: int) -> list[dict]:
    r = await http(f"https://clinicaltrials.gov/api/v2/studies?query.term={quote(query)}&pageSize={limit}"
                   "&fields=NCTId,BriefTitle,OverallStatus,Phase,StartDate,LeadSponsorName,Condition")
    out = []
    for s in r.json().get("studies", []):
        p = s["protocolSection"]
        ident, status = p.get("identificationModule", {}), p.get("statusModule", {})
        sponsor = p.get("sponsorCollaboratorsModule", {}).get("leadSponsor", {})
        phases = p.get("designModule", {}).get("phases", [])
        out.append({"source": "clinicaltrials", "title": ident.get("briefTitle", ""),
                    "url": f"https://clinicaltrials.gov/study/{ident['nctId']}",
                    "snippet": ", ".join(p.get("conditionsModule", {}).get("conditions", [])[:3]),
                    "date": (status.get("startDateStruct", {}).get("date") or "")[:10],
                    "info": " · ".join(x for x in (status.get("overallStatus"), "/".join(phases),
                                                   sponsor.get("name")) if x)})
    return out


async def openfda(query: str, limit: int) -> list[dict]:
    """FDA drug labels: indications, warnings, manufacturer. Matches by brand, generic or
    active-ingredient name."""
    q = f'(openfda.brand_name:"{query}" OR openfda.generic_name:"{query}" OR openfda.substance_name:"{query}")'
    r = await http(f"https://api.fda.gov/drug/label.json?search={quote(q)}&limit={limit}")
    out = []
    for d in r.json().get("results", []):
        info = d.get("openfda", {})
        title = (info.get("brand_name") or info.get("generic_name") or [query])[0]
        effective = d.get("effective_time") or ""  # YYYYMMDD, no dashes
        out.append({"source": "openfda", "title": title,
                    "url": f"https://dailymed.nlm.nih.gov/dailymed/drugInfo.cfm?setid={d.get('set_id', '')}",
                    "snippet": _clean((d.get("indications_and_usage") or [""])[0]),
                    "date": f"{effective[:4]}-{effective[4:6]}-{effective[6:8]}" if len(effective) == 8 else "",
                    "info": " · ".join(x for x in ((info.get("generic_name") or [""])[0],
                                                   (info.get("manufacturer_name") or [""])[0]) if x)})
    return out


async def courtlistener(query: str, limit: int) -> list[dict]:
    """US case law search. Needs COURTLISTENER_TOKEN (free account at courtlistener.com): since late 2026
    the search API refuses anonymous requests. Without the key the source is skipped, not failed."""
    headers = {"Accept": "application/json"}  # DRF serves an HTML browsable page for Chrome's default Accept
    token = os.environ.get("COURTLISTENER_TOKEN")
    if not token:
        raise SkipSource("needs a free key (COURTLISTENER_TOKEN, free at courtlistener.com/sign-in; "
                         "setup(action='connect', source='courtlistener'))")
    headers["Authorization"] = f"Token {token}"
    r = await http(f"https://www.courtlistener.com/api/rest/v4/search/?q={quote(query)}&type=o",
                   headers=headers, timeout=20)
    out = []
    for c in r.json().get("results", [])[:limit]:
        opinion = (c.get("opinions") or [{}])[0]
        out.append({"source": "courtlistener", "title": c.get("caseName", ""),
                    "url": f"https://www.courtlistener.com{c.get('absolute_url', '')}",
                    "snippet": _clean(opinion.get("snippet")), "date": (c.get("dateFiled") or "")[:10],
                    "info": " · ".join(x for x in (c.get("court"), ", ".join(c.get("citation") or [])) if x)})
    return out


async def patents(query: str, limit: int) -> list[dict]:
    """US patent applications via USPTO's Open Data Portal, which replaced the old keyless
    PatentsView API. Needs a free key from data.uspto.gov (USPTO_ODP_API_KEY); skipped without one."""
    key = os.environ.get("USPTO_ODP_API_KEY")
    if not key:
        return []
    try:
        r = await http(f"https://api.uspto.gov/api/v1/patent/applications/search?q={quote(query)}&limit={limit}",
                       headers={"X-API-KEY": key})
    except RuntimeError as e:
        if "HTTP 404" in str(e):  # ODP's answer to a valid query with no matches
            return []
        raise
    out = []
    for a in r.json().get("patentFileWrapperDataBag", [])[:limit]:
        meta = a.get("applicationMetaData", {})
        num = a.get("applicationNumberText", "")
        granted = meta.get("patentNumber")  # bare digits; Google Patents wants the US prefix
        published = meta.get("earliestPublicationNumber") or (f"US{granted}" if granted else "")
        url = (f"https://patents.google.com/patent/{published}" if published
               else f"https://data.uspto.gov/patent-file-wrapper/search/details/{num}/application-data")
        out.append({"source": "patents", "title": meta.get("inventionTitle", ""), "url": url, "snippet": "",
                    "date": meta.get("filingDate", ""),
                    "info": " · ".join(x for x in (meta.get("applicationStatusDescriptionText"),
                                                   (meta.get("firstInventorName") or "")) if x)})
    return out


# ---------------------------------------------------------------- India

async def datagovin(query: str, limit: int) -> list[dict]:
    """Datasets in India's open data catalogue (data.gov.in): title, ministry, sector, format. The
    site's own public search; fetching the rows themselves needs a free key from data.gov.in."""
    r = await http(f"https://www.data.gov.in/backend/dmspublic/v1/search?limit={limit}&offset=0"
                   f"&filters%5Btitle%5D={quote(query)}", timeout=25)
    out = []
    for row in r.json().get("data", {}).get("rows", [])[:limit]:
        field = {k: (v[0] if isinstance(v, list) and v else v) for k, v in row.items()}  # fields are one-item lists
        end = field.get("data_time_period_to")
        out.append({"source": "datagovin", "title": _clean(str(field.get("title", ""))),
                    "url": f"https://www.data.gov.in{field.get('node_alias', '')}", "snippet": "",
                    "date": time.strftime("%Y-%m-%d", time.gmtime(end)) if isinstance(end, int) else "",
                    "info": " · ".join(x for x in (", ".join(row.get("catalog_resource_ministry") or [])[:80],
                                                   ", ".join(row.get("sector") or [])[:60],
                                                   str(field.get("file_format") or "")) if x)})
    return out


async def rbi(query: str, limit: int) -> list[dict]:
    """Reserve Bank of India press releases (this month's, from its listing page) and its ten
    latest notifications, kept when the title shares a word with the query."""
    def words(text: str) -> set[str]:
        return {w for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) > 2}

    async def press_releases() -> list[dict]:
        page = (await http("https://www.rbi.org.in/Scripts/BS_PressReleaseDisplay.aspx", timeout=25)).text
        rows = []
        for day_block in page.split('<table class="tablebg"')[1:]:
            day = re.search(r"tableheader[^>]*><b>([A-Z][a-z]{2} \d{2}, \d{4})", day_block)
            date = time.strftime("%Y-%m-%d", time.strptime(day.group(1), "%b %d, %Y")) if day else ""
            for prid, title in re.findall(r"href=BS_PressReleaseDisplay\.aspx\?prid=(\d+)>(.*?)</a>", day_block):
                rows.append({"title": _clean(title), "date": date, "info": "RBI press release",
                             "url": f"https://www.rbi.org.in/scripts/BS_PressReleaseDisplay.aspx?prid={prid}"})
        return rows

    async def notifications() -> list[dict]:
        feed = ElementTree.fromstring((await http("https://www.rbi.org.in/notifications_rss.xml")).content.lstrip(b"\xef\xbb\xbf"))
        return [{"title": _clean(item.findtext("title") or ""), "url": (item.findtext("link") or "").strip(),
                 "date": time.strftime("%Y-%m-%d", parsedate(item.findtext("pubDate") or "") or ()) if item.findtext("pubDate") else "",
                 "info": "RBI notification"} for item in feed.iter("item")]

    runs = await asyncio.gather(press_releases(), notifications(), return_exceptions=True)
    rows = [row for run in runs if isinstance(run, list) for row in run]
    if not rows and isinstance(runs[0], Exception):
        raise runs[0]
    want = words(query)
    hits = sorted((r for r in rows if want & words(r["title"])), key=lambda r: -len(want & words(r["title"])))
    return [{"source": "rbi", "snippet": "", **r} for r in hits[:limit]]


async def indiankanoon(query: str, limit: int) -> list[dict]:
    """Indian case law and statutes (Supreme Court, High Courts, tribunals, Acts), scraped from
    Indian Kanoon's search page. Each result shows the matched text and how often it is cited."""
    try:  # plain client first (it once refused the browser fingerprint); the site now also puts a Cloudflare check in front
        async with httpx.AsyncClient(timeout=25, headers={"User-Agent": _UA}) as client:
            resp = await client.get(f"https://indiankanoon.org/search/?formInput={quote(query)}")
        resp.raise_for_status()
        h = resp.text
    except httpx.HTTPStatusError:
        h = (await html_page(f"https://indiankanoon.org/search/?formInput={quote(query)}", "result_title", timeout=25)).text
    out = []
    for block in h.split('<article class="result"')[1:limit + 1]:
        link = re.search(r'result_title">\s*<a href="/(?:doc|docfragment)/(\d+)/[^"]*">(.*?)</a>', block, re.DOTALL)
        if not link:
            continue
        headline = re.search(r'<div class="headline">(.*?)</div>', block, re.DOTALL)
        source = re.search(r'class="docsource">(.*?)</span>', block, re.DOTALL)
        cited = re.search(r"Cited by (\d+)", block)
        out.append({"source": "indiankanoon", "title": _clean(link.group(2)),
                    "url": f"https://indiankanoon.org/doc/{link.group(1)}/", "date": "",
                    "snippet": _clean(headline.group(1) if headline else "", 260),
                    "info": " · ".join(x for x in (_clean(source.group(1)) if source else "",
                                                   f"cited by {cited.group(1)}" if cited else "") if x)})
    return out



# ---------------------------------------------------------------- forums, newsletters, docs, podcasts

_DISCOURSE = ["discuss.python.org", "discourse.julialang.org", "forum.obsidian.md", "community.openai.com",
              "discuss.pytorch.org", "forums.swift.org", "discuss.huggingface.co", "community.home-assistant.io",
              "forum.cursor.com"]


async def discourse(query: str, limit: int) -> list[dict]:
    """Discourse forums: "forum.example.com query" searches that forum, otherwise nine big public ones in
    parallel; one result per topic, linking the post that matched."""
    host = _host_prefix(query)
    hosts, q = ([host[0]], host[1]) if host else (_DISCOURSE, query)

    async def forum(host: str) -> list[dict]:
        d = (await http(f"https://{host}/search.json?q={quote(q)}", timeout=20)).json()
        topics = {t["id"]: t for t in d.get("topics", [])}
        out, seen = [], set()
        for p in d.get("posts", []):
            t = topics.get(p["topic_id"])
            if not t or t["id"] in seen:
                continue  # several posts of one topic: keep the best-ranked
            seen.add(t["id"])
            out.append({"source": "discourse", "title": _clean(t["title"]),
                        "url": f"https://{host}/t/{t['slug']}/{t['id']}" + (f"/{p['post_number']}" if p.get("post_number", 1) > 1 else ""),
                        "snippet": _clean(p.get("blurb") or ""), "date": (p.get("created_at") or "")[:10],
                        "info": " · ".join(x for x in (host, f"{t.get('posts_count', 0)} posts", f"{p.get('like_count', 0)} likes",
                                                       f"u/{p.get('username', '')}",
                                                       ", ".join(x["name"] if isinstance(x, dict) else x
                                                                 for x in (t.get("tags") or []))[:40]) if x),
                        "_hits": _title_hits(t["title"], q), "likes": p.get("like_count", 0)})
        return out

    runs = await asyncio.gather(*(forum(h) for h in hosts), return_exceptions=True)
    if all(isinstance(r, Exception) for r in runs):
        raise runs[0]
    return _interleave(runs, "likes")[:limit]


def _lobster_comments(tree: list) -> list[dict]:
    """Every comment of a Lobsters story, nested or not."""
    return [c for top in tree for c in [top, *_lobster_comments(top.get("children", []))]]


async def lobsters(query: str, limit: int) -> list[dict]:
    """Lobste.rs stories that match the query (through SearXNG: its own search page sits behind a bot
    challenge), the first three with their top-scoring comments from the story JSON."""
    out = await _site_search("lobsters", "lobste.rs", query, limit)

    async def with_comments(r: dict) -> dict:
        short_id = re.search(r"/s/([a-z0-9]+)(?:/|$)", r["url"])[1]
        story = (await http(f"https://lobste.rs/s/{short_id}.json", timeout=20)).json()
        top = sorted(_lobster_comments(story["comments"]), key=lambda c: -c["score"])[:3]
        r.update(date=(story.get("created_at") or "")[:10],
                 info=f"{story.get('score', 0)} points · {story.get('comment_count', 0)} comments"
                      f" · {', '.join(story.get('tags', []))}",
                 snippet=(_clean(story.get("description") or "", 200) + "".join(
                     f"\n  {c['commenting_user']} ({c['score']}): {_clean(c.get('comment_plain') or '', 200)}" for c in top)).lstrip())
        return r

    for i, run in enumerate(await asyncio.gather(*(with_comments(r) for r in out[:3]), return_exceptions=True)):
        if isinstance(run, dict):
            out[i] = run
    return out


_4CHAN = ["g", "sci", "biz", "tv", "v", "lit", "fit", "diy", "out", "ck"]


async def fourchan(query: str, limit: int) -> list[dict]:
    """Threads on ten boards whose subject or opening post has every query word, busiest first. One catalog
    request per board, which at a.4cdn.org's one-request-per-second rule takes about ten seconds."""
    words = re.findall(r"[a-z0-9]+", query.lower())
    if not words:
        return []
    pattern = re.compile("".join(rf"(?=.*\b{re.escape(w)}\b)" for w in words))  # every word, as a whole word

    async def board(b: str) -> list[dict]:
        out = []
        for page in (await http(f"https://a.4cdn.org/{b}/catalog.json", timeout=25)).json():
            for t in page["threads"]:
                if not pattern.search(f"{t.get('sub', '')} {t.get('com', '')}".lower()):
                    continue
                out.append({"source": "fourchan", "title": _clean(t.get("sub") or t.get("com") or "", 120),
                            "url": f"https://boards.4chan.org/{b}/thread/{t['no']}",
                            "snippet": _clean(t.get("com") or ""),
                            "date": time.strftime("%Y-%m-%d", time.gmtime(t.get("time", 0))),
                            "info": f"/{b}/ · {t.get('replies', 0)} replies · {t.get('images', 0)} images",
                            "replies": t.get("replies", 0)})
        return out

    runs = await asyncio.gather(*(board(b) for b in _4CHAN), return_exceptions=True)
    if all(isinstance(r, Exception) for r in runs):
        raise runs[0]
    out = sorted((r for run in runs if isinstance(run, list) for r in run), key=lambda r: -r["replies"])
    for r in out:
        del r["replies"]
    return out[:limit]


_CONTENT = "{http://purl.org/rss/1.0/modules/content/}encoded"


def _medium_snippet(item: ElementTree.Element) -> str:
    """The teaser: medium-feed-snippet from the feed's description (a mini-page), else the description, else
    the start of the full article in content:encoded (user feeds carry no description)."""
    description = item.findtext("description") or ""
    m = re.search(r'medium-feed-snippet">(.*?)</p>', description, re.DOTALL)
    return _clean(m[1] if m else description or item.findtext(_CONTENT) or "")


async def medium(query: str, limit: int) -> list[dict]:
    """Medium posts: "tag:x" or "#x" reads the tag's feed, "@user" the user's, a bare word is tried as a
    publication and then as a tag; anything else is a site:medium.com search through SearXNG."""
    q = query.strip()
    if q.startswith(("tag:", "#")):
        feeds = [f"https://medium.com/feed/tag/{quote(q[4:] if q.startswith('tag:') else q[1:])}"]
    elif q.startswith("@"):
        feeds = [f"https://medium.com/feed/@{quote(q[1:])}"]
    elif re.fullmatch(r"[\w-]+", q):
        feeds = [f"https://medium.com/feed/{quote(q)}", f"https://medium.com/feed/tag/{quote(q)}"]
    else:
        feeds = []
    for feed in feeds:
        try:
            items = _feed_items((await http(feed, timeout=20)).content)
        except RuntimeError as e:
            if "HTTP 404" not in str(e):
                raise
            continue  # no such publication or tag: try the next form, then SearXNG
        return [{"source": "medium", "title": _clean(it.findtext("title") or ""),
                 "url": (it.findtext("link") or "").split("?")[0], "snippet": _medium_snippet(it),
                 "date": _feed_date(it),
                 "info": " · ".join(x for x in (it.findtext("{http://purl.org/dc/elements/1.1/}creator") or "",
                                                ", ".join(c.text for c in it.findall("category") if c.text)[:40]) if x)}
                for it in items[:limit]]
    return await _site_search("medium", "medium.com", q, limit)


async def substack(query: str, limit: int) -> list[dict]:
    """Substack: "name.substack.com [words]" reads that publication's feed, kept to the posts with those words;
    anything else is a site:substack.com search through SearXNG (its search API answers nothing without a login)."""
    host = _host_prefix(query)
    if not host:
        return await _site_search("substack", "substack.com", query, limit)
    want = set(re.findall(r"[a-z0-9]+", host[1].lower()))
    try:
        content = (await http(f"https://{host[0]}/feed", timeout=20)).content
    except RuntimeError as e:
        if "HTTP 404" not in str(e) or host[0].startswith("www."):
            raise
        content = (await http(f"https://www.{host[0]}/feed", timeout=20)).content  # custom domains live at www.
    out = []
    for it in _feed_items(content):
        text = f"{it.findtext('title') or ''} {it.findtext('description') or ''}".lower()
        if want and not want & set(re.findall(r"[a-z0-9]+", text)):
            continue
        out.append({"source": "substack", "title": _clean(it.findtext("title") or ""), "url": it.findtext("link") or "",
                    "snippet": _clean(it.findtext("description") or ""), "date": _feed_date(it),
                    "info": " · ".join(x for x in (it.findtext("{http://purl.org/dc/elements/1.1/}creator") or "", host[0]) if x)})
    return out[:limit]


async def producthunt(query: str, limit: int) -> list[dict]:
    """Product Hunt: the GraphQL API with PRODUCTHUNT_TOKEN (a developer token from its API dashboard);
    without one, a site:producthunt.com search through SearXNG."""
    token = os.environ.get("PRODUCTHUNT_TOKEN")
    if not token:
        return await _site_search("producthunt", "producthunt.com", query, limit, "via SearXNG (no PRODUCTHUNT_TOKEN)")
    d = (await http("https://api.producthunt.com/v2/api/graphql", timeout=20, headers={"Authorization": f"Bearer {token}"},
                    json_body={"query": "{ posts(search: $q, first: $n, order: RANKING) { edges { node { name tagline "
                                          "description url votesCount commentsCount createdAt } } } }",
                               "variables": {"q": query, "n": limit}})).json()
    if d.get("errors"):
        raise RuntimeError("; ".join(e.get("message", "") for e in d["errors"])[:200])
    return [{"source": "producthunt", "title": f"{p['name']}: {p['tagline']}", "url": p["url"],
             "snippet": _clean(p.get("description") or ""), "date": (p.get("createdAt") or "")[:10],
             "info": f"{p.get('votesCount', 0):,} upvotes · {p.get('commentsCount', 0)} comments"}
            for p in (e["node"] for e in d["data"]["posts"]["edges"])]


async def devdocs(query: str, limit: int) -> list[dict]:
    """Developer docs: MDN's search API (Web APIs, JavaScript, CSS, HTML) and Read the Docs-hosted
    documentation through SearXNG (RTD's own search API returns nothing without a login), interleaved."""
    async def mdn() -> list[dict]:
        docs = (await http(f"https://developer.mozilla.org/api/v1/search?q={quote(query)}&limit={limit}")).json().get("documents", [])
        return [{"source": "devdocs", "title": _clean(d["title"]), "url": "https://developer.mozilla.org" + d["mdn_url"],
                 "snippet": _clean(" … ".join((d.get("highlight") or {}).get("body") or []) or d.get("summary") or ""),
                 "date": "", "info": f"MDN ({d.get('locale', '')})"} for d in docs]
    runs = await asyncio.gather(mdn(), _site_search("devdocs", "readthedocs.io", query, limit, "Read the Docs, via SearXNG"),
                                return_exceptions=True)
    if all(isinstance(r, Exception) for r in runs):
        raise runs[0]
    return _interleave(runs)[:limit]


async def podcasts(query: str, limit: int) -> list[dict]:
    """Podcast episodes (iTunes Search API): the show and the episode, with the feed URL that
    podcast_transcript takes. iTunes asks for about 20 searches a minute at most."""
    r = await http(f"https://itunes.apple.com/search?media=podcast&entity=podcastEpisode&term={quote(query)}&limit={limit}")
    out = []
    for e in r.json().get("results", []):
        mins = round((e.get("trackTimeMillis") or 0) / 60000)
        out.append({"source": "podcasts", "title": f"{e.get('collectionName', '')}: {e.get('trackName', '')}",
                    "url": (e.get("trackViewUrl") or "").split("&uo=")[0],
                    "snippet": _clean(e.get("shortDescription") or e.get("description") or ""),
                    "date": (e.get("releaseDate") or "")[:10],
                    "info": " · ".join(x for x in (e.get("artistName"), f"{mins} min" if mins else "",
                                                    f"feed {e.get('feedUrl', '')}") if x)})
    return out


_PODCAST_NS = "{https://podcastindex.org/namespace/1.0}"


def _episode_item(items: list, keys: list[str]) -> ElementTree.Element | None:
    """The feed item whose title contains, or whose guid or audio URL equals, any of keys (case-insensitive)."""
    for it in items:
        enclosure = it.find(".//enclosure")
        title = (it.findtext("title") or "").lower()
        ids = ((it.findtext("guid") or "").strip().lower(), (enclosure.get("url") or "").lower() if enclosure is not None else "")
        if any(k in title or k in ids for k in keys):
            return it
    return None


def _timed(segments: list[tuple[float, str]]) -> str:
    """(start seconds, text) pairs as running text with a [m:ss] mark about every 30 seconds."""
    lines, next_mark = [], 0.0
    for start, text in segments:
        if start >= next_mark:
            lines.append(f"\n[{int(start // 60)}:{int(start % 60):02d}]")
            next_mark = start + 30
        lines.append(text)
    return " ".join(lines).strip()


def _cues(text: str) -> list[tuple[float, str]]:
    """(start seconds, spoken text) of each cue in an SRT or WebVTT transcript."""
    cues = []
    for block in re.split(r"\n\s*\n", text):
        lines = block.split("\n")
        at = next((i for i, l in enumerate(lines) if "-->" in l), None)
        m = re.match(r"(\d+):(\d{1,2}):(\d{2})[.,](\d+)", lines[at]) if at is not None else None
        if not m:
            continue  # the WEBVTT header, NOTE blocks, or text that is no cue
        spoken = htmllib.unescape(re.sub(r"<[^>]+>", "", re.sub(r"<br\s*/?>", " ", " ".join(lines[at + 1:])))).strip()  # drops <v Speaker> tags
        if spoken:
            cues.append((int(m[1]) * 3600 + int(m[2]) * 60 + int(m[3]) + int(m[4]) / 1000, spoken))
    return cues


def _json_segments(data) -> list[tuple[float, str]]:
    """(start seconds, text) from the JSON transcript layouts in use: Podcast Index (segments[].startTime/body),
    whisper.cpp (transcription[].offsets.from/text, in ms) and Deepgram-style (utterances[].start/transcript)."""
    if isinstance(data, dict):
        if isinstance(data.get("transcript") or data.get("text"), str):
            return [(0, data.get("transcript") or data.get("text"))]
        data = data.get("segments") or data.get("utterances") or data.get("transcription") \
            or (data.get("results") or {}).get("utterances") or []
    out = []
    for s in data if isinstance(data, list) else []:
        if isinstance(s, str):
            out.append((0, s))
            continue
        text = s.get("body") or s.get("text") or s.get("transcript") or ""
        start = (s.get("offsets") or {}).get("from") or s.get("startTime") or s.get("start") or 0
        if text:
            out.append((float(start) / (1000 if "offsets" in s else 1), text))
    return out


def _html_text(html: str) -> str:
    """A transcript served as HTML: paragraphs kept, <time> stamps turned into [mm:ss] marks."""
    html = re.sub(r"<time[^>]*>(.*?)</time>", r" [\1]", html, flags=re.DOTALL)
    html = re.sub(r"</?(?:p|div|li|h\d|br)\b[^>]*>", "\n", html)
    return re.sub(r"[ \t]+", " ", htmllib.unescape(re.sub(r"<[^>]+>", "", html))).strip()


async def podcast_transcript(feed: str, episode: str = "") -> str:
    """Transcript of one episode of a podcast feed, the newest when episode is "": from the feed's
    <podcast:transcript> tag (VTT, SRT, JSON, HTML or text) when it has one, otherwise the audio is transcribed
    locally with Whisper (transcribe.py, minutes of CPU). episode is text from the episode's title or its audio
    URL; feed may also be an Apple Podcasts link to one episode. Timed formats keep a [m:ss] mark about every
    30 seconds."""
    m = re.search(r"podcasts\.apple\.com/.*?[?&]i=(\d+)", feed)
    if m and (show := re.search(r"/id(\d+)", feed)):  # Apple's link to one episode: the show's lookup gives its feed, guid and title
        d = (await http(f"https://itunes.apple.com/lookup?id={show[1]}&entity=podcastEpisode&limit=200")).json()
        hit = next((x for x in d.get("results", []) if x.get("trackId") == int(m[1])), None)
        if not hit:
            raise ValueError("Apple lists only a show's 200 newest episodes; pass the feed URL and episode title instead")
        feed, keys = hit["feedUrl"], [str(hit.get(k) or "").lower() for k in ("episodeGuid", "trackName", "episodeUrl")]
    else:
        keys = [episode.lower()]
    items = _feed_items((await http(feed, timeout=25)).content)
    item = _episode_item(items, keys) if any(keys) else items[0]
    if item is None:
        raise ValueError(f"no episode of {feed} matches {episode!r}")
    enclosure = item.find(".//enclosure")
    audio = enclosure.get("url") if enclosure is not None else ""
    tag = item.find(_PODCAST_NS + "transcript")
    if tag is None or not tag.get("url"):
        if not audio:
            raise ValueError("the episode has neither a transcript tag nor an audio file")
        return "(no transcript tag; transcribed locally with Whisper)\n" + _timed(await transcribe.transcribe(audio))
    text = (await http(tag.get("url"), timeout=30)).text
    kind = (tag.get("type") or "").lower()
    if "json" in kind:
        segments = _json_segments(json.loads(text))
    elif text.lstrip().startswith("WEBVTT") or "srt" in kind or "subrip" in kind or "vtt" in kind:
        segments = _cues(text)
    else:
        return _html_text(text) if "html" in kind else text.strip()
    return _timed(segments) or text.strip()


async def suggest(query: str, limit: int) -> list[dict]:
    """Search-box completions for a partial query: DuckDuckGo autocomplete, SearXNG's as fallback."""
    try:
        words = (await http(f"https://ac.duckduckgo.com/ac/?q={quote(query)}&type=list")).json()[1]
    except Exception as e:  # noqa: BLE001 - fall back to the local SearXNG autocompleter
        base = os.environ.get("SEARXNG_URL", "").rstrip("/")
        if not base:
            raise RuntimeError(f"DuckDuckGo autocomplete failed ({e}) and SEARXNG_URL is not set") from e
        words = (await http(f"{base}/autocompleter?q={quote(query)}")).json()[1]
    return [{"source": "suggest", "title": w, "url": f"https://duckduckgo.com/?q={quote(w)}", "snippet": "",
             "date": "", "info": ""} for w in words[:limit]]


async def code(query: str, limit: int) -> list[dict]:
    """Source code search across public GitHub repos, via grep.app."""
    r = await http(f"https://grep.app/api/search?q={quote(query)}")
    out = []
    for h in r.json().get("hits", {}).get("hits", [])[:limit]:
        c = h.get("content", {})
        line = re.search(r'data-line="(\d+)"', c.get("snippet", ""))
        out.append({"source": "code", "title": f"{h['repo']}: {h['path']}",
                    "url": f"https://github.com/{h['repo']}/blob/{h.get('branch', 'HEAD')}/{h['path']}"
                          + (f"#L{line.group(1)}" if line else ""),
                    "snippet": _code_lines(c.get("snippet", "")), "date": "", "info": h.get("branch", "")})
    return out


def _code_lines(snippet: str, limit: int = 6) -> str:
    """grep.app's highlighted HTML table as "54: code" lines."""
    rows = re.findall(r'<tr data-line="(\d+)">.*?<pre>(.*?)</pre>', snippet, re.DOTALL)[:limit]
    code = textwrap.dedent("\n".join(htmllib.unescape(re.sub(r"<[^>]+>", "", c)).rstrip() for _, c in rows))
    return "\n  ".join(f"{n}: {line}" for (n, _), line in zip(rows, code.split("\n")))  # indented under the result


async def wiktionary(query: str, limit: int) -> list[dict]:
    try:
        data = (await http(f"https://en.wiktionary.org/api/rest_v1/page/definition/{quote(query.strip())}")).json()
    except RuntimeError as e:
        if "HTTP 404" in str(e):  # no entry for this word
            return []
        raise
    out = []
    for lang, senses in data.items():
        for sense in senses:
            defs = [_clean(d.get("definition")) for d in sense.get("definitions", [])[:3]]
            if not defs:
                continue
            out.append({"source": "wiktionary", "title": f"{query.strip()} ({lang})",
                        "url": f"https://en.wiktionary.org/wiki/{quote(query.strip())}",
                        "snippet": " | ".join(defs), "date": "", "info": sense.get("partOfSpeech", "")})
    return out[:limit]


async def federalregister(query: str, limit: int) -> list[dict]:
    """US Federal Register: rules, proposed rules, notices and executive orders."""
    r = await http(f"https://www.federalregister.gov/api/v1/documents.json?per_page={limit}&order=relevance"
                   f"&conditions[term]={quote(query)}")
    return [{"source": "federalregister", "title": d.get("title", ""), "url": d.get("html_url", ""),
             "snippet": _clean(d.get("abstract") or ""), "date": d.get("publication_date", ""),
             "info": " · ".join(x for x in (d.get("type"), ", ".join(a.get("name", "") for a in d.get("agencies", [])[:2]))
                                if x)}
            for d in r.json().get("results", [])[:limit]]


async def youtube(query: str, limit: int) -> list[dict]:
    """YouTube video search through yt-dlp (no API key)."""
    import yt_dlp  # imported on first use: it costs 20 MB of memory the idle server doesn't need

    def run():
        with yt_dlp.YoutubeDL({"quiet": True, "extract_flat": True, "skip_download": True}) as ydl:
            return ydl.extract_info(f"ytsearch{limit}:{query}", download=False).get("entries", [])
    out = []
    for v in await asyncio.to_thread(run):
        mins, secs = divmod(int(v.get("duration") or 0), 60)
        views = v.get("view_count")
        out.append({"source": "youtube", "title": v.get("title", ""), "url": v.get("url", ""),
                    "snippet": (v.get("description") or "")[:200], "date": "",
                    "info": " · ".join(x for x in (v.get("channel"), f"{mins}:{secs:02d}" if mins or secs else "",
                                                   f"{views:,} views" if views else "") if x)})
    return out


async def reddit(query: str, limit: int) -> list[dict]:
    """Reddit posts matching the words, through the logged-in Chrome's search page (Arctic Shift inside a
    subreddit as the fallback). "r/rust async runtime" searches only r/rust."""
    m = re.match(r"r/(\w+)\s+(\S.*)", query.strip())
    sub, words = (m[1], m[2]) if m else ("", query)
    _, rows = await sources.reddit_search_rows(words, sub, "relevance", limit)
    return [{"source": "reddit", "title": r["title"], "url": r["url"], "snippet": _clean(r.get("snippet") or ""),
             "date": "" if r["date"] == "?" else r["date"][:10],
             "info": f"{r.get('sub') or ''} · u/{r.get('author')} · score {r.get('score')} · {r.get('comments')} comments"}
            for r in rows]


async def history(query: str, limit: int) -> list[dict]:
    """Pages any agent has already read through this server (the local full-text index). The index holds the owner's
    pages, signed-in ones included, so it is the owner's alone."""
    import profiles

    if not profiles.is_owner(profiles.current()):
        raise RuntimeError("the local page index is the server owner's; search the web instead")
    return await asyncio.to_thread(index.search, query, limit)


SOURCES = {f.__name__: f for f in (wikipedia, hackernews, hackernews_comments, stackoverflow, stackexchange, github,
                                   github_issues, github_releases, openreview, huggingface_papers, huggingface_models,
                                   lemmy, packages, wikidata, clinicaltrials, openfda, courtlistener, patents, datagovin,
                                   rbi, indiankanoon, discourse, lobsters, fourchan, medium, substack, producthunt,
                                   devdocs, reddit, podcasts, suggest, code, wiktionary, federalregister, youtube, history)}
DEFAULT = ["wikipedia", "hackernews", "stackoverflow", "github", "openreview", "huggingface_papers"]


async def _guarded(name: str, query: str, limit: int):
    """Run one source, skipping it while health has it marked down and recording the outcome."""
    wait = health.skipped(name)
    if wait:
        return "skipped", wait
    try:
        res = await SOURCES[name](query, limit)
    except SkipSource as e:
        return "needs_key", str(e)  # a missing optional key is not a broken source: do not mark it down
    except Exception as e:  # noqa: BLE001 - one bad source shouldn't cancel the others
        health.record(name, False)
        return "error", e
    health.record(name, True)
    return "ok", res


async def search(query: str, names: list[str], limit: int) -> str:
    runs = await asyncio.gather(*(_guarded(n, query, limit) for n in names))
    parts, notes = [], []
    for name, (status, payload) in zip(names, runs):
        if status == "skipped":
            notes.append(f"{name}: skipped, retrying in {int(payload // 60) + 1} min")
            continue
        if status == "needs_key":
            notes.append(f"{name}: skipped: {payload}")
            continue
        if status == "error":
            notes.append(f"{name}: failed ({type(payload).__name__}: {payload})"[:160])
            continue
        notes.append(f"{name}: {len(payload)}")
        if payload:
            parts.append(f"== {name} ==\n" + "\n".join(
                f"{r['title']}\n  {r['url']}\n  " + " | ".join(x for x in (r["date"], r["info"]) if x)
                + (f"\n  {r['snippet']}" if r["snippet"] else "") for r in payload))
    return f"sources: {', '.join(notes)}\n\n" + "\n\n".join(parts)
