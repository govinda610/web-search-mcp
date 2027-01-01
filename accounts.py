"""One registry of everything the server can use (API keys, local tools, agent-Chrome logins, personal
accounts) with one status model: ready / needs_key / needs_login / waiting_for_user / broken / disabled /
unknown. Front-ends (setup_cli.py, MCP tools, the UI) only call status(), test(), begin_connect() and
set_key(). Keys stay in .env because the server reads them from the environment; personal OAuth/session
secrets will go to the macOS Keychain (credential_ref names the entry, never holds the secret)."""
import asyncio
import os
import shutil
import time
from pathlib import Path
from urllib.parse import urlparse

import httpx
from dotenv import dotenv_values, load_dotenv

import hostenv
import profiles
from store import STATE, load_json, save_json

ROOT = Path(__file__).parent
STATUSES = ("ready", "needs_key", "needs_login", "waiting_for_user", "broken", "disabled", "unknown")
CACHE_SECONDS = 60
CHECK_TIMEOUT = 5  # per source in status(); test()/doctor use DEEP_TIMEOUT
DEEP_TIMEOUT = 40
CREDENTIAL_REFS = {"google_account": "held by gwscli (never by this server)", "chrome_history": "none (local files)"}
_cache: dict[str, tuple[float, dict]] = {}
if not os.environ.get("WSM_ENV_FILE"):
    load_dotenv(ROOT / ".env")  # chrome.py and the adapters read os.environ, as the server does


# ---- .env: the one place keys live -------------------------------------------------------------

def env_file() -> Path:
    """The .env to read and write; WSM_ENV_FILE points tests at a throwaway file."""
    return Path(os.environ.get("WSM_ENV_FILE") or ROOT / ".env")


def env(name: str) -> str:
    """A setting's value: the .env file first, then (only for the real .env) the process environment."""
    value = dotenv_values(env_file()).get(name) if env_file().exists() else None
    if value is None and not os.environ.get("WSM_ENV_FILE"):
        value = os.environ.get(name)
    return (value or "").strip()


def mask(value: str) -> str:
    return "" if not value else f"...{value[-4:]}" if len(value) > 8 else "set"


def _scrub(text: str) -> str:
    """Remove any configured secret from an error message before it is stored or shown."""
    for name in ENV_NAMES:
        value = env(name)
        if len(value) >= 6:
            text = text.replace(value, "***")
    return text


def set_key(name: str, value: str) -> dict:
    """Write NAME=value into .env atomically (chmod 600). Only names the registry knows are allowed.
    Returns the masked result; the value is never echoed back."""
    if name not in ENV_NAMES:
        raise ValueError(f"{name} is not a setting this server reads")
    if not profiles.is_owner():  # .env is the whole server's: keys are shared, and only the owner sets them
        raise ValueError("API keys belong to the whole server; ask its owner to add this one")
    value = value.strip()
    if not value or "\n" in value or "\r" in value or "\x00" in value:
        raise ValueError("value must be one non-empty line")
    path = env_file()
    quoted = f'"{value}"' if any(c in value for c in " #'\"") and '"' not in value else value
    lines = path.read_text().splitlines() if path.exists() else []
    new = f"{name}={quoted}"
    for i, line in enumerate(lines):
        if line.split("=", 1)[0].strip() == name:
            lines[i] = new
            break
    else:
        lines.append(new)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("\n".join(lines) + "\n")
    os.replace(tmp, path)
    if not os.environ.get("WSM_ENV_FILE"):
        os.environ[name] = value  # this process; a running server needs a restart to see it
    _cache.clear()
    return {"env": name, "saved": mask(value), "restart_needed": "a running server reads .env at start"}


# ---- registry -----------------------------------------------------------------------------------

REGISTRY: dict[str, dict] = {}
ENV_NAMES: set[str] = set()


def reg(name, group, title, unlocks, how, url="", cost="free", auth="api_key", env_vars=(), required=None,
        risk=(), scopes=(), value=5, check=None, site=None, config=False, steps=""):
    """Add one source. required = env vars that must all be set (default: all env_vars)."""
    ENV_NAMES.update(env_vars)
    REGISTRY[name] = {"name": name, "group": group, "title": title, "what_it_unlocks": unlocks,
                      "how_to_get": how, "signup_url": url, "cost": cost, "auth_kind": auth, "env": list(env_vars),
                      "required": list(env_vars if required is None else required), "risk_flags": list(risk),
                      "declared_scopes": list(scopes), "value": value, "check": check, "site": site,
                      "config": config, "steps": steps}


