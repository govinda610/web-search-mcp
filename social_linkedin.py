"""LinkedIn posts read through the signed-in agent Chrome: a content search (posts matching keywords, newest first) and the
account's own feed. The answer leads with a one-line digest of every post (label and tags - author - first line - link; tags:
[direct] employer's own voice, [board] a reposting page, [entry-level] interns/freshers/0-2 years), then one compact block
per post: header line (permalink, or "author <page>" when the card exposes no permalink, plus author, headline, age), a body
excerpt, its outbound links (resolved, capped) and any email addresses in it. Before a card's text is read, that card's own
"… more" button is pressed, so the text is whole. lnkd.in short links are resolved with one request each (their first redirect
only).

Read-only: DOM text and links. Nothing is reacted to, commented on, or connected; the only click is a post's own expander."""
import html
import re
import unicodedata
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
BODY_CHARS = 400  # body excerpt per post: enough to judge the opening; links/emails still come from the whole text
DIGEST_CHARS = 72  # the digest line's excerpt of the post's first line
HEADING_CHARS = 120  # a post's first line, at most this long, is its heading for the bare-word "hiring" test
LINKS_MAX = 5  # outbound links shown per post; the rest is counted
_HIRING = (  # plain phrases that mark a post as offering work (the company's or a recruiter's voice)
    "we are hiring", "we're hiring", "we’re hiring", "we are looking for", "hiring for", "is hiring", "hiring alert",
    "now hiring", "join our team", "apply now", "apply here", "open role", "open position", "dm your resume",
    "send your resume", "share your cv")
_SEEKING = (  # plain phrases that mark a post as looking for work (the candidate's voice)
    "open to work", "open to new opportunities", "available to join", "looking for a job", "looking for opportunities",
    "seeking opportunities", "seeking a role", "#opentowork", "i'm looking for", "i’m looking for", "i am looking for")
_FIRST_PERSON = re.compile(r"\bi\s*(?:am|'m|’m|will)\b|\bmy\b", re.IGNORECASE)  # gates "immediate joiner"
# [entry-level]: the post is for interns, freshers or 0-2 years (marked, never dropped: the agent decides)
_ENTRY = re.compile(r"\b(?:interns?|internships?|freshers?|apprentices?(?:hip)?|trainees?|entry[- ]level|off[- ]campus"
                    r"|campus (?:hiring|drive)|0\s*(?:[-–]\s*[12]|\+)?\s*(?:yrs?|years?))\b", re.IGNORECASE)
# [direct]: the employer's own voice (a hiring manager, an in-house recruiter, the company's page about its own role)
_DIRECT = re.compile(r"\b(?:we(?:'re|’re| are) (?:hiring|looking for)|i(?:'m|’m| am) hiring|join (?:our|my) team"
                     r"|(?:my|our) team is (?:hiring|growing|looking))\b", re.IGNORECASE)
# [board]: a page that reposts other companies' openings (named like a job board, or posting again in the same read)
_BOARD_NAME = re.compile(r"jobs?\b|careers?\b|hiring|openings|vacanc|placements?|recruit|intern|walk-?in|alerts?",
                         re.IGNORECASE)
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
      hrefs: [...card.querySelectorAll('a[href]')].filter(a => /^https?:\/\//.test(a.href)).map(a => a.href),
      mailtos: [...card.querySelectorAll('a[href^="mailto:"]')].map(a => a.getAttribute('href').slice(7).split('?')[0])});
  }
  return posts; }"""


# The account's own connections, newest first: a card is the largest box around a person's links that holds nobody else.
_CONNECTIONS_JS = r"""() => {
  const at = a => a.href.split('?')[0], found = new Map();
  for (const a of document.querySelectorAll('main a[href*="/in/"]')) {
    const lines = a.innerText.split('\n').map(s => s.trim()).filter(Boolean), url = at(a);
    if (!lines.length || found.has(url)) continue;
    let card = a;
    while (card.parentElement && [...card.parentElement.querySelectorAll('a[href*="/in/"]')].every(o => at(o) === url)) card = card.parentElement;
    found.set(url, {id: url, name: lines[0], headline: lines.slice(1).join(' '), on: (card.innerText.match(/Connected on ([A-Z][a-z]+ \d+, \d{4})/) || [])[1] || ''});
  }
  return [...found.values()]; }"""


def is_connections(parts: list[str]) -> bool:
    """The signed-in account's own connections (linkedin.com/mynetwork/invite-connect/connections/)."""
    return parts == ["mynetwork", "invite-connect", "connections"]


