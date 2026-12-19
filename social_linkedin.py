"""LinkedIn posts read through the signed-in agent Chrome: a content search (posts matching keywords, newest first) and the
account's own feed. Each post is one item: its author, headline, age, its whole text, its outbound links and any email
addresses in it. Before a card's text is read, that card's own "… more" button is pressed, so the text is whole. lnkd.in
short links are resolved with one request each (their first redirect only).

Read-only: DOM text and links. Nothing is reacted to, commented on, or connected; the only click is a post's own expander."""
import html
import re
from urllib.parse import (
    parse_qs,
    parse_qsl,
    quote,
    urlencode,
    urljoin,
    urlparse,
    urlunparse,
)

from curl_cffi import AsyncSession

import chrome
import fetch
import harvest

_HINT = "call social_fetch again"
_WINDOWS = {"day": "past-24h", "week": "past-week"}  # the social_fetch window argument, as LinkedIn's datePosted values
_PAUSE = (2.5, 4.0)  # seconds between scrolls: a person reading, not a crawler
BODY_CHARS = 1500
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_AGE = re.compile(r"^(?:just now|\d+\s*(?:mo|yr|[smhdwy])\b)", re.IGNORECASE)
_TRACKING = re.compile(r"^(?:utm_|trk|fbclid|gclid)", re.IGNORECASE)
_URL = re.compile(r"https?://[^\s]+")
_CUT = re.compile(r"(?:…|\.\.\.)\s*more\b.*$|\s*see (?:more|less)\s*$", re.DOTALL | re.IGNORECASE)
_TARGET = re.compile(r'(?:href|content)="(https?://[^"]+)"')
_NOISE = re.compile(r"^(?:[\d.,KM]+|Like|Comment|Repost|Send|Reply|\u200b)$")  # a post's trailing counts and buttons
_PERMALINK = re.compile(r"/feed/update/urn:li:|/posts/")

# Every post card: LinkedIn's cards carry a componentkey "expanded<token>FeedType_..." (one card per token; empty wrappers are
# skipped). A card's own "… more" button (matched inside the card only) is clicked, then the card is read after a short pause.
# Expanding swaps the card's element, so the card is looked up again by its token after the click.
_POSTS_JS = r"""async () => {
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  const isMore = b => /^(…|\.\.\.)?\s*(see )?more$/i.test((b.innerText || '').trim());
  const cards = () => { const m = new Map();
    for (const el of document.querySelectorAll('[componentkey]')) {
      const key = el.getAttribute('componentkey');
      if (!/FeedType/.test(key) || !el.innerText.trim()) continue;
      const id = key.replace(/^(?:expanded|update-card-|focus)+/, '').split('FeedType')[0];
      if (!m.has(id)) m.set(id, el); }
    return m; };
  const posts = [];
  for (const id of [...cards().keys()]) {
    let card = cards().get(id);
    if (!card) continue;
    const textBefore = card.innerText;
    const more = [...card.querySelectorAll('button')].find(isMore);
    if (more) { more.click(); await sleep(600 + Math.random() * 600); card = cards().get(id) || card; }
    const author = [...card.querySelectorAll('a[href*="/in/"], a[href*="/company/"]')].find(a => a.innerText.trim());
    posts.push({id, name: author ? author.innerText.split('\n')[0].trim() : '', profile: author ? author.href : '',
      text: card.innerText, textBefore, expanded: !!more,
      hrefs: [...card.querySelectorAll('a[href]')].filter(a => /^https?:\/\//.test(a.getAttribute('href'))).map(a => a.href),
      mailtos: [...card.querySelectorAll('a[href^="mailto:"]')].map(a => a.getAttribute('href').slice(7).split('?')[0])});
  }
  return posts; }"""


def is_post_list(parts: list[str]) -> bool:
    """A content search (linkedin.com/search/results/content/) or the signed-in feed (linkedin.com/feed/)."""
    return parts[:3] == ["search", "results", "content"] or parts == ["feed"]


def search_url(keywords: str, window: str = "") -> str:
    """The content search for keywords, newest first. window "day" or "week" limits it to the last 24 hours or the last week."""
    query = {"keywords": keywords, "sortBy": '"date_posted"'}
    if window in _WINDOWS:
        query["datePosted"] = f'"{_WINDOWS[window]}"'
    return "https://www.linkedin.com/search/results/content/?" + urlencode(query, quote_via=quote)


def _tidy(href: str) -> str:
    """An outbound address without tracking parameters. LinkedIn's own redirect wrapper is opened to its target (no request)."""
    u = urlparse(href)
    if u.path.startswith(("/redir/redirect", "/safety/go")) and (u.hostname or "").endswith("linkedin.com"):
        u = urlparse(parse_qs(u.query).get("url", [""])[0])
    kept = [(k, v) for k, v in parse_qsl(u.query) if not _TRACKING.match(k)]
    return urlunparse(u._replace(query=urlencode(kept), fragment=""))