def _keys() -> None:
    reg("github", "keys", "GitHub token", "5000 API calls/hour instead of 60 for knowledge_search github/code",
        "github.com/settings/tokens: classic token, no scopes needed", "https://github.com/settings/tokens",
        env_vars=["GITHUB_TOKEN"], check="github", value=8, scopes=["public read"])
    reg("stackexchange", "keys", "Stack Exchange key", "Higher daily quota for StackOverflow and sister sites",
        "Register an app at stackapps.com, copy the key", "https://stackapps.com/apps/oauth/register",
        env_vars=["STACKEXCHANGE_KEY"], check="stackexchange", value=5)
    reg("courtlistener", "keys", "CourtListener token", "Higher rate limit for US case-law search",
        "Free account, then Profile > API token", "https://www.courtlistener.com/profile/api/",
        env_vars=["COURTLISTENER_TOKEN"], check="courtlistener", value=3)
    reg("zlibrary", "keys", "Z-Library account", "Downloads Z-Library books, comics and manga (download)",
        "Free account at z-library; put email and password in .env", "https://z-library.ec/",
        env_vars=["ZLIB_EMAIL", "ZLIB_PASSWORD"], auth="user_session", check="zlibrary", value=6,
        risk=["credentials_in_env_file"])
    reg("annas", "keys", "Anna's Archive member key", "Instant (fast) book downloads; free slow servers work without",
        "Needs a donation (member key shown on your account page)", "https://annas-archive.gl/donate",
        cost="paid", env_vars=["ANNAS_SECRET_KEY"], check="annas", value=4)
    reg("jina", "keys", "Jina Reader key", "fetch_page fallback through r.jina.ai", "Free tier key",
        "https://jina.ai/api-dashboard/", env_vars=["JINA_API_KEY"], value=3)
    reg("exa", "keys", "Exa key", "Neural search provider fallback in web_search", "Paid, small free quota",
        "https://dashboard.exa.ai/api-keys", cost="freemium", env_vars=["EXA_API_KEY"], value=2)
    reg("tavily", "keys", "Tavily key", "Search provider fallback in web_search and news_search",
        "Free monthly quota", "https://app.tavily.com/", cost="freemium", env_vars=["TAVILY_API_KEY"], value=2)
    reg("firecrawl", "keys", "Firecrawl key", "Fetch/crawl fallback for hard pages", "Free tier",
        "https://www.firecrawl.dev/app/api-keys", cost="freemium", env_vars=["FIRECRAWL_API_KEY"], value=2)
    reg("tinyfish", "keys", "TinyFish key", "Free Google-like search provider in web_search (12,000 requests/day, 30/min)",
        "Free sign-up, no card: agent.tinyfish.ai, then API keys", "https://agent.tinyfish.ai/api-keys",
        env_vars=["TINYFISH_API_KEY"], check="tinyfish", value=7)
    reg("querit", "keys", "Querit key", "Independent-index search provider in web_search (1,000 free searches a month)",
        "Free account, no card: querit.ai dashboard, then API keys", "https://www.querit.ai/en/dashboard/home",
        cost="freemium", env_vars=["QUERIT_API_KEY"], value=4)
    reg("brightdata", "keys", "Bright Data key", "Google results through the SERP API (5,000 free credits a month shared "
        "across products; not used by web_search until a SERP zone is set up)",
        "Account, then Settings > API keys; create a SERP API zone under Web Access", "https://brightdata.com/cp/setting/users",
        cost="freemium", env_vars=["BRIGHTDATA_API_KEY"], check="brightdata", value=3)
    reg("serpdive", "keys", "SERPdive key", "AI search API (krill model free under fair use); api.serpdive.com does not "
        "resolve in DNS as of 2026-12, so it is not wired into web_search", "Sign up at serpdive.com, dashboard keys",
        "https://serpdive.com/dashboard/keys", cost="freemium", env_vars=["SERPDIVE_API_KEY"], value=1)
    reg("fred", "keys", "FRED key", "live_data economy can search FRED series by name",
        "Free account, request an API key", "https://fredaccount.stlouisfed.org/apikeys",
        env_vars=["FRED_API_KEY"], check="fred", value=3)
    reg("uspto", "keys", "USPTO ODP key", "knowledge_search patents", "Free account at data.uspto.gov",
        "https://data.uspto.gov/myodp", env_vars=["USPTO_ODP_API_KEY"], value=2)
    reg("core", "keys", "CORE key", "Open-access full-text search in paper_search", "Free key",
        "https://core.ac.uk/services/api", env_vars=["CORE_API_KEY"], check="core", value=3)
    reg("semanticscholar", "keys", "Semantic Scholar key", "Lifts the shared anonymous rate limit in paper_search",
        "Free key by request", "https://www.semanticscholar.org/product/api#api-key-form",
        env_vars=["SEMANTIC_SCHOLAR_API_KEY"], check="semanticscholar", value=4)
    reg("openalex", "keys", "OpenAlex key", "paper_search keeps working when anonymous search is paused under load",
        "Free key from your OpenAlex account", "https://openalex.org/settings/api",
        env_vars=["OPENALEX_API_KEY"], check="openalex", value=3)
    reg("producthunt", "keys", "Product Hunt token", "knowledge_search producthunt via the real API",
        "Create an app, copy the developer token", "https://www.producthunt.com/v2/oauth/applications",
        env_vars=["PRODUCTHUNT_TOKEN"], check="producthunt", value=1)
    reg("amadeus", "keys", "Amadeus", "live_data flight offers (test API)", "Free self-service account",
        "https://developers.amadeus.com/register", env_vars=["AMADEUS_CLIENT_ID", "AMADEUS_CLIENT_SECRET"],
        check="amadeus", value=3)
    reg("spotify", "keys", "Spotify app", "Official Spotify catalogue lookups", "Create a dashboard app",
        "https://developer.spotify.com/dashboard", env_vars=["SPOTIFY_CLIENT_ID", "SPOTIFY_CLIENT_SECRET"],
        check="spotify", value=1)
    reg("twitch", "keys", "Twitch app", "Official Twitch (Helix) lookups", "Register an application",
        "https://dev.twitch.tv/console/apps", env_vars=["TWITCH_CLIENT_ID", "TWITCH_CLIENT_SECRET"],
        check="twitch", value=1)
    reg("google_places", "keys", "Google Places key", "reviews: place ratings and reviews", "Google Cloud key, billing on",
        "https://console.cloud.google.com/apis/credentials", cost="paid", env_vars=["GOOGLE_PLACES_API_KEY"], value=3)
    reg("yelp", "keys", "Yelp Fusion key", "reviews: Yelp business data", "Free key",
        "https://www.yelp.com/developers/v3/manage_app", env_vars=["YELP_API_KEY"], check="yelp", value=2)
    reg("prowlarr", "keys", "Prowlarr", "media_search: your own indexers", "Run Prowlarr, copy URL and API key",
        "https://prowlarr.com/", env_vars=["PROWLARR_URL", "PROWLARR_API_KEY"], check="prowlarr", value=2)
    reg("jackett", "keys", "Jackett", "media_search: your own indexers", "Run Jackett, copy URL and API key",
        "https://github.com/Jackett/Jackett", env_vars=["JACKETT_URL", "JACKETT_API_KEY"], check="jackett", value=2)
    for name, title, url in (("torbox", "TorBox", "https://torbox.app/settings"), ("realdebrid", "Real-Debrid", "https://real-debrid.com/apitoken"),
                             ("alldebrid", "AllDebrid", "https://alldebrid.com/apikeys"), ("premiumize", "Premiumize", "https://www.premiumize.me/account"),
                             ("offcloud", "Offcloud", "https://offcloud.com/")):
        reg(name, "keys", f"{title} key", "download: torrents come from this debrid service as plain files, never from the swarm (one service is enough)",
            "Paid plan, then the API key from its account page", url, cost="paid", env_vars=[f"{name.upper()}_API_KEY"], value=3)
    reg("unpaywall", "keys", "Unpaywall contact email", "paper_fetch finds open-access copies (no key, just an address)",
        "Any contact email of yours", "https://unpaywall.org/products/api", env_vars=["UNPAYWALL_EMAIL"],
        config=True, value=4)
    reg("sec_edgar", "keys", "SEC EDGAR user agent", "live_data/sec_filings (EDGAR requires a contact UA)",
        'A string like "Your Name you@example.com"', "https://www.sec.gov/os/accessing-edgar-data",
        env_vars=["SEC_USER_AGENT"], config=True, value=3)


