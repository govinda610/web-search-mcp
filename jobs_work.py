"""Paid work beyond job boards: AI-training roles, expert-network projects, competitions and bounties.

- aitraining, micro1, handshake, mindrift, braintrust, mercor: aitraining.jobs's public read-only MCP server (the
  job boards of 65 AI-training platforms, read hourly; CC BY 4.0, no key). The platform sources are its platform
  filter, so their listings come from the platforms' own boards without us crawling them.
- maven: Maven's public "Open Projects" (expert calls, surveys) from its WordPress RSS feed.
- kaggle: the official Kaggle API (a token: KAGGLE_API_TOKEN, ~/.kaggle/access_token or ~/.kaggle/kaggle.json).
- opire: Opire's public bounty API (GitHub issues with a cash reward).
Algora is not here: it stopped open-source bounties (2025-26; its pages list completed ones only).
"""
import base64
import json
import os
import re
from pathlib import Path
from urllib.parse import quote

from net import http

_AIT = "https://aitraining.jobs/api/mcp"
PLATFORMS = {"micro1": "micro1", "handshake": "handshake-ai", "mindrift": "mindrift", "braintrust": "braintrust",
             "mercor": "mercor"}
_COUNTRY = {"india": "IN", "united states": "US", "usa": "US", "us": "US", "uk": "GB", "united kingdom": "GB",
            "canada": "CA", "germany": "DE", "uae": "AE", "dubai": "AE", "singapore": "SG", "australia": "AU"}


def _country(location: str) -> str:
    """A two-letter country for the feed's eligibility filter, from a place name; "" = anywhere."""
    loc = location.strip().lower()
    if len(loc) == 2 and loc.isalpha():
        return loc.upper()
    if re.search(r"bangalore|bengaluru|mumbai|delhi|pune|hyderabad|chennai|noida|gurgaon|gurugram|kolkata", loc):
        return "IN"
    return next((code for name, code in _COUNTRY.items() if re.search(rf"\b{name}\b", loc)), "")


async def _ait_search(query: str, location: str, limit: int, platform: str = "") -> list:
    import jobs
    args = {"limit": max(1, min(limit, 50))}
    for key, value in (("query", query), ("platform", platform), ("country", _country(location))):
        if value:
            args[key] = value
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "search_ai_training_jobs", "arguments": args}}
    reply = (await http(_AIT, json_body=body, timeout=40, headers={"accept": "application/json, text/event-stream"})).json()
    if "error" in reply:
        raise RuntimeError(f"aitraining.jobs: {reply['error'].get('message', reply['error'])}")
    roles = (reply.get("result", {}).get("structuredContent") or {}).get("roles") or []
    return [jobs._job(platform or "aitraining", r.get("title"), r.get("platform", ""), r.get("location", ""),
                      re.sub(r"[?&]src=mcp$", "", r.get("url", "")), r.get("listed", ""),
                      "remote" in (r.get("location") or "").lower(), salary=r.get("pay", ""), jtype="contract",
                      skills=[r["kind"]] if r.get("kind") else []) for r in roles]


async def aitraining_jobs(query: str, location: str = "", limit: int = 25) -> list:
    """Open AI-training and evaluation roles on 65 platforms (Mercor, micro1, Handshake AI, Alignerr, Turing,
    Outlier, Invisible/Meridial, Mindrift, Braintrust...), with the pay each advertises; location narrows to a country."""
    return await _ait_search(query, location, limit)


def _platform_reader(name: str, slug: str):
    async def read(query: str, location: str = "", limit: int = 25) -> list:
        rows = await _ait_search(query, location, limit, slug)
        for r in rows:
            r["source"] = name
        return rows
    read.__name__ = f"{name}_jobs"
    read.__doc__ = f"Open roles on {name} (its own job board, through aitraining.jobs)."
    return read


async def maven_jobs(query: str, location: str = "", limit: int = 25) -> list:
    """Maven's open expert projects (paid calls, surveys), newest first, from its RSS feed; with a query, those whose
    title or description share a word with it (projects are topics, so 'AI in trading' matches 'AI')."""
    import alerts
    import jobs
    items = alerts.feed_items((await http("https://www.maven.co/open-projects/feed/", timeout=30)).content)
    words = jobs._words(query) - jobs._GENERIC
    rows = []
    for it in items:
        text = jobs._words(it["title"] + " " + it.get("summary", ""))
        if words and not words & text:
            continue
        rows.append(jobs._job("maven", it["title"], "Maven (expert network)", "Remote", it["url"], it.get("date", "")[:10],
                              True, jtype="expert call / survey"))
    return rows[:limit]


def _kaggle_auth() -> dict:
    """The Authorization header for Kaggle's API, from the user's own token; raises when there is none."""
    token = os.environ.get("KAGGLE_API_TOKEN", "").strip()
    path = Path.home() / ".kaggle"
    if not token and (path / "access_token").exists():
        token = (path / "access_token").read_text().strip()
    if token:
        return {"Authorization": f"Bearer {token}"}
    if (path / "kaggle.json").exists():
        key = json.loads((path / "kaggle.json").read_text())
        basic = base64.b64encode(f"{key['username']}:{key['key']}".encode()).decode()
        return {"Authorization": f"Basic {basic}"}
    raise RuntimeError("Kaggle needs an API token: create one at kaggle.com/settings (API) and set KAGGLE_API_TOKEN "
                       "in the server's .env, or save it as ~/.kaggle/access_token")


