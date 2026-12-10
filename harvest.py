"""Read every item of a long page, not just the first screenful.

Feeds, grids and saved lists load as you scroll, and most of them also unload what scrolled away (Instagram keeps about
50 posts in the page at once), so reading the page after scrolling returns only the last few dozen. These helpers read
after EVERY scroll and merge: new items are added in the order they appeared, nothing already read is lost, and the
loop ends for a stated reason (enough items, the end of the list, the time budget, or the site stopped giving more).

Read-only: the only input is the mouse wheel, paced like a person scrolling. Nothing is clicked or typed.
"""
import asyncio
import os
import random
import time

MAX_SECONDS = int(os.environ.get("SOCIAL_MAX_SECONDS", "600"))  # a hard stop however long the list is


def budget(want: int) -> int:
    """Seconds a read of `want` items may take: about 2.5 items a second at a human pace, plus slack, within MAX_SECONDS."""
    return int(min(MAX_SECONDS, 60 + want * 0.8))


class Harvest:
    """What a scroll-and-read pass found: items in page order, and why it stopped."""

    def __init__(self, items: list, why: str, rounds: int, seconds: float):
        self.items, self.why, self.rounds, self.seconds = items, why, rounds, seconds

    @property
    def complete(self) -> bool:
        """True when the end of the list was reached (nothing more exists), not when a limit stopped the loop."""
        return self.why == "end of the list"

    def note(self, want: int) -> str:
        """One line for the agent: how many were read, and how to get more when the loop stopped early."""
        got = min(len(self.items), want) if self.why == "enough" else len(self.items)
        if self.complete:
            return f"({got} items: the whole list, read in {self.rounds} scrolls)"
        if self.why == "enough":
            return f"({got} items, as requested; more exist: ask for a larger num_results to read further)"
        return (f"({got} items, then it stopped: {self.why}. Ask again with a larger num_results to try further, "
                f"or wait a minute if the site was slow)")


async def _position(page) -> tuple[float, float, float]:
    """(scrollY, viewport height, page height) of the page, or of the scrolled container when the page itself doesn't scroll."""
    return tuple(await page.evaluate(
        "() => { const e = document.scrollingElement || document.documentElement;"
        " return [e.scrollTop, innerHeight, e.scrollHeight]; }"))


async def _scroll(page) -> None:
    """One human-sized wheel turn: most of a screen, with a little jitter, the pointer somewhere over the content."""
    _, height, _ = await _position(page)
    await page.mouse.move(random.randint(300, 700), random.randint(250, 500))
    await page.mouse.wheel(0, int(height * random.uniform(0.7, 0.95)))


async def scroll_collect(page, read_js: str, key: str, want: int, seconds: int = 0, patience: float = 18,
                         max_rounds: int = 600, pause: tuple[float, float] = (1.4, 2.6)) -> Harvest:
    """Scroll `page` and read it after every turn. `read_js` returns a list of objects; `key` names the field that identifies
    one (a URL or an id), so an item seen twice is kept once. Stops at `want` items, at the end of the list (the page is at
    its bottom and neither a new item nor a taller page has appeared for `patience` seconds: a lazy loader can take
    several seconds per batch, so a short wait mistakes a slow load for the end), or after `seconds`."""
    seen: dict = {}
    seconds = seconds or budget(want)
    start = time.monotonic()
    bottom_since = None  # when the page first sat at its bottom with nothing new: the clock `patience` runs on
    rounds, last_height, why = 0, -1.0, ""
    while True:
        batch = await page.evaluate(read_js)
        changed = False
        for item in batch or []:
            k = item.get(key)
            if k and k not in seen:
                seen[k] = item
                changed = True
        if len(seen) >= want:
            why = "enough"
            break
        y, vh, height = await _position(page)
        if height != last_height:
            last_height, changed = height, True
        now = time.monotonic()
        if changed or y + vh < height - 8:
            bottom_since = None
        elif bottom_since is None:
            bottom_since = now
        if bottom_since is not None and now - bottom_since >= patience:
            why = "end of the list"
            break
        if now - start > seconds:
            why = f"the {seconds}s time budget ran out"
            break
        rounds += 1
        if rounds >= max_rounds:
            why = "the scroll limit was reached"
            break
        await _scroll(page)
        await asyncio.sleep(random.uniform(*pause))
    return Harvest(list(seen.values()), why, rounds, time.monotonic() - start)


def merge_lines(have: list[str], new: list[str]) -> list[str]:
    """Append what `new` adds to `have` when both are a page's text lines read at different scroll positions. The two overlap
    (a page that only grows: `have` is the start of `new`; a page that unloads what scrolled away: the end of `have` is the
    start of `new`), so find where they line up and add what follows. Lines such as "Like" repeat on every post, so the
    alignment is the one that matches the MOST lines in a row, not the first place the last few lines occur. A line that
    changed since the last read (a counter) is skipped by also trying the lines just before the end. With no overlap
    everything new is added after a break marker."""
    new = [ln for ln in new if ln.strip()]
    if not have:
        return new
    if not new:
        return have
    best_len, best = 0, None  # (lines matched in a row, have's cut point, where the new part starts in `new`)
    for back in range(1, min(6, len(have)) + 1):
        anchor = have[-back]
        for j, ln in enumerate(new):
            if ln != anchor:
                continue
            run = 1
            while run < len(have) - back + 1 and j - run >= 0 and new[j - run] == have[-back - run]:
                run += 1
            if run > best_len:
                best_len, best = run, (len(have) - back + 1, j + 1)
    if best and best_len >= min(3, len(have)):
        cut, start = best
        return have[:cut] + new[start:]
    seen = set(have[-400:])
    fresh = [ln for ln in new if ln not in seen]
    return have + (["…"] if fresh else []) + fresh


async def scroll_text(page, read_js: str, want_chars: int, seconds: int = 0, patience: float = 14,
                      max_rounds: int = 400, pause: tuple[float, float] = (1.4, 2.6)) -> tuple[list[str], str]:
    """For pages with no repeating element to key on (a Quora question, a Facebook page): read the text after every turn
    and merge the lines (`merge_lines`). Returns (lines, why it stopped), ending as scroll_collect does."""
    lines: list[str] = []
    seconds = seconds or budget(want_chars // 250)
    start = time.monotonic()
    bottom_since = None
    rounds, last_height, why = 0, -1.0, ""
    while True:
        text = await page.evaluate(read_js)
        merged = merge_lines(lines, str(text or "").split("\n"))
        changed = len(merged) > len(lines)
        lines = merged
        if sum(len(ln) + 1 for ln in lines) >= want_chars:
            why = "enough"
            break
        y, vh, height = await _position(page)
        if height != last_height:
            last_height, changed = height, True
        now = time.monotonic()
        if changed or y + vh < height - 8:
            bottom_since = None
        elif bottom_since is None:
            bottom_since = now
        if bottom_since is not None and now - bottom_since >= patience:
            why = "end of the page"
            break
        if now - start > seconds:
            why = f"the {seconds}s time budget ran out"
            break
        rounds += 1
        if rounds >= max_rounds:
            why = "the scroll limit was reached"
            break
        await _scroll(page)
        await asyncio.sleep(random.uniform(*pause))
    return lines, why