def _infra() -> None:
    reg("searxng", "infra", "SearXNG", "Local metasearch: the main engine behind web_search, news and images",
        "docker compose up -d searxng in deploy/; set SEARXNG_URL", "", env_vars=["SEARXNG_URL"], auth="local_service",
        check="searxng", value=10)
    reg("tor", "infra", "Tor", "Reaches sites your ISP blocks (media and mirrors fall back to it)",
        hostenv.install_hint("tor"), "", env_vars=["TOR_PROXY"], required=[],
        auth="local_service", check="tor", value=4)
    reg("docker", "infra", "Docker", "Runs the SearXNG container",
        "Install and start Docker Desktop" if hostenv.IS_MAC else "sudo apt install docker.io docker-compose-v2",
        "https://www.docker.com/products/docker-desktop/", auth="local_service", check="docker", value=7)
    reg("ffmpeg", "infra", "ffmpeg", "Audio/video handling for transcripts and media probing", hostenv.install_hint("ffmpeg"),
        auth="local_binary", check="bin:ffmpeg", value=5)
    reg("aria2c", "infra", "aria2c", "Fast multi-connection downloads for download", hostenv.install_hint("aria2c"),
        auth="local_binary", check="bin:aria2c", value=4)
    reg("npx", "infra", "npx (Node)", "Runs npm-based helper tools", hostenv.install_hint("npx"),
        auth="local_binary", check="bin:npx", value=3)
    reg("whisper", "infra", "Whisper (whisper-cpp + model)", "transcript of videos and podcasts without captions",
        hostenv.install_hint("whisper-cli") + "; model goes to state/models/ggml-base.bin or WHISPER_MODEL",
        "https://huggingface.co/ggerganov/whisper.cpp", env_vars=["WHISPER_MODEL"], required=[],
        auth="local_binary", check="whisper", value=5)
    reg("chrome", "infra", "Agent Chrome (CDP)", "Logged-in browsing: Reddit, Instagram, LinkedIn, Anna's Archive, etc.",
        "Set CHROME_CDP_URL (http://127.0.0.1:9444) and CHROME_PROFILE_DIR; connect starts it"
        + ("" if hostenv.IS_MAC else " (Linux: the wsm-chrome service, deploy/linux/README.md)"),
        "", env_vars=["CHROME_CDP_URL", "CHROME_PROFILE_DIR"], required=["CHROME_CDP_URL"],
        auth="local_service", check="chrome", value=9)


def _llm() -> None:
    import llm  # heavy import (mcp); only when the registry is built

    for name, model in llm._CHAIN:
        reg(f"llm:{name}", "llm", f"LLM {name} ({model})", "Summaries, query planning and rerank help in deep_research",
            f"Configure the provider in pi (models-store.json + auth.json), or set LLM_{name.upper()}_API_KEY in .env "
            "(servers have no pi)", "", env_vars=[f"LLM_{name.upper()}_API_KEY"], required=[],
            auth="api_key", check=f"llm:{name}", value=6, cost="coding plan")


