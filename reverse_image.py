"""Reverse image search: where a picture appears online, what it shows, and the pictures closest to it.

Three sites are asked at once with a shrunk, metadata-free copy of the picture: Google Lens (what it shows, copies and
lookalikes; through a signed-out tab of the agent Chrome), TinEye (copies, with dates and sizes; its own API, called from
its page in the agent Chrome) and Yandex (lookalikes and copies; plain HTTP). Their pages are merged, and every thumbnail
is compared with the picture itself, because each site ranks by its own idea of alike.
"""
import asyncio
import base64
import html
import io
import json
import re
import time
from collections import Counter
from urllib.parse import urlparse

import numpy as np
from curl_cffi import CurlMime
from curl_cffi.requests import AsyncSession
from PIL import Image, ImageOps

import browser_actions
import chrome
import fetch
import net

SOURCES = ("google_lens", "tineye", "yandex")
FILE_SOURCES = ("google_lens", "tineye")  # the user's own file goes to Yandex only when it is named
MAX_BYTES = 25_000_000
SEND_SIDE = 1200  # px of the longer side sent out: the sites shrink more than this themselves
SOURCE_TIMEOUT = 48  # agents give up on a call at about 60 s
SAME = 0.72  # structure score above which two pictures are the same one, resized or recompressed
PER_SITE = 2
LENS_REDIRECTS = 3
_DATA_URI = re.compile(r"data:image/[\w.+-]+;base64,", re.I)
_WORD = re.compile(r"[^\W\d_]{3,}")
_NOISE = {"the", "and", "for", "with", "from", "this", "that", "you", "your", "image", "images", "photo", "photos", "picture",
          "pictures", "stock", "wallpaper", "free", "download", "pinterest", "instagram", "facebook", "wikipedia", "reddit",
          "youtube", "com", "www", "jpg", "png"}


class ReverseImageError(Exception):
    pass


# ---------- the picture ----------

async def load(image: str) -> tuple[bytes, bool]:
    """(a clean JPEG of the picture, whether it is the user's own file rather than a public link)."""
    image = image.strip()
    if match := _DATA_URI.match(image):
        try:
            return await asyncio.to_thread(prepare, base64.b64decode(image[match.end():], validate=True)), True
        except ValueError as e:
            raise ReverseImageError("the data: link is not valid base64") from e
    if re.match(r"https?://", image, re.I):
        _, kind, data = await fetch.get_checked(image, timeout=20, max_bytes=MAX_BYTES)
        if "html" in kind.lower() or fetch.is_challenge(data):
            data = (await net.http(image, timeout=20)).content  # retried past a bot check
        if data[:300].lstrip()[:1] == b"<" and b"<svg" not in data[:300]:
            raise ReverseImageError("that link opens a web page, not a picture: give the picture's own address "
                                    "(right-click, Copy image address; image_search prints it as img:)")
        return await asyncio.to_thread(prepare, data), False
    try:
        path = browser_actions._upload_path(image)  # noqa: SLF001 - the same rules as attaching a file to a form
    except browser_actions.BrowserError as e:
        raise ReverseImageError(str(e)) from e
    if path.stat().st_size > MAX_BYTES:
        raise ReverseImageError(f"that file is over {MAX_BYTES // 1_000_000} MB")
    return await asyncio.to_thread(lambda: prepare(path.read_bytes())), True


def prepare(data: bytes) -> bytes:
    """Upright, on white, at most SEND_SIDE px, and without the metadata (a phone photo carries the place it was taken)."""
    if len(data) > MAX_BYTES:
        raise ReverseImageError(f"that picture is over {MAX_BYTES // 1_000_000} MB")
    try:
        with Image.open(io.BytesIO(data)) as opened:
            opened.draft("RGB", (SEND_SIDE * 2, SEND_SIDE * 2))
            picture = ImageOps.exif_transpose(opened).convert("RGBA")
    except Exception as e:  # noqa: BLE001 - Pillow raises many kinds for a bad file
        raise ReverseImageError("that is not a picture this can read (JPEG, PNG, WebP, GIF, BMP, TIFF or AVIF)") from e
    if min(picture.size) < 24:
        raise ReverseImageError(f"that picture is only {picture.width}x{picture.height} px, too small to search with")
    picture.thumbnail((SEND_SIDE, SEND_SIDE))
    flat = Image.new("RGB", picture.size, "white")
    flat.paste(picture, mask=picture.getchannel("A"))
    out = io.BytesIO()
    flat.save(out, "JPEG", quality=90)
    return out.getvalue()


