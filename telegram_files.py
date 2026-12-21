"""Get files from Telegram: book bots and file channels, with the user's own Telegram login (personal_chat.py's
Telethon session).

- bots(): list Telegram bots in the user's chats (e.g. a personal Z-Library bot).
- ask(bot, text): send a message to a BOT and return its replies (text, numbered buttons, attached files).
- click(bot, message_id, button): press one of a bot reply's buttons and return what the bot answers.
- find(query): search the user's chats and channels for messages that carry a file.
- download(chat, message_id): save a message's file (from a bot, channel or group the user is in).

Messages are only ever sent to bots (Telegram marks bot accounts): never to a person, group or channel, so the
agent can't talk to anyone in the user's name. Every sent message and button press is logged to
state/telegram-sent.jsonl.
"""
import json
import re
import time
from datetime import UTC, datetime
from pathlib import Path

import personal_chat as pc
from store import STATE

SENT_LOG = STATE / "telegram-sent.jsonl"  # the owner's; _sent_log() is the caller's


def _sent_log():
    import profiles

    return SENT_LOG if profiles.is_owner() else profiles.state_dir() / SENT_LOG.name
REPLY_WAIT = 25  # seconds to wait for a bot's reply
MAX_FILE_BYTES = 2 * 1024**3
BOT_TEXT_CAP = 2000


class NotABot(ValueError):
    pass


async def _session(work):
    """The saved login (never without one), one request at a time, paced like the read tools."""
    import asyncio

    from telethon import errors

    if not pc._login_mark().exists():
        raise pc.NeedsLogin("Telegram is not logged in. " + pc.TELEGRAM_STEPS)
    async with pc._tg_lock:
        await asyncio.sleep(max(0.0, pc._tg_last + pc.PACE_SECONDS - time.monotonic()))
        client = pc._new_client()
        try:
            await client.connect()
            if not await client.is_user_authorized():
                pc._login_mark().unlink(missing_ok=True)
                raise pc.NeedsLogin("The Telegram session is no longer valid. " + pc.TELEGRAM_STEPS)
            return await work(client)
        except errors.RPCError as e:
            raise pc._flood(e) from None
        finally:
            pc._tg_last = time.monotonic()
            await client.disconnect()
            pc._lock_session_files()


def _log(**row) -> None:
    _sent_log().parent.mkdir(parents=True, exist_ok=True)
    with _sent_log().open("a") as f:
        f.write(json.dumps({"time": datetime.now(UTC).isoformat(timespec="seconds"), **row}, ensure_ascii=False) + "\n")


async def _bot(client, bot: str):
    """The bot's entity; refuses anything that is not a bot account."""
    name = bot.strip()
    if not name:
        raise ValueError("bot is required, e.g. @SomeBooksBot")
    entity = await client.get_entity(int(name) if name.lstrip("-").isdigit() else name)
    if not getattr(entity, "bot", False):
        raise NotABot(f"{name} is not a bot. Messages are only sent to bots, never to people, groups or channels.")
    return entity


def _file_line(m) -> str:
    f = m.file
    if not f:
        return ""
    size = f"{f.size / 1e6:,.1f} MB" if f.size else "size unknown"
    return f"file: {f.name or (f.mime_type or 'file')} · {size}"


def _clean_bot(text: str) -> str:
    """Keep line breaks in bot menus and search lists while stripping control chars and capping length."""
    cleaned = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]+", " ", text or "")
    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()[:BOT_TEXT_CAP]


def _show(m, chat_ref: str) -> str:
    """One message as the agent sees it: id, text, numbered buttons, its file and how to save it."""
    lines = [f"[message {m.id}] {m.date.astimezone():%Y-%m-%d %H:%M}"]
    if m.message:
        lines.append(_clean_bot(m.message))
    n = 0
    for row in m.buttons or []:
        labels = []
        for b in row:
            url = getattr(b, "url", None)
            labels.append(f"({n}) {b.text}" + (f" -> {url}" if url else ""))
            n += 1
        lines.append("buttons: " + "  ".join(labels))
    if m.file:
        lines.append(_file_line(m) + f" · save: download(target=\"tg:{chat_ref}/{m.id}\")")
    return "\n".join(lines)


def _ref(entity) -> str:
    username = getattr(entity, "username", None)
    return f"@{username}" if username else str(entity.id)


async def _replies(client, entity, after_id: int, wait: float, watch: dict | None = None) -> list:
    """The bot's messages newer than after_id, plus any message in `watch` ({id: its edit_date}) the bot has
    edited since (bots often answer a button press by editing the menu). Waits up to `wait` s for the first,
    then until nothing new arrives for 3 s, so a multi-part answer comes back whole."""
    import asyncio

    deadline, got, quiet_since = time.monotonic() + wait, {}, None
    while time.monotonic() < deadline:
        found = [m async for m in client.iter_messages(entity, min_id=after_id, limit=20) if not m.out]
        if watch:
            for m in await client.get_messages(entity, ids=list(watch)):
                if m and m.edit_date and m.edit_date != watch[m.id]:
                    found.append(m)
        before = len(got)
        got.update({m.id: m for m in found})
        if got and len(got) == before:
            quiet_since = quiet_since or time.monotonic()
            if time.monotonic() - quiet_since > 3:
                break
        else:
            quiet_since = None
        await asyncio.sleep(1.5)
    return sorted(got.values(), key=lambda m: m.id)