_J = {  # site -> (login url, page to test, JS that is true when signed in); same checks as /tmp/ws-scripts/login_check.py
    "github": ("https://github.com/login", "https://github.com/", "!!document.querySelector('meta[name=user-login]')?.content"),
    "instagram": ("https://www.instagram.com/accounts/login/", "https://www.instagram.com/",
                  "!document.querySelector('input[name=username]') && !location.pathname.includes('login')"),
    "linkedin": ("https://www.linkedin.com/login", "https://www.linkedin.com/feed/", "location.pathname.startsWith('/feed')"),
    "naukri": ("https://www.naukri.com/nlogin/login", "https://www.naukri.com/mnjuser/homepage",
               "location.pathname.startsWith('/mnjuser')"),  # logged out, Naukri redirects this page to its login
    "indeed": ("https://secure.indeed.com/auth", "https://profile.indeed.com/",  # signed out, or stopped by a bot check: not this page
               "location.hostname === 'profile.indeed.com' && !!document.querySelector('[data-gnav-element-name=AccountMenu]')"),
    "glassdoor": ("https://www.glassdoor.co.in/member/profile/login", "https://www.glassdoor.co.in/member/home/index.htm",
                  "/glassdoor/i.test(document.title) && !!document.querySelector('[data-test]')"
                  " && !document.querySelector('[data-test=sign-in-button], input[type=password]')"),
    "x": ("https://x.com/i/flow/login", "https://x.com/home", "location.pathname === '/home'"),
    "reddit": ("https://www.reddit.com/login", "https://www.reddit.com/",
               "!!document.querySelector('#expand-user-drawer-button, faceplate-tracker[noun=user_menu]')"),
    "discord": ("https://discord.com/login", "https://discord.com/channels/@me",
                "location.pathname.startsWith('/channels') && !document.querySelector('input[name=email]')"),
    "google": ("https://accounts.google.com/", "https://myaccount.google.com/",
               "!location.hostname.startsWith('accounts.') && !document.body.innerText.includes('Sign in')"),
    "youtube": ("https://accounts.google.com/ServiceLogin?service=youtube", "https://www.youtube.com/",
                "!!document.querySelector('#avatar-btn, button#avatar-btn')"),
    "amazon": ("https://www.amazon.com/ap/signin", "https://www.amazon.com/",
               "!(document.querySelector('#nav-link-accountList-nav-line-1')?.innerText || 'sign in').toLowerCase().includes('sign in')"),
    "flipkart": ("https://www.flipkart.com/account/login", "https://www.flipkart.com/",
                 "!document.body.innerText.includes('Login')"),
    "huggingface": ("https://huggingface.co/login", "https://huggingface.co/",
                    "!!document.querySelector('a[href=\"/settings/profile\"], button[aria-label*=\"profile\" i]') || !document.body.innerText.includes('Log In')"),
    "facebook": ("https://www.facebook.com/login", "https://www.facebook.com/",
                 "!document.querySelector('input[name=email]') && !location.pathname.includes('login')"),
}
_JS_VALUE = {"github": 6, "reddit": 7, "linkedin": 5, "naukri": 5, "indeed": 4, "glassdoor": 4, "x": 5, "instagram": 4, "google": 6, "youtube": 4,
             "amazon": 4, "flipkart": 4, "huggingface": 3, "discord": 3, "facebook": 2}


def _logins() -> None:
    for site, (login_url, _, _) in _J.items():
        reg(f"chrome:{site}", "logins", f"{site} login (agent Chrome)",
            f"Logged-in {site} pages for fetch_page / social_fetch / reviews / jobs_search through the agent Chrome",
            f"Connect opens {login_url} in the agent Chrome; you sign in there (the agent never types passwords)",
            login_url, auth="user_session", site=site, check="site", value=_JS_VALUE[site],
            risk=["session_cookies_in_agent_profile"])


def _personal() -> None:
    """Placeholders: no adapters yet, so every one is needs_login with the setup steps from R-029."""
    def one(name, title, unlocks, how, auth="oauth_pkce", value=3, url="", scopes=(), risk=(), steps="", env_vars=()):
        reg(name, "personal", title, unlocks, how, url, auth=auth, value=value, scopes=scopes, risk=risk, steps=steps,
            env_vars=env_vars)

    one("google_account", "Google: Gmail, Calendar, Drive", "Read mail, events and files", "Create a Google Cloud project, "
        "enable Gmail/Calendar/Drive APIs, make a Desktop OAuth client, log in read-only (gws/gwscli/gog)",
        value=7, url="https://console.cloud.google.com/apis/credentials",
        scopes=["gmail.readonly", "calendar.events.readonly", "drive.readonly"],
        risk=["reads_whole_mailbox", "unverified_app_screen"],
        steps="Choose the account; add it as test user if the app is in testing mode; consent to the read-only scopes.")
    one("whatsapp", "WhatsApp (wacli)", "Search and read your chats from a local SQLite mirror",
        "wacli 0.26.1 is installed; run `wacli auth` in your terminal and scan the QR under Linked devices",
        auth="linked_device", value=4, scopes=["linked device, read only (every read runs wacli --read-only)"],
        risk=["unofficial_client", "tos_violation_ban_risk", "whole_account"],
        steps="Run `wacli auth --history-days 30 --history-max-per-chat 200`, scan the QR under Linked devices; reads only, sending is off.")
    one("telegram", "Telegram (Telethon)", "Read private chats (public channels already work via social_fetch)",
        "api_id/api_hash from my.telegram.org (set-key), then `uv run personal_chat.py telegram-login` in your terminal",
        auth="user_session", url="https://my.telegram.org/apps", env_vars=("TELEGRAM_API_ID", "TELEGRAM_API_HASH"),
        risk=["whole_account", "tos_grey", "session_file_is_a_secret"],
        steps="Create the app, log in with phone + code (+2FA) in your terminal; state/telegram.session is a secret (0600); reads only.")
    one("slack", "Slack", "Search and read workspace messages (read tools only)",
        "Approve the Slack MCP integration (mcp.slack.com/mcp) or install a bot with history scopes",
        url="https://api.slack.com/apps", scopes=["channels:history", "groups:history", "im:history", "files:read"],
        risk=["admin_approval_needed", "official_server_has_write_tools"],
        steps="Install into the workspace (an admin may have to approve); choose channels; confirm read-only.")
    one("notion", "Notion", "Read the pages you choose to share",
        "Connect via Notion's hosted MCP (OAuth with PKCE) and pick pages", url="https://mcp.notion.com/mcp",
        risk=["official_server_can_write"], steps="Authorise Notion, pick the pages to share, confirm read-only use.")
    one("chrome_history", "Chrome history and bookmarks", "Search what you have visited and bookmarked",
        "Local SQLite files; no login. History must be copied to /tmp before reading", auth="local_file", value=2,
        risk=["highly_sensitive", "locked_while_chrome_runs"],
        steps="Choose which Chrome profiles to index and how long to keep the index.")