async def kaggle_jobs(query: str, location: str = "", limit: int = 25) -> list:
    """Open Kaggle competitions matching query (all categories, prize money first), from the official API: prize,
    deadline, teams and tags. The date is when it opened; the deadline is in the type field."""
    import jobs
    url = f"https://www.kaggle.com/api/v1/competitions/list?group=general&sortBy=prize&search={quote(query)}"
    data = (await http(url, timeout=30, headers=_kaggle_auth(), impersonate=None)).json()
    rows = []
    for c in data if isinstance(data, list) else []:
        if c.get("submissionsDisabled"):
            continue
        tags = [t.get("name", "") for t in c.get("tags") or [] if isinstance(t, dict)]
        rows.append(jobs._job("kaggle", c.get("title"), c.get("organizationName") or "Kaggle", "Online",
                              c.get("url") or c.get("ref", ""), (c.get("enabledDate") or "")[:10], True,
                              salary=c.get("reward", ""), jtype=f"competition, ends {(c.get('deadline') or '')[:10]}",
                              exp=f"{c.get('teamCount', 0)} teams", skills=[c.get("category", ""), *tags]))
    return rows[:limit]


async def opire_jobs(query: str, location: str = "", limit: int = 25) -> list:
    """Cash bounties on GitHub issues from Opire's public API (amount, languages); with a query, those whose title or
    languages share a word with it."""
    import datetime

    import jobs
    data = (await http("https://api.opire.dev/rewards", timeout=30)).json()
    words = jobs._words(query) - jobs._GENERIC
    rows = []
    for r in data if isinstance(data, list) else []:
        langs = [x if isinstance(x, str) else x.get("name", "") for x in r.get("programmingLanguages") or []]
        if words and not words & jobs._words(r.get("title", "") + " " + " ".join(langs)):
            continue
        price = r.get("pendingPrice") or {}
        amount = f"${price['value'] / 100:,.0f}" if price.get("unit") == "USD_CENT" and price.get("value") else ""
        made = r.get("createdAt")
        date = datetime.datetime.fromtimestamp(made / 1000, datetime.UTC).strftime("%Y-%m-%d") if isinstance(made, int) else ""
        org = (r.get("organization") or {}).get("name", "") if isinstance(r.get("organization"), dict) else ""
        rows.append(jobs._job("opire", r.get("title"), org or "GitHub project", "Online", r.get("url", ""), date, True,
                              salary=amount, jtype="bounty", skills=langs))
    rows.sort(key=lambda j: j["date"], reverse=True)
    return rows[:limit]


SOURCES = {"aitraining": aitraining_jobs, **{n: _platform_reader(n, s) for n, s in PLATFORMS.items()},
           "maven": maven_jobs, "kaggle": kaggle_jobs, "opire": opire_jobs}


def _ld(html: str) -> list:
    out = []
    for block in re.findall(r'<script[^>]*ld\+json[^>]*>(.*?)</script>', html, re.S):
        try:
            data = json.loads(block)
        except ValueError:
            continue
        out += data if isinstance(data, list) else [data]
    return out


async def topmate_rates(query: str) -> list:
    """What Indians paid for a 1:1 call on Topmate (its public booking report: median, middle half, calls, experts),
    for the services whose name shares a word with query; every service when none does."""
    import fetch
    import jobs
    catalog = await fetch.fetch("https://topmate.io/reports", 40, interactive=False, deadline=90)
    sets = [d for x in _ld(catalog.body.decode("utf-8", "ignore")) if x.get("@type") == "DataCatalog"
            for d in x.get("dataset") or []]
    words = jobs._words(query.replace("scientist", "science")) - jobs._GENERIC - {"what", "cost", "costs", "call"}
    score = {d["url"]: len(words & jobs._words(d.get("name", ""))) for d in sets}
    best = max(score.values(), default=0)
    chosen = [d for d in sets if best and score[d["url"]] == best] or sets  # "data science mentor": not every mentor
    rows = []
    for d in chosen[:3]:
        page = await fetch.fetch(d["url"], 40, interactive=False, deadline=90)
        info = next((x for x in _ld(page.body.decode("utf-8", "ignore")) if x.get("@type") == "Dataset"), {})
        m = re.search(r"median ₹([\d,]+)\. Half of the ([\d,]+) paid 1:1 calls with ([\d,]+) experts.*?between ₹([\d,]+) "
                      r"and ₹([\d,]+)", info.get("description", ""))
        if m:
            rows.append({"service": re.sub(r"^What an? | costs in India.*$", "", d["name"]), "median": m[1], "low": m[4],
                         "high": m[5], "calls": m[2], "experts": m[3], "period": info.get("temporalCoverage", ""),
                         "url": d["url"]})
    return rows if chosen is not sets else rows + [{"service": "(no match) all services", "names": [d["name"] for d in sets]}]


async def ai_training_pay() -> list:
    """Hourly pay for AI-training work by kind (median and typical range), from aitraining.jobs's live roles."""
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "get_ai_training_pay", "arguments": {}}}
    reply = (await http(_AIT, json_body=body, timeout=40, headers={"accept": "application/json, text/event-stream"})).json()
    return [c.get("text", "") for c in reply.get("result", {}).get("content", []) if c.get("type") == "text"]