# ---------- how alike two pictures are ----------

_N = np.arange(32)
_DCT = np.cos(np.pi * (2 * _N[None, :] + 1) * _N[:, None] / 64)[:8]


def signature(data: bytes) -> tuple[np.ndarray, np.ndarray]:
    """(63 bits of its broad light and dark structure, its colours on a 4x4 grid)."""
    with Image.open(io.BytesIO(data)) as opened:
        picture = opened.convert("RGB")
    grey = np.asarray(picture.convert("L").resize((32, 32), Image.Resampling.LANCZOS), dtype=float)
    low = (_DCT @ grey @ _DCT.T).flatten()[1:]
    colours = np.asarray(picture.resize((4, 4), Image.Resampling.BOX), dtype=float)
    return low > np.median(low), colours


def is_same(row: dict) -> bool:
    return row.get("structure", 0) >= SAME and row.get("colour", 0) >= 0.6


def alike(a: tuple, b: tuple) -> tuple[float, float]:
    """(structure, colour) likeness, 0 to 1. Unrelated pictures score about 0 on structure."""
    different = float(np.mean(a[0] != b[0]))
    return max(0.0, 1 - 2 * different), max(0.0, 1 - float(np.mean(np.abs(a[1] - b[1]))) / 96)


async def _compare(rows: list[dict], picture: bytes) -> None:
    """Sets structure and colour on every row whose thumbnail can be read."""
    mine = signature(picture)
    slots = asyncio.Semaphore(24)

    async def one(row: dict) -> None:
        thumb = row.get("thumb") or ""
        try:
            if match := _DATA_URI.match(thumb):
                data = base64.b64decode(thumb[match.end():])
            elif thumb:
                async with slots:
                    _, _, data = await fetch.get_checked(thumb, timeout=6, max_bytes=2_000_000)
            else:
                return
            row["structure"], row["colour"] = alike(mine, await asyncio.to_thread(signature, data))
        except Exception:  # noqa: BLE001, S110 - a thumbnail that won't load leaves the site's own rank to decide
            pass
    await asyncio.gather(*map(one, rows))


# ---------- the sites ----------

_LENS_SUBMIT = """b64 => {
  const bytes = Uint8Array.from(atob(b64), c => c.charCodeAt(0)), files = new DataTransfer();
  files.items.add(new File([bytes], 'image.jpg', {type: 'image/jpeg'}));
  const form = Object.assign(document.createElement('form'), {method: 'POST', enctype: 'multipart/form-data',
    action: 'https://lens.google.com/v3/upload?hl=en&ep=gsbubb&st=' + Date.now()});
  const input = Object.assign(document.createElement('input'), {type: 'file', name: 'encoded_image'});
  input.files = files.files; form.appendChild(input); document.body.appendChild(form);
  HTMLFormElement.prototype.submit.call(form); }"""
_LENS_EXACT = """() => [...document.querySelectorAll('a[href*="/goto?url="]')].map(a => ({href: a.href,
  lines: a.innerText.split('\\n').map(s => s.trim()).filter(s => s && s !== '·'),
  thumb: [...a.querySelectorAll('img')].map(i => i.src).find(s => s.length > 2000 || s.startsWith('http')) || ''}))"""
_LENS_ROW = re.compile(r'\["(https://encrypted-tbn[^"]+)",\d+,\d+\],\["(https?://[^"]+)",(\d+),(\d+)\]'
                       r'(?:(?!\["https?://).){0,400}?"2003":\[null,"[^"]*","(https?://[^"]+)","((?:[^"\\]|\\.)*)"', re.S)