async def ask(bot: str, text: str, wait: int = REPLY_WAIT) -> str:
    """Send text to a bot and return its replies: text, numbered buttons, files (with how to save each)."""
    if not text.strip():
        raise ValueError("text is required: what to send the bot, e.g. a book title or /start")

    async def work(client):
        entity = await _bot(client, bot)
        sent = await client.send_message(entity, text.strip())
        _log(action="send", bot=_ref(entity), text=text.strip()[:500])
        return entity, await _replies(client, entity, sent.id, wait)

    entity, replies = await _session(work)
    ref = _ref(entity)
    body = "\n\n".join(_show(m, ref) for m in replies) or f"(no reply from {ref} within {wait} s; ask again or wait longer)"
    return pc.wrap("telegram", f"{ref} replied:\n{body}")


async def click(bot: str, message_id: int, button: str) -> str:
    """Press a button of one of the bot's messages: its number from ask/click output, or its exact label."""
    async def work(client):
        entity = await _bot(client, bot)
        msg = await client.get_messages(entity, ids=int(message_id))
        if not msg or not msg.buttons:
            raise ValueError(f"message {message_id} from {bot} has no buttons")
        flat = [b for row in msg.buttons for b in row]
        pick = (flat[int(button)] if str(button).strip().isdigit() and int(button) < len(flat)
                else next((b for b in flat if b.text.strip().casefold() == str(button).strip().casefold()), None))
        if pick is None:
            raise ValueError(f"no button {button!r}; buttons: " + ", ".join(f"({i}) {b.text}" for i, b in enumerate(flat)))
        if getattr(pick, "url", None):
            return entity, [], f"that button is a link: {pick.url}"
        last = (await client.get_messages(entity, limit=1))[0].id
        await pick.click()
        _log(action="click", bot=_ref(entity), message=int(message_id), button=pick.text)
        return entity, await _replies(client, entity, last, REPLY_WAIT, {msg.id: msg.edit_date}), ""

    entity, replies, note = await _session(work)
    if note:
        return note
    ref = _ref(entity)
    return pc.wrap("telegram", "\n\n".join(_show(m, ref) for m in replies) or "(the bot did not answer the press)")


async def bots() -> str:
    """List Telegram bot accounts in the user's chats, so the agent can discover a personal book bot."""
    async def work(client):
        found = []
        async for d in client.iter_dialogs(limit=200):
            if getattr(d.entity, "bot", False):
                found.append(f"{_ref(d.entity)} · {pc._clean(d.name or '?')}")
        return found

    rows = await _session(work)
    return pc.wrap("telegram", "\n".join(rows) or "(no bots in your Telegram chats)")


async def find(query: str, limit: int = 20) -> str:
    """Messages with a file across the user's chats and channels (Telegram's global search, documents only)."""
    from telethon.tl.types import InputMessagesFilterDocument

    if not query.strip():
        raise ValueError("query is required")

    async def work(client):
        return [m async for m in client.iter_messages(None, search=query.strip(), filter=InputMessagesFilterDocument,
                                                      limit=max(1, min(limit, 100)))]

    found = await _session(work)
    from telethon.utils import get_display_name

    lines = [f"{get_display_name(m.chat) if m.chat else '?'} · " + _show(m, _ref(m.chat) if m.chat else str(m.chat_id))
             for m in found]
    return pc.wrap("telegram", "\n\n".join(lines) or f"(no files matching {query!r} in your chats and channels)")


TARGET = re.compile(r"^tg:(@?[\w-]+)/(\d+)$")


async def download(target: str, folder: Path) -> str:
    """Save the file of message tg:CHAT/ID (CHAT: @username or numeric id, as ask/click/find print it) into
    folder, under the file's own name; never over an existing file."""
    m = TARGET.match(target.strip())
    if not m:
        raise ValueError('target must look like tg:@SomeBot/1234 or tg:-1001234567/89 (from telegram output)')
    chat, msg_id = m[1], int(m[2])

    async def work(client):
        entity = await client.get_entity(int(chat) if chat.lstrip("-").isdigit() else chat)
        msg = await client.get_messages(entity, ids=msg_id)
        if not msg or not msg.file:
            raise ValueError(f"message {msg_id} in {chat} has no file")
        if (msg.file.size or 0) > MAX_FILE_BYTES:
            raise ValueError(f"the file is {msg.file.size / 1e9:.1f} GB, over the {MAX_FILE_BYTES / 1e9:.0f} GB cap")
        name = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", msg.file.name or f"telegram-{msg_id}{msg.file.ext or ''}").strip(" .")
        folder.mkdir(parents=True, exist_ok=True)
        path, n = folder / name, 1
        while path.exists():
            path, n = folder / f"{Path(name).stem} ({n}){Path(name).suffix}", n + 1
        part = path.with_name(path.name + ".part")
        try:
            await client.download_media(msg, file=str(part))
            part.replace(path)
        finally:
            part.unlink(missing_ok=True)
        return path

    path = await _session(work)
    return f"saved {path.stat().st_size:,} bytes to {path}"