_keys()
_infra()
_llm()
_logins()
_personal()
ENV_NAMES.add("SEARXNG_URL")


# ---- health checks: each returns a short detail string, or raises (Needs for a specific status) --------

class Needs(Exception):
    """A check that ends in a specific status rather than ready/broken."""
    def __init__(self, status: str, message: str):
        super().__init__(message)
        self.status = status


async def _call(method: str, url: str, **kw) -> httpx.Response:
    async with httpx.AsyncClient(timeout=6, follow_redirects=True, headers={"User-Agent": "web-search-mcp"}) as c:
        return await c.request(method, url, **kw)


def _need_ok(r: httpx.Response, good=(200,)) -> None:
    if r.status_code in (401, 403):
        raise RuntimeError(f"rejected (HTTP {r.status_code})")
    if r.status_code not in good:
        raise RuntimeError(f"HTTP {r.status_code}")


async def _github(s, deep):
    r = await _call("GET", "https://api.github.com/rate_limit", headers={"Authorization": f"Bearer {env('GITHUB_TOKEN')}"})
    _need_ok(r)
    core = r.json()["resources"]["core"]
    return f"{core['remaining']}/{core['limit']} calls left this hour"


async def _stackexchange(s, deep):
    r = await _call("GET", "https://api.stackexchange.com/2.3/info", params={"site": "stackoverflow", "key": env("STACKEXCHANGE_KEY")})
    if r.status_code != 200:
        raise RuntimeError(f"key rejected or API error (HTTP {r.status_code})")
    d = r.json()
    return f"quota {d.get('quota_remaining')}/{d.get('quota_max')}"


async def _courtlistener(s, deep):
    r = await _call("GET", "https://www.courtlistener.com/api/rest/v4/search/", params={"q": "test", "type": "o"},
                    headers={"Authorization": f"Token {env('COURTLISTENER_TOKEN')}", "Accept": "application/json"})
    _need_ok(r)
    return "one search ok"


async def _fred(s, deep):
    r = await _call("GET", "https://api.stlouisfed.org/fred/series", params={"series_id": "GNPCA", "file_type": "json", "api_key": env("FRED_API_KEY")})
    if r.status_code != 200:
        raise RuntimeError(f"key rejected (HTTP {r.status_code})")
    return "series lookup ok"


async def _tinyfish(s, deep):
    r = await _call("GET", "https://api.search.tinyfish.ai", params={"query": "test"},
                    headers={"X-API-Key": env("TINYFISH_API_KEY")})  # search is free, so a real call costs nothing
    if r.status_code == 429:
        return "key accepted, currently rate limited"
    _need_ok(r)
    return "search ok (free)"


async def _brightdata(s, deep):
    r = await _call("GET", "https://api.brightdata.com/zone/get_active_zones",  # lists zones, uses no credits
                    headers={"Authorization": f"Bearer {env('BRIGHTDATA_API_KEY')}"})
    if r.status_code == 401:
        raise RuntimeError("key rejected or expired (HTTP 401)")
    _need_ok(r)
    zones = [z.get("name", "") for z in r.json() if isinstance(z, dict)]
    return f"key ok, {len(zones)} zone(s)" + ("" if any(z.startswith("serp") for z in zones) else ", no SERP zone yet")


async def _core(s, deep):
    _need_ok(await _call("GET", "https://api.core.ac.uk/v3/search/works", params={"q": "test", "limit": 1},
                         headers={"Authorization": f"Bearer {env('CORE_API_KEY')}"}))
    return "search ok"


async def _semanticscholar(s, deep):
    r = await _call("GET", "https://api.semanticscholar.org/graph/v1/paper/search", params={"query": "test", "limit": 1},
                    headers={"x-api-key": env("SEMANTIC_SCHOLAR_API_KEY")})
    if r.status_code == 429:
        return "key accepted, currently rate limited"
    _need_ok(r)
    return "search ok"


async def _openalex(s, deep):
    _need_ok(await _call("GET", "https://api.openalex.org/works", params={"per-page": 1, "api_key": env("OPENALEX_API_KEY")}))
    return "search ok"


async def _producthunt(s, deep):
    r = await _call("POST", "https://api.producthunt.com/v2/api/graphql", headers={"Authorization": f"Bearer {env('PRODUCTHUNT_TOKEN')}"},
                    json={"query": "{ posts(first: 1) { edges { node { id } } } }"})
    _need_ok(r)
    return "query ok"


async def _token_post(url: str, **kw) -> str:
    _need_ok(await _call("POST", url, **kw))
    return "token request ok"


async def _amadeus(s, deep):
    return await _token_post("https://test.api.amadeus.com/v1/security/oauth2/token", data={
        "grant_type": "client_credentials", "client_id": env("AMADEUS_CLIENT_ID"), "client_secret": env("AMADEUS_CLIENT_SECRET")})


async def _spotify(s, deep):
    return await _token_post("https://accounts.spotify.com/api/token", data={"grant_type": "client_credentials"},
                             auth=(env("SPOTIFY_CLIENT_ID"), env("SPOTIFY_CLIENT_SECRET")))


async def _twitch(s, deep):
    return await _token_post("https://id.twitch.tv/oauth2/token", params={
        "grant_type": "client_credentials", "client_id": env("TWITCH_CLIENT_ID"), "client_secret": env("TWITCH_CLIENT_SECRET")})


async def _yelp(s, deep):
    _need_ok(await _call("GET", "https://api.yelp.com/v3/businesses/search", params={"term": "coffee", "location": "NYC", "limit": 1},
                         headers={"Authorization": f"Bearer {env('YELP_API_KEY')}"}))
    return "search ok"


async def _prowlarr(s, deep):
    _need_ok(await _call("GET", env("PROWLARR_URL").rstrip("/") + "/api/v1/system/status", headers={"X-Api-Key": env("PROWLARR_API_KEY")}))
    return "reachable, key accepted"