async def connections(url: str, limit: int) -> str:
    """Who the account is connected with, the newest first: one line each with the profile, name, headline and the day they connected."""
    async with chrome.session(url, _HINT, settle=4) as page:
        if re.search(r"/checkpoint|/authwall|/login", page.url):
            return "LinkedIn stopped the read: it showed a login or checkpoint page. Complete it by hand in the agent Chrome, then call again."
        found = await harvest.scroll_collect(page, _CONNECTIONS_JS, "id", limit, pause=_PAUSE)
    people = found.items[:limit]
    lines = [f"- {one['id']} · {one['name']} · {' '.join(one['headline'].split()) or '-'} · connected {one['on'] or '-'}" for one in people]
    return "\n".join([f"LinkedIn connections, newest first: {len(people)}", *lines, found.note(limit)])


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


def _age(header: list[str]) -> str:
    """When the post went up: the age part of the header's last line ("2h · ...")."""
    return header[-1].split("•")[0].strip() if header and _AGE.match(header[-1]) else "-"


def _permalink(post: dict) -> str:
    """The post's own address, tracking query dropped; LinkedIn cards carry it among the card's links."""
    return next((h.split("?")[0] for h in post["hrefs"] if _PERMALINK.search(h)), "")


def _post_link(post: dict) -> str:
    """The post's permalink when the card carries one. Search-result cards usually do not (the activity ids sit in the page's
    data, not on the cards), so the fallback is the author's page, marked "author" so it is never mistaken for the post."""
    permalink = _permalink(post)
    if permalink:
        return permalink
    profile = post["profile"].split("?")[0]
    return f"author {profile}" if profile else "(no link in the page)"


def _first_line(body_lines: list[str]) -> str:
    """The first body line that says something (not a hashtag pile or a bare link), flattened to one line."""
    for ln in body_lines:
        flat = re.sub(r"\s+", " ", ln).strip()
        if len(flat) >= 12 and not flat.startswith(("#", "http")):
            return flat
    return "(no text)"


def _label(text: str) -> str:
    """[hiring]/[seeking]/[unclear] for a post, from plain phrase evidence in its text: the earliest phrase wins; if both
    sides match, whichever phrase sits first decides. "immediate joiner" counts only in a first-person post. With no phrase,
    the bare word "hiring" in the post's first line ("*Hiring*", "OFF CAMPUS HIRING") still means hiring; further down it is
    usually commentary about hiring ("the AI job market has split"), which stays unclear."""
    low = text.lower().replace("*", "")
    hits = [(low.find(p), kind) for kind, phrases in (("hiring", _HIRING), ("seeking", _SEEKING)) for p in phrases]
    if "immediate joiner" in low and _FIRST_PERSON.search(low):
        hits.append((low.find("immediate joiner"), "seeking"))
    hits = [(at, kind) for at, kind in hits if at >= 0]
    if not hits:
        heading = low.strip().split("\n", 1)[0][:HEADING_CHARS]
        return "[hiring]" if re.search(r"\bhiring\b", heading) else "[unclear]"
    first = min(at for at, _ in hits)
    return f"[{next(kind for at, kind in hits if at == first)}]"


def _marks(post: dict, body: str, times_in_read: int) -> str:
    """Who is posting and for what level, as tags after the label: [direct] or [board], then [entry-level]. A company page
    named like a job board, or a page posting twice in one read without the employer's voice, is a board."""
    is_page = "/company/" in post["profile"]
    text = body.replace("#", "").replace("*", "")  # "We're #hiring", "*We're Hiring*"
    if is_page and _BOARD_NAME.search(post["name"]):
        who = "[board]"
    elif _DIRECT.search(text):
        who = "[direct]"
    elif is_page and times_in_read > 1:
        who = "[board]"
    else:
        who = ""
    return who + ("[entry-level]" if _ENTRY.search(body) else "")