_SIZE = re.compile(r"^([\d,]+)\s*[x×]\s*([\d,]+)$")
_DAY = re.compile(r"^\d{1,2} \w{3,9} \d{4}$|^\w{3,9} \d{1,2}, \d{4}$|\bago$")


def _unescape(text: str) -> str:
    return html.unescape(json.loads(f'"{text}"'))


def lens_similar(page: str) -> list[dict]:
    """The lookalikes, from the data Lens's result page carries."""
    rows: dict[str, dict] = {}
    for thumb, img, height, width, url, title in _LENS_ROW.findall(html.unescape(page)):
        url = _unescape(url)
        rows.setdefault(url, {"title": _unescape(title), "url": url, "img": _unescape(img), "thumb": _unescape(thumb),
                              "width": int(width), "height": int(height)})
    return list(rows.values())


def lens_exact(links: list[dict]) -> list[dict]:
    """The Exact matches tab: each link's lines are title, date, size and site, some of them missing."""
    rows = []
    for link in links:
        row = {"title": "", "url": link["href"], "thumb": link["thumb"], "exact": True}
        for line in link["lines"]:
            if size := _SIZE.match(line):
                row["width"], row["height"] = (int(n.replace(",", "")) for n in size.groups())
            elif _DAY.search(line):
                row["date"] = line
            elif not row["title"]:
                row["title"] = line
        if row["thumb"]:  # the page's footer links have none
            rows.append(row)
    return rows


def lens_label(text: str) -> str:
    """The first sentence of Google's AI answer about the picture, '' when the page has none."""
    after = text.partition("AI Overview\n")[2]
    line = next((x.strip("⁠ ") for x in after.splitlines() if x.strip("⁠ ")), "")
    if len(line) < 25 or "not available" in line:
        return ""
    return line if len(line) < 300 else line[:300].rsplit(" ", 1)[0] + "..."


def _entry(row: dict) -> tuple:
    return " ".join(re.findall(r"\w+", row["title"].lower()))[:40], row.get("width"), row.get("height")


def lens_known(exact: list[dict], similar: list[dict]) -> list[dict]:
    """Marks the lookalikes that the Exact tab lists too (same title and size); returns the entries it could not place."""
    known = {_entry(row): row for row in similar if row.get("width")}
    unplaced = []
    for row in exact:
        if twin := known.get(_entry(row)):
            twin["exact"], twin["date"] = True, row.get("date", "")
        else:
            unplaced.append(row)
    return unplaced


async def _resolve(page, rows: list[dict], picture: bytes) -> list[dict]:
    """The Exact tab hides each page behind a redirect and Google follows only a few per search, so: the closest ones."""
    await _compare(rows, picture)
    done = []
    for row in sorted(rows, key=lambda r: -r.get("structure", 0))[:LENS_REDIRECTS]:
        try:
            reply = await page.context.request.get(row["url"], max_redirects=0, headers={"referer": page.url}, timeout=6000)
        except Exception:  # noqa: BLE001 - keep what the others gave
            break
        target = reply.headers.get("location", "")
        if not target.startswith("http"):
            break
        done.append({**row, "url": target})
        await asyncio.sleep(0.3)
    return done


async def google_lens(picture: bytes) -> dict:
    async with chrome.clean_session("https://www.google.com/?hl=en", timeout=20, settle=0.5) as page:
        await page.evaluate(_LENS_SUBMIT, base64.b64encode(picture).decode())
        try:
            await page.wait_for_function("location.pathname === '/search' && /\\nExact matches\\n/.test(document.body.innerText)"
                                         " && document.readyState === 'complete' || location.pathname.startsWith('/sorry')", timeout=22_000)
        except Exception as e:
            raise ReverseImageError("Google Lens did not answer") from e
        if "/sorry" in page.url:
            raise ReverseImageError("Google asked for a bot check")
        await asyncio.sleep(1.5)  # the AI line and the last rows arrive just after
        found = {"rows": lens_similar(await page.content()), "label": lens_label(await page.inner_text("body"))}
        tab = await page.evaluate("[...document.querySelectorAll('a')].find(a => a.innerText.trim() === 'Exact matches')?.href || ''")
        if tab:
            await page.goto(tab, wait_until="domcontentloaded", timeout=15_000)
            await asyncio.sleep(1)
            exact = lens_exact(await page.evaluate(_LENS_EXACT))
            found["copies"] = len(exact)
            found["rows"] = await _resolve(page, lens_known(exact, found["rows"])[:40], picture) + found["rows"]
    return found


