"""Instagram lists read through the signed-in agent Chrome: a profile's whole grid, reels, tagged posts, hashtags, and the
account's saved collections with every post in them. The page loads about a dozen posts at a time and unloads the ones that
scrolled away, so harvest.scroll_collect reads after every scroll and merges (a plain read returns the last ~50 only).

Read-only: scrolling and DOM reads. Nothing is liked, saved, followed or opened as a story."""
import re

import chrome
import harvest

_HINT = "call social_fetch again"

# Every post/reel tile in the grid: its link, its kind, and the picture's alt text (Instagram puts the caption there, or an
# auto description such as "Photo by X on December 7. May be an image of ..."), plus the badge that says carousel/clip/pinned.
_GRID_JS = """() => [...document.querySelectorAll('main a[href*="/p/"], main a[href*="/reel/"]')].map(a => {
  const m = (a.getAttribute('href') || '').match(/\\/(p|reel)\\/([\\w-]+)/); if (!m) return null;
  const badge = [...a.querySelectorAll('svg[aria-label]')].map(s => s.getAttribute('aria-label')).join(',');
  return {code: m[2], kind: m[1], alt: ((a.querySelector('img') || {}).alt || '').trim(), badge,
          count: (a.innerText || '').trim().split('\\n')[0]};
}).filter(Boolean)"""

_COLLECTIONS_JS = """() => { const seen = new Set(); const out = [];
  for (const a of document.querySelectorAll('main a[href*="/saved/"]')) {
    const h = a.getAttribute('href'); if (!h || seen.has(h) || /\\/saved\\/?$/.test(h)) continue; seen.add(h);
    out.push({href: h, name: (a.innerText || a.getAttribute('aria-label') || '').trim().split('\\n')[0]}); }
  return out; }"""

_HEAD_JS = "() => (document.querySelector('main') || document.body).innerText.split('\\n').slice(0, 30).join('\\n')"


CAPTION_CHARS = 600  # a saved reel's caption often lists the books/places/steps it is about; 220 cut those mid-title


def _tidy(text: str, limit: int = CAPTION_CHARS) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _line(item: dict) -> str:
    kind = "reel" if item["kind"] == "reel" else "post"
    badge = (item.get("badge") or "").lower()
    extra = "".join(f" · {word}" for key, word in (("carousel", "carousel"), ("pinned", "pinned")) if key in badge)
    count = item.get("count") or ""
    if re.fullmatch(r"[\d.,]+\s?[KMB]?", count):  # a reel tile shows its view count; a post tile its likes/comments on hover only
        extra += f" · {count} views" if kind == "reel" else ""
    url = f"https://www.instagram.com/{'reel' if kind == 'reel' else 'p'}/{item['code']}/"
    return f"- {url} · {kind}{extra}" + (f" · {_tidy(item['alt'])}" if item.get("alt") else "")


def is_list_path(parts: list[str]) -> bool:
    """A profile tab, saved collection or hashtag/location page: lists of posts, as opposed to one post."""
    if not parts or parts[0] in ("p", "reel", "tv", "stories"):
        return False
    return len(parts) >= 2 or parts[0] == "explore"


def _label(parts: list[str], title: str) -> str:
    """What the list is, for its heading: the collection's name from its URL, 'all saved posts', or the page's own title."""
    if len(parts) >= 3 and parts[1] == "saved":
        return "saved: " + ("all posts" if parts[2] == "all-posts" else parts[2].replace("-", " "))
    if len(parts) == 2 and parts[1] == "saved":
        return "all saved posts"
    if len(parts) >= 2:  # a profile tab: "natgeo reels", "natgeo tagged"
        return " ".join(parts[:2])
    return re.sub(r"^\(\d+\+?\)\s*|\s*[•|].*$", "", title)[:80] or "/".join(parts)


async def instagram_list(path: str, limit: int) -> str:
    """The posts of an Instagram page: a profile (`user`), `user/reels`, `user/tagged`, `user/saved` (its collections, then
    every saved post), `user/saved/<name>/<id>` (one collection), `explore/tags/<tag>`. `limit` posts at most."""
    parts = [p for p in path.split("/") if p]
    saved_root = len(parts) == 2 and parts[1] == "saved"
    url = "https://www.instagram.com/" + "/".join(parts) + "/"
    if saved_root:
        url += "all-posts/"
    out: list[str] = []
    async with chrome.session(url, _HINT, settle=5) as page:
        title = await page.title()
        if len(parts) == 1 or parts[0] == "explore":  # a profile or hashtag has a header worth keeping
            head = await page.evaluate(_HEAD_JS)
            out.append(_tidy(head.replace("\n", " · "), 500))
        found = await harvest.scroll_collect(page, _GRID_JS, "code", limit)
    if saved_root:  # the collections are on the Saved page itself, not on All posts
        async with chrome.session(f"https://www.instagram.com/{parts[0]}/saved/", _HINT, settle=4) as page:
            cols = await page.evaluate(_COLLECTIONS_JS)
        if cols:
            out.append(f"{len(cols)} saved collections (read one with its URL):")
            out += [f"  - {c['name'] or '(unnamed)'} · https://www.instagram.com{c['href']}" for c in cols]
    label = _label(parts, title)
    out.append(f"--- {label}: {min(len(found.items), limit)} posts")
    out += [_line(i) for i in found.items[:limit]]
    out.append(found.note(limit))
    if not found.items:
        out.append("(no posts rendered: the page may be private, empty, or Instagram asked for a login)")
    return "\n".join(out)