async def _short_link(url: str) -> str:
    """Where an lnkd.in short link points, from one request that does not follow redirects. LinkedIn answers with a redirect
    or with a page that names the destination as its link; the short link is kept when neither is there or the request fails."""
    try:
        await fetch.check_url(url)  # the same public-address check every other fetch makes
        async with AsyncSession(impersonate="chrome") as session:
            response = await session.get(url, allow_redirects=False, timeout=8)
    except Exception:  # noqa: BLE001 - an unresolved short link is still a usable link
        return url
    location = response.headers.get("location", "")
    if location:
        return urljoin(url, location)
    for target in _TARGET.findall(response.text):
        host = urlparse(html.unescape(target)).hostname or ""
        if host and not host.endswith(("linkedin.com", "licdn.com")):
            return html.unescape(target)
    return url


async def _links(hrefs: list[str], resolved: dict[str, str]) -> list[str]:
    """Outbound links of a post, de-tracked, with lnkd.in short links resolved (each distinct link at most once per answer)."""
    out = []
    for href in hrefs:
        clean = _tidy(href)
        host = urlparse(clean).hostname or ""
        if not host or host.endswith("linkedin.com"):
            continue
        if host == "lnkd.in":
            if clean not in resolved:
                resolved[clean] = _tidy(await _short_link(clean))
            clean = resolved[clean]
        if clean not in out:
            out.append(clean)
    return out


def _split(text: str, name: str) -> tuple[list[str], list[str]]:
    """(header, body) lines of a card: the author's name, headline and age come first, the age line ends the header."""
    lines = [ln.strip().replace("\u200b", "") for ln in text.split("\n")]
    lines = [ln for ln in lines if ln]
    if name in lines[:6]:  # a label such as "Feed post" can sit above the name
        lines = lines[lines.index(name):]
    age_at = next((i for i, ln in enumerate(lines[:8]) if _AGE.match(ln)), 1)
    header, body = lines[:age_at + 1], lines[age_at + 1:]
    body = [ln for ln in body if ln not in ("•", "Follow") and "•" not in ln[:12]]
    while body and _NOISE.match(body[-1]):
        body.pop()
    return header, body


def _headline(header: list[str]) -> str:
    """The line between the name and the age (the author's headline), without the connection-degree badge."""
    return next((ln for ln in header[1:-1] if "•" not in ln and not ln.startswith("Follow")), "")


def _body(text: str) -> str:
    """The post's text, whole up to BODY_CHARS."""
    return text if len(text) <= BODY_CHARS else text[:BODY_CHARS] + "…"


async def _post_line(post: dict, resolved: dict[str, str]) -> str:
    header, body_lines = _split(post["text"], post["name"])
    full = _CUT.sub("", "\n".join(body_lines)).strip()  # emails and links come from the whole text, before the cap
    emails = list(dict.fromkeys(_EMAIL.findall(full) + post["mailtos"]))
    links = await _links(post["hrefs"] + [u.rstrip(".,;:!?)") for u in _URL.findall(full)], resolved)
    age = header[-1].split("•")[0].strip() if header and _AGE.match(header[-1]) else "-"
    permalink = next((h.split("?")[0] for h in post["hrefs"] if _PERMALINK.search(h)), "(no permalink in the page)")
    profile = post["profile"].split("?")[0] or "-"
    lines = [f"- {permalink} · {post['name'] or '(unknown)'} · {_headline(header) or '-'} · {profile} · {age}"]
    lines += [f"  {ln}" for ln in (_body(full) or "(no text)").split("\n")]
    lines.append("  links: " + (", ".join(links) or "none"))
    lines.append("  emails: " + (", ".join(emails) or "none"))
    return "\n".join(lines)


async def read_posts(url: str, limit: int) -> tuple[bool, harvest.Harvest]:
    """(hit a checkpoint page, what the scroll read): the posts of a content search or the feed, `limit` at most."""
    async with chrome.session(url, _HINT, settle=4) as page:
        if re.search(r"/checkpoint|/authwall", page.url):
            return True, harvest.Harvest([], "checkpoint", 0, 0.0)
        return False, await harvest.scroll_collect(page, _POSTS_JS, "id", limit, pause=_PAUSE)


async def post_list(url: str, limit: int) -> str:
    """The posts of a content search or of the signed-in feed, as text (see the module docstring for the item shape)."""
    is_feed = urlparse(url).path.rstrip("/") == "/feed"
    blocked, found = await read_posts(url, limit)
    if blocked:
        return ("LinkedIn stopped the read: it showed a checkpoint page (unusual activity or a security check). "
                "Complete it by hand in the agent Chrome, then call again.")
    posts = found.items[:limit]
    resolved: dict[str, str] = {}
    out = [f"LinkedIn {'feed' if is_feed else 'content search'}: {len(posts)} posts"]
    for post in posts:
        out.append(await _post_line(post, resolved))
    out.append(found.note(limit))
    if not posts:
        out.append("(no posts rendered: the account may not be signed in to LinkedIn, or nothing matches)")
    return "\n".join(out)