_TINEYE = """async b64 => {
  const form = new FormData();
  form.append('image', new Blob([Uint8Array.from(atob(b64), c => c.charCodeAt(0))], {type: 'image/jpeg'}), 'image.jpg');
  const read = async reply => { if (!reply.ok) throw new Error('HTTP ' + reply.status); return reply.json(); };
  const best = await read(await fetch('/api/v1/result_json/?sort=score&order=desc&page=1', {method: 'POST', body: form}));
  const out = {best}, list = q => fetch('/api/v1/result_json/' + best.query_hash + '?' + q).then(read).catch(() => null);
  if (best.num_matches > 1) { out.oldest = await list('sort=crawl_date&order=asc&page=1'); out.largest = await list('sort=size&order=desc&page=1'); }
  return out; }"""


def tineye_rows(answer: dict | None) -> list[dict]:
    rows = []
    for match in (answer or {}).get("matches") or []:
        links = [b for b in match.get("backlinks") or [] if b.get("backlink")]
        if not links or "stock" in (match.get("tags") or []) and match.get("promoted"):  # an advertisement
            continue
        first = min(links, key=lambda b: b.get("crawl_date") or "9")
        rows.append({"title": first.get("image_name") or match.get("domain", ""), "url": first["backlink"], "img": first.get("url", ""),
                     "thumb": match.get("image_url", ""), "width": match.get("width", 0), "height": match.get("height", 0),
                     "date": first.get("crawl_date", ""), "promoted": bool(match.get("promoted")), "exact": True})
    return rows


async def tineye(picture: bytes) -> dict:
    async with chrome.session("https://tineye.com/", settle=1) as page:
        if re.search(r"just a moment|attention required", await page.title(), re.I):
            raise ReverseImageError("TinEye's bot check does not let this server in")
        try:
            answer = await page.evaluate(_TINEYE, base64.b64encode(picture).decode())
        except Exception as e:
            why = "too many searches for now, try it again later" if "HTTP 429" in str(e) else str(e).splitlines()[0][-60:]
            raise ReverseImageError(f"TinEye refused the picture ({why})") from e
    found = {"rows": tineye_rows(answer["best"]), "copies": answer["best"].get("num_matches", 0)}
    for key in ("oldest", "largest"):  # sponsored rows come first in every order; TinEye also counts collages and close variants
        listed = [r for r in tineye_rows(answer.get(key)) if not r["promoted"]]
        await _compare(listed, picture)
        found[key] = next((r for r in listed if is_same(r)), None)
    return found


def yandex_rows(page: str) -> dict:
    """The page's own data: sites with the picture or one like it, then lookalikes."""
    state = {}
    for raw in re.findall(r'data-state="([^"]{200,})"', page):
        state = json.loads(html.unescape(raw)).get("initialState") or {}
        if "cbirSites" in state:
            break
    else:
        raise ReverseImageError("Yandex asked for a bot check" if "captcha" in page[:20000].lower() else "Yandex sent an unknown page")
    rows = []
    for site in state["cbirSites"].get("sites") or []:
        original = site.get("originalImage") or {}
        rows.append({"title": site.get("title", ""), "url": site["url"], "img": original.get("url", ""),
                     "thumb": re.sub(r"&[wh]=\d+", "", "https:" + (site.get("thumb") or {}).get("url", "")),  # whole, not cropped
                     "width": original.get("width", 0), "height": original.get("height", 0)})
    tags = [t["text"] for t in (state.get("cbirTags") or {}).get("tags") or []]
    return {"rows": rows, "tags": tags}