async def _jackett(s, deep):
    _need_ok(await _call("GET", env("JACKETT_URL").rstrip("/") + "/api/v2.0/server/config", params={"apikey": env("JACKETT_API_KEY")}))
    return "reachable, key accepted"


async def _zlibrary(s, deep):
    """Z-Library is read through the agent Chrome (DiamWall blocks plain clients), so the account is checked
    there: a logged-in page shows profile links. deep logs in when it is not."""
    import chrome
    import media

    if not os.environ.get("CHROME_CDP_URL"):
        raise Needs("needs_setup", "Z-Library works through the agent Chrome: set CHROME_CDP_URL")
    if not deep:
        raise Needs("unknown", "credentials set; run test to log in through the agent Chrome")
    async with chrome.session(media.ZLIB_SEEDS[0] + "/", settle=3, timeout=40) as page:
        if await media._zlib_logged_in(page):
            return "logged in through the agent Chrome"
    raise RuntimeError("not logged in")


async def _annas(s, deep):
    if not deep:
        raise Needs("unknown", "key set; run test to ask Anna's Archive for your member status (needs the agent Chrome)")
    import chrome
    import media

    key = env("ANNAS_SECRET_KEY")
    async with chrome.session(f"{media.ANNAS_DOMAINS[0]}/account", settle=2) as page:
        data = await page.evaluate("async u => (await fetch(u)).json()", f"/dyn/api/fast_download.json?md5={'0' * 32}&key={key}")
    info = data.get("account_fast_download_info") or {}
    if info:
        return f"member, {info.get('downloads_left', '?')} fast downloads left"
    err = str(data.get("error", ""))
    if "key" in err.lower() and "invalid" in err.lower():
        raise RuntimeError("secret key rejected")
    return f"key accepted ({err or 'no member info returned'})"[:120]


async def _searxng(s, deep):
    _need_ok(await _call("GET", env("SEARXNG_URL").rstrip("/") + "/"))
    return "reachable"


async def _tor(s, deep):
    u = urlparse(env("TOR_PROXY") or "socks5h://127.0.0.1:9050")
    _, w = await asyncio.wait_for(asyncio.open_connection(u.hostname, u.port or 9050), 3)
    w.close()
    return f"SOCKS port {u.port or 9050} open"


async def _docker(s, deep):
    if not shutil.which("docker"):
        raise Needs("needs_key", "docker is not installed")
    proc = await asyncio.create_subprocess_exec("docker", "info", "--format", "{{.ServerVersion}}",
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), 4)
    except TimeoutError:
        proc.kill()
        raise RuntimeError("docker did not answer (daemon down?)") from None
    if proc.returncode:
        raise RuntimeError("docker daemon is not running")
    return f"daemon {out.decode().strip()}"


async def _binary(s, deep):
    path = shutil.which(s["check"].split(":")[1])
    if not path:
        raise Needs("needs_key", "not installed")
    return "installed"


async def _whisper(s, deep):
    if not (shutil.which("whisper-cli") or shutil.which("whisper-cpp")):
        raise Needs("needs_key", "whisper-cpp is not installed")
    model = Path(env("WHISPER_MODEL") or STATE / "models" / "ggml-base.bin").expanduser()
    if not model.exists():
        raise Needs("needs_key", f"model file missing: {model.name}")
    return f"binary and model {model.name} present"


async def _chrome(s, deep):
    url = env("CHROME_CDP_URL")
    profile = env("CHROME_PROFILE_DIR")
    if profile and not Path(profile).expanduser().exists():
        raise RuntimeError("CHROME_PROFILE_DIR does not exist")
    try:
        r = await _call("GET", url.rstrip("/") + "/json/version")
        return f"CDP up ({r.json().get('Browser', 'Chrome')})"
    except httpx.HTTPError:
        raise Needs("broken", f"not reachable at {url}; connect starts it" + ("" if profile else " (CHROME_PROFILE_DIR unset)")) from None


async def _llm_provider(s, deep):
    import llm

    if s["name"].split(":")[1] not in {p[0] for p in llm._providers()}:
        raise Needs("needs_key", f"not configured (pi, or LLM_{s['name'].split(':')[1].upper()}_API_KEY)")
    where = ".env" if os.environ.get(f"LLM_{s['name'].split(':')[1].upper()}_API_KEY") else "pi"
    return f"configured in {where} (no call made, to save quota)"


CHECKS = {"tinyfish": _tinyfish, "brightdata": _brightdata, "github": _github, "stackexchange": _stackexchange, "courtlistener": _courtlistener, "fred": _fred,
          "core": _core, "semanticscholar": _semanticscholar, "openalex": _openalex, "producthunt": _producthunt,
          "amadeus": _amadeus, "spotify": _spotify, "twitch": _twitch, "yelp": _yelp, "prowlarr": _prowlarr,
          "jackett": _jackett, "zlibrary": _zlibrary, "annas": _annas, "searxng": _searxng,
          "tor": _tor, "docker": _docker, "bin": _binary, "whisper": _whisper, "chrome": _chrome, "llm": _llm_provider}
OPTIONAL_KEY_NOTE = "optional: the feature still works without it"


# ---- agent Chrome logins ---------------------------------------------------------------------------

def _state() -> dict:
    """What the login checks found: the calling profile's own (its Chrome, its sign-ins)."""
    return load_json(profiles.state_dir() / "accounts.json")


def _remember(name: str, **fields) -> None:
    state = _state()
    state.setdefault("sites", {}).setdefault(name, {}).update(fields)
    save_json(profiles.state_dir() / "accounts.json", state)