def _body(text: str) -> str:
    """The post's text, whole up to BODY_CHARS."""
    return text if len(text) <= BODY_CHARS else text[:BODY_CHARS] + "…"


async def _post_line(post: dict, header: list[str], body_lines: list[str], resolved: dict[str, str]) -> str:
    """One post as text: a tight header line, the body excerpt, then its links and emails (each only when present)."""
    full = _CUT.sub("", "\n".join(body_lines)).strip()  # emails and links come from the whole text, before the cap
    emails = list(dict.fromkeys(_EMAIL.findall(full) + post["mailtos"]))
    links = await _links(post["hrefs"] + [u.rstrip(".,;:!?)") for u in _URL.findall(full)], resolved)
    lines = [f"- {_post_link(post)} · {post['name'] or '(unknown)'} · {_headline(header) or '-'} · {_age(header)}"]
    lines += [f"  {ln}" for ln in (_body(full) or "(no text)").split("\n")]
    if links:
        shown = links[:LINKS_MAX]
        more = f" (+{len(links) - len(shown)} more)" if len(links) > LINKS_MAX else ""
        lines.append("  links: " + ", ".join(shown) + more)
    if emails:
        lines.append("  emails: " + ", ".join(emails))
    return "\n".join(lines)


async def read_posts(url: str, limit: int) -> tuple[bool, harvest.Harvest]:
    """(hit a checkpoint page, what the scroll read): the posts of a content search or the feed, `limit` at most."""
    async with chrome.session(url, _HINT, settle=4) as page:
        if re.search(r"/checkpoint|/authwall", page.url):
            return True, harvest.Harvest([], "checkpoint", 0, 0.0)
        return False, await harvest.scroll_collect(page, _POSTS_JS, "id", limit, pause=_PAUSE)


async def post_list(url: str, limit: int) -> str:
    """The posts of a content search or of the signed-in feed, as text. A one-line digest comes first (every post the read
    saw, however long the whole answer), then one compact block per post (see the module docstring for the item shape)."""
    is_feed = urlparse(url).path.rstrip("/") == "/feed"
    blocked, found = await read_posts(url, limit)
    if blocked:
        return ("LinkedIn stopped the read: it showed a checkpoint page (unusual activity or a security check). "
                "Complete it by hand in the agent Chrome, then call again.")
    posts = found.items[:limit]
    resolved: dict[str, str] = {}
    splits = []
    for post in posts:
        splits.append(_split(post["text"], post["name"]))
    # the post itself, without the author's headline; NFKC turns "𝗕𝗼𝗹𝗱" lettering back into plain letters for the tests
    bodies = [unicodedata.normalize("NFKC", "\n".join(body_lines)) for _, body_lines in splits]
    labels = [_label(body) for body in bodies]
    names = [post["name"] for post in posts]
    marks = [_marks(post, body, names.count(post["name"])) for post, body in zip(posts, bodies)]
    counts = {k: labels.count(k) for k in ("[hiring]", "[seeking]", "[unclear]")}
    tally = {k: sum(k in m for m in marks) for k in ("[direct]", "[board]", "[entry-level]")}
    out = [(f"LinkedIn {'feed' if is_feed else 'content search'}: {len(posts)} posts "
            f"({counts['[hiring]']} hiring, {counts['[seeking]']} seeking, {counts['[unclear]']} unclear; "
            f"{tally['[direct]']} direct, {tally['[board]']} board; {tally['[entry-level]']} entry-level)")]
    for n, (post, (header, body_lines)) in enumerate(zip(posts, splits), 1):
        text = _first_line(body_lines)
        out.append(f"{n}. {labels[n - 1]}{marks[n - 1]} {(post['name'] or '(unknown)')[:40]} · {_age(header)} · "
                   f"{text[:DIGEST_CHARS]}{'…' if len(text) > DIGEST_CHARS else ''} · {_post_link(post)}")
    for post, (header, body_lines) in zip(posts, splits):
        out.append(await _post_line(post, header, body_lines, resolved))
    out.append(found.note(limit))
    if not posts:
        out.append("(no posts rendered: the account may not be signed in to LinkedIn, or nothing matches)")
    return "\n".join(out)