async def yandex(picture: bytes) -> dict:
    home = "https://yandex.com/images/search"
    form = CurlMime()
    form.addpart(name="upfile", filename="image.jpg", content_type="image/jpeg", data=picture)
    try:
        async with AsyncSession(impersonate="chrome", timeout=25) as session:
            sent = await session.post(home, multipart=form, params={"rpt": "imageview", "format": "json", "request": json.dumps(
                {"blocks": [{"block": "b-page_type_search-by-image__link"}]})})
            try:
                stored = sent.json()["blocks"][0]["params"]
            except (ValueError, KeyError, IndexError, TypeError) as e:
                raise ReverseImageError("Yandex refused the picture (a bot check, or a limit)") from e
            page = await session.get(home, params={"rpt": "imageview", "url": stored["originalImageUrl"], "cbir_id": stored["cbirId"]})
            return yandex_rows(page.text)
    finally:
        form.close()


_ASK = {"google_lens": google_lens, "tineye": tineye, "yandex": yandex}


# ---------- merging and ranking ----------

def _site(url: str) -> str:
    """pinterest.com for in.pinterest.com and www.pinterest.com; bbc.co.uk stays whole."""
    parts = (urlparse(url).hostname or "").removeprefix("www.").split(".")
    keep = 3 if len(parts) > 2 and len(parts[-1]) == 2 and len(parts[-2]) <= 3 else 2
    return ".".join(parts[-keep:])


def merge(found: dict[str, dict]) -> list[dict]:
    """One row per page, remembering which sites gave it and how high each put it."""
    pages: dict[str, dict] = {}
    for source, answer in found.items():
        places = Counter()
        for row in answer["rows"]:
            kind = "exact" if row.get("exact") else "similar"
            places[kind] += 1  # each site lists its copies and its lookalikes separately
            url = fetch.canonical_url(row["url"])
            key = re.sub(r"^https?://(www\.)?", "", url).rstrip("/")
            page = pages.setdefault(key, {**row, "url": url, "sources": [], "rank": 0.0})
            page["exact"] = page.get("exact") or row.get("exact", False)
            for field in ("title", "img", "thumb", "width", "height", "date"):
                page[field] = page.get(field) or row.get(field)
            if source not in page["sources"]:
                page["sources"].append(source)
                page["rank"] += 1 / (1 + places[kind] / 10)
    return list(pages.values())


def subject(rows: list[dict], tags: list[str]) -> dict[str, float]:
    """The words many different sites use for the picture, with the share of sites using each: what it shows, by majority."""
    sites: dict[str, set] = {}
    for n, text in enumerate(tags):
        for word in set(_WORD.findall(text.lower())) - _NOISE:
            sites.setdefault(word, set()).add(f"tag {n}")
    for row in rows:
        for word in set(_WORD.findall((row.get("title") or "").lower())) - _NOISE:
            sites.setdefault(word, set()).add(_site(row["url"]))
    total = max(1, len({_site(r["url"]) for r in rows}) + len(tags))
    return {w: len(s) / total for w, s in sites.items() if len(s) >= 3 and len(s) / total >= 0.1}


def rank(rows: list[dict], tags: list[str]) -> tuple[list[dict], list[dict]]:
    """(the same picture, similar pictures), closest first; lookalikes that match neither in looks nor in subject are dropped."""
    words = subject(rows, tags)
    most = sum(sorted(words.values(), reverse=True)[:3]) or 1.0
    same, similar = [], []
    for row in rows:
        title = set(_WORD.findall((row.get("title") or "").lower()))
        about = min(1.0, sum(v for w, v in words.items() if w in title) / most)
        compared = "structure" in row
        looks = 0.65 * row["structure"] + 0.35 * row["colour"] if compared else 0.3
        row["looks"] = looks if compared else None
        if row["exact"] or is_same(row):
            row["score"], row["same"] = looks + 0.25 * row["rank"], True
            same.append(row)
        elif looks >= 0.45 or about >= 0.2 or len(row["sources"]) > 1:
            row["score"], row["same"] = 0.45 * looks + 0.35 * about + 0.3 * row["rank"], False  # looks: only the layout, so not shown
            similar.append(row)
    return tuple(_spread(sorted(group, key=lambda r: -r["score"])) for group in (same, similar))