async def _probe_sites(sites: list[str]) -> None:
    """Open each site's page in a background tab, wait for it to load, run its signed-in JS, close the tabs
    (only ones opened here) and remember the answers. Tabs load side by side, so 12 sites take ~8 s."""
    import chrome

    now = time.time()
    results: dict[str, tuple[str, str]] = {}
    async with chrome.browser() as b:
        pages = {}
        try:
            for site in sites:
                pages[site] = await chrome.open_tab(b, _J[site][1])

            async def look(site: str, page) -> None:
                try:
                    for _ in range(30):
                        if await page.evaluate("document.readyState") != "loading":
                            break
                        await asyncio.sleep(0.5)
                    await asyncio.sleep(3.5)  # let the page's scripts render the account menu
                    results[site] = ("in" if await page.evaluate(_J[site][2]) else "out", "")
                except Exception as e:  # noqa: BLE001
                    results[site] = ("error", f"{type(e).__name__}: {str(e)[:100]}")
            await asyncio.gather(*(look(s, p) for s, p in pages.items()))
        finally:
            for page in pages.values():
                try:
                    await page.close()
                except Exception:  # noqa: BLE001, S110 - tab already gone
                    pass
    for site, (answer, error) in results.items():
        _remember(f"chrome:{site}", answer=answer, error=error, at=now)


async def _site_status(s) -> tuple[str, str, str]:
    seen = _state().get("sites", {}).get(s["name"])
    if not seen:
        return "unknown", "never checked; run test", ""
    if seen["answer"] == "in":
        return "ready", "signed in", ""
    if seen["answer"] == "error":
        return "unknown", "last check failed", seen.get("error", "")
    if time.time() - seen.get("waiting_since", 0) < 1800:
        return "waiting_for_user", "login page opened; waiting for you to sign in", ""
    return "needs_login", "not signed in", ""


async def _personal_status(name: str, deep: bool) -> tuple[str, str, str]:
    """(status, detail, error) for a personal source. Slack/Notion have no adapter yet."""
    import personal
    import personal_chat
    import personal_google

    if not profiles.is_owner():  # what another person can connect here, said plainly
        if name in ("whatsapp", "telegram", "slack", "notion"):
            return "disabled", f"{name} can't be connected for this profile yet (ask the server's owner)", ""
    try:
        if name == "google_account":
            status, detail = await personal_google.status()
            missing = await personal_google.discover() if deep and status == "ready" else []
            return ("broken", "", "gwscli no longer lists: " + ", ".join(missing)) if missing else (status, detail, "")
        found = {"whatsapp": personal_chat.whatsapp_status, "telegram": personal_chat.telegram_status,
                 "chrome_history": personal.chrome_status}.get(name)
        if found is None:
            return "needs_login", "no adapter yet; setup steps are in how_to_get", ""
        status, detail = await found(deep) if name in ("whatsapp", "telegram") else found()
        return status, detail, ""
    except Exception as e:  # noqa: BLE001 - any failure is the health check's answer
        return "broken", "", _scrub(f"{type(e).__name__}: {e}")[:200]


def _personal_steps(name: str) -> str:
    import personal_chat
    import personal_google

    return {"google_account": personal_google.connect_steps, "whatsapp": lambda: personal_chat.WHATSAPP_STEPS,
            "telegram": lambda: personal_chat.TELEGRAM_STEPS,
            "chrome_history": lambda: "No login needed. Reads a temp copy of each profile's History/Bookmarks (never Cookies or "
            "Login Data). Choose profiles with PERSONAL_CHROME_PROFILES (comma-separated paths); default is the agent profile "
            "(CHROME_PROFILE_DIR) and Chrome's Default."}.get(name, lambda: "")()


# ---- status ----------------------------------------------------------------------------------------

async def _evaluate(s: dict, deep: bool) -> tuple[str, str, str]:
    """(status, detail, error) for one source."""
    if s["group"] == "personal":
        return await _personal_status(s["name"], deep)
    if s["check"] == "site":
        return await _site_status(s)
    missing = [e for e in s["required"] if not env(e)]
    if missing:
        optional = OPTIONAL_KEY_NOTE if s["group"] == "keys" else ""
        return "needs_key", f"missing {', '.join(missing)}" + (f" ({optional})" if optional else ""), ""
    if s["config"]:
        return "ready", "configured", ""
    check = CHECKS.get((s["check"] or "").split(":")[0])
    if check is None:
        return "unknown", "key is set; this service has no cheap health check", ""
    try:
        return "ready", await check(s, deep), ""
    except Needs as e:
        return e.status, "", str(e)
    except Exception as e:  # noqa: BLE001 - any failure is the health check's answer
        return "broken", "", _scrub(f"{type(e).__name__}: {e}" if str(e) else type(e).__name__)[:200]


def _record(s: dict, status: str, detail: str, error: str, checked: float) -> dict:
    env_state = [{"name": n, "set": bool(env(n)), "value": mask(env(n))} for n in s["env"]]
    ref = ".env: " + ", ".join(s["env"]) if s["env"] else (CREDENTIAL_REFS.get(s["name"], "keychain: web-search-mcp." + s["name"]) if s["group"] == "personal"
                                                         else "agent Chrome profile" if s["site"] else "")
    how = s["how_to_get"]
    if s["name"] == "chrome_history" and (not profiles.is_owner() or not hostenv.IS_MAC):
        how = "on your own computer: ws history push (again, or daily, to refresh)"
    if s["name"] == "google_account" and (not profiles.is_owner() or not hostenv.IS_MAC):
        how = "ws setup '{\"action\":\"connect\",\"source\":\"google_account\"}' walks you through it (about 10 minutes, once)"
    return {"source": s["name"], "title": s["title"], "group": s["group"], "status": status, "detail": detail,
            "account_label": "", "auth_kind": s["auth_kind"], "declared_scopes": s["declared_scopes"],
            "credential_ref": ref, "env": env_state, "last_check_at": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(checked)),
            "last_error": error, "risk_flags": s["risk_flags"], "what_it_unlocks": s["what_it_unlocks"],
            "how_to_get": how, "signup_url": s["signup_url"], "cost": s["cost"], "value": s["value"],
            "steps": s["steps"]}