def _spread(rows: list[dict]) -> list[dict]:
    """At most PER_SITE rows of one site ahead of the others: Pinterest alone could fill the list."""
    seen, first, rest = Counter(), [], []
    for row in rows:
        seen[_site(row["url"])] += 1
        (first if seen[_site(row["url"])] <= PER_SITE else rest).append(row)
    return first + rest


# ---------- the answer ----------

def _size(row: dict) -> str:
    return f"{row['width']}x{row['height']}" if row.get("width") and row.get("height") else ""


def _lines(number: int, row: dict) -> str:
    looks = f"{row['looks']:.0%} alike" if is_same(row) else "probably cropped or edited" if row["same"] and row["looks"] is not None else ""
    facts = [_size(row), row.get("date") or "", looks, ", ".join(row["sources"])]
    img = f"\n  img: {row['img']}" if (row.get("img") or "").startswith("http") else ""
    return f"{number}. {(row.get('title') or _site(row['url']))[:140]}\n  {row['url']}\n  {' | '.join(f for f in facts if f)}{img}"


async def search(image: str, num_results: int = 10, match: str = "all", sources: list[str] | None = None) -> str:
    picture, own_file = await load(image)
    names = list(dict.fromkeys(sources or (FILE_SOURCES if own_file else SOURCES)))
    started = time.monotonic()
    answers = await asyncio.gather(*(asyncio.wait_for(_ASK[n](picture), SOURCE_TIMEOUT) for n in names), return_exceptions=True)
    found = {n: a for n, a in zip(names, answers) if isinstance(a, dict)}
    failed = {n: "too slow" if isinstance(a, TimeoutError) else str(a).splitlines()[0][:150] if str(a) else type(a).__name__
              for n, a in zip(names, answers) if not isinstance(a, dict)}
    if not found:
        raise ReverseImageError("no site answered. " + "; ".join(f"{n}: {why}" for n, why in failed.items()))
    rows = merge(found)
    try:  # inside what is left of the client's minute
        await asyncio.wait_for(_compare(rows, picture), max(3, min(12, 57 - (time.monotonic() - started))))
    except TimeoutError:
        pass
    tags = found.get("yandex", {}).get("tags", [])
    same, similar = rank(rows, tags)

    out = []
    if label := found.get("google_lens", {}).get("label"):
        out.append(f"What it shows (Google's AI, may be wrong): {label}")
    if tags:
        out.append("Yandex describes it as: " + ", ".join(tags[:5]))
    if known := found.get("google_lens", {}).get("copies"):
        out.append(f"Google Lens lists {known:,} pages with this picture.")
    copies = found.get("tineye", {})
    if copies:
        out.append(f"TinEye knows {copies['copies']:,} copies." if copies["copies"] else "TinEye knows no copies.")
        for key, word in (("oldest", "First seen"), ("largest", "Largest")):
            if row := copies.get(key):
                out.append(f"{word}: {row['date'] if key == 'oldest' else _size(row)} at {row['url']}")
    for wanted, heading, group in (("exact", "The same picture", same), ("similar", "Similar pictures", similar)):
        if match in ("all", wanted):
            shown = "\n".join(_lines(n, row) for n, row in enumerate(group[:num_results], 1))
            out.append(f"\n== {heading} ({min(len(group), num_results)} of {len(group)} found) ==\n{shown or 'None found: it may not be online, or not indexed yet.'}")
    note = "asked: " + ", ".join(found) + "".join(f"; {n} failed: {why}" for n, why in failed.items())
    if own_file and "yandex" not in names:
        note += "; not asked: yandex (your own files go there only when sources names it)"
    return "\n".join(out).strip() + f"\n\n({note})"