async def _one(name: str, deep: bool, force: bool) -> dict:
    key = name if REGISTRY[name]["group"] not in ("logins", "personal") else f"{profiles.current()}:{name}"
    hit = _cache.get(key)
    if hit and not deep and not force and time.time() - hit[0] < CACHE_SECONDS:
        return hit[1]
    s = REGISTRY[name]
    try:
        status, detail, error = await asyncio.wait_for(_evaluate(s, deep), DEEP_TIMEOUT if deep else CHECK_TIMEOUT)
    except TimeoutError:
        status, detail, error = "broken", "", f"health check timed out after {DEEP_TIMEOUT if deep else CHECK_TIMEOUT}s"
    rec = _record(s, status, detail, error, time.time())
    _cache[key] = (time.time(), rec)
    return rec


def _pick(group: str) -> list[str]:
    names = [n for n, s in REGISTRY.items() if not group or s["group"] == group or n == group]
    if not names:
        raise ValueError(f"unknown group or source {group!r}; groups: keys, infra, llm, logins, personal")
    return names


async def status(group: str = "", refresh: bool = False, deep: bool = False) -> list[dict]:
    """Every record in the group (or one source name), checked concurrently and cached for 60 s.
    Login sites report their last remembered answer unless deep (which re-probes Chrome)."""
    names = _pick(group)
    sites = [REGISTRY[n]["site"] for n in names if REGISTRY[n]["site"]]
    if deep and sites:
        try:
            await asyncio.wait_for(_probe_sites(sites), DEEP_TIMEOUT)
        except Exception as e:  # noqa: BLE001 - recorded on each site below
            for site in sites:
                _remember(f"chrome:{site}", answer="error", error=f"{type(e).__name__}: {str(e)[:100]}", at=time.time())
    return list(await asyncio.gather(*(_one(n, deep, refresh or deep) for n in names)))


async def test(source: str) -> dict:
    """Fresh, deeper check of one source (logs in / asks the service / probes Chrome)."""
    if source not in REGISTRY:
        raise ValueError(f"unknown source {source!r}")
    return (await status(source, deep=True))[0]


async def doctor() -> dict:
    """Deep-check everything; return the records plus what to fix, most valuable first."""
    records = await status(deep=True)
    todo = [r for r in records if r["status"] not in ("ready",) and r["group"] != "personal"]
    todo.sort(key=lambda r: -r["value"])
    return {"records": records, "fix": [{"source": r["source"], "status": r["status"], "how_to_get": r["how_to_get"],
                                         "error": r["last_error"] or r["detail"]} for r in todo]}


async def begin_connect(source: str) -> dict:
    """Start (never finish) connecting a source: returns {status, url?, code?, instructions}. The user does the
    sign-in or pastes the key; the agent hands back and polls with test()."""
    if source not in REGISTRY:
        raise ValueError(f"unknown source {source!r}")
    s = REGISTRY[source]
    rec = await _one(source, False, True)
    out = {"source": source, "status": rec["status"], "url": s["signup_url"] or None, "instructions": s["how_to_get"]}
    if source == "google_account" and (not profiles.is_owner() or not hostenv.IS_MAC):
        import personal_google  # a server: the person approves in their own agent Chrome via the sign-in page

        out.update(await personal_google.connect(os.environ.get("PUBLIC_URL", "")))
        _cache.pop(f"{profiles.current()}:{source}", None)
        return out
    if s["group"] == "personal":
        out["instructions"] = _personal_steps(source) or f"No adapter yet. {s['how_to_get']}. {s['steps']}"
        out["url"] = out["url"] or None
    elif s["site"]:
        await _probe_sites([s["site"]])
        rec = await _one(source, False, True)
        out["status"] = rec["status"]
        if rec["status"] != "ready":
            await _open_login(s["site"])
            _remember(source, waiting_since=time.time())
            out.update(status="waiting_for_user", url=_J[s["site"]][0], instructions=
                       f"The {s['site']} login page is open in the agent Chrome. Sign in there yourself, then run test {source}."
                       + _signin_link())
        else:
            out["instructions"] = "Already signed in."
    elif source == "chrome" and rec["status"] != "ready":
        import chrome

        await chrome.ensure_running()
        out["status"] = (await _one(source, False, True))["status"]
        out["instructions"] = "Started the agent Chrome."
    elif s["env"] and rec["status"] == "needs_key":
        out["instructions"] = (f"Get it: {s['how_to_get']}. Then store it with `uv run setup_cli.py set-key "
                               f"{s['env'][0]}` (or the Accounts tab); the agent never sees the value.")
    _cache.pop(source if s["group"] not in ("logins", "personal") else f"{profiles.current()}:{source}", None)
    return out


def _signin_link() -> str:
    """Where a person reaches their own agent Chrome from their own browser (the sign-in page)."""
    public = os.environ.get("PUBLIC_URL", "").rstrip("/")
    return f" From your own browser: {public}/signin" if public else ""


async def _open_login(site: str) -> None:
    """Show the site's login page in the agent Chrome, in front. Reuses a tab already on that host."""
    import chrome

    login = _J[site][0]
    host = urlparse(login).hostname.removeprefix("www.")
    async with chrome.browser() as b:
        pages = [p for p in b.contexts[0].pages if host in (urlparse(p.url).hostname or "")]
        page = pages[0] if pages else await chrome.open_tab(b, login, kind="login")
        await page.bring_to_front()
