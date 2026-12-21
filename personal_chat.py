"""WhatsApp (wacli) and Telegram (Telethon), READ-ONLY (R-029 s2.4, s2.5).

Both are unofficial user-account clients: WhatsApp may ban the number, Telegram's user-client use is a ToS grey
zone. The user accepted that on 2026-12-04 for reading only. Rules kept here:
- WhatsApp: only the allowlisted wacli commands in WACLI_READ run, always with --read-only (and WACLI_READONLY=1).
  We read wacli's local SQLite mirror; we never sync, pair, or send. The user runs `wacli auth` / `wacli sync`.
- Telegram: only the _ReadOnlyTelegram wrapper touches Telethon (dialogs + message history). No send, forward,
  join, leave, delete, or mark-read call exists in this file. FloodWait is reported, never slept through.
- Sending is OFF. PERSONAL_CHAT_SEND (default 0) is the one switch; send_message() below is where a send
  function would go, and it refuses even when the switch is 1 because nothing is implemented.
- Tokens, api_hash, session data and login codes never appear in any output. The Telegram login prompts live
  in telegram_login() (a human terminal, getpass), never in an agent tool.
Run `uv run personal_chat.py telegram-login` or `... whatsapp-steps` from your own terminal."""
import asyncio
import json
import os
import re
import shutil
import sys
import time
from datetime import datetime
from pathlib import Path

from personal import _since, wrap

ROOT = Path(__file__).parent
STATE = ROOT / "state"
WACLI_VERSION = "0.26.1"
WACLI_READ = {("auth", "status"), ("doctor",), ("chats", "list"), ("messages", "list"), ("messages", "search")}
SESSION = STATE / "telegram.session"  # the owner's; another profile's is in state/profiles/NAME/ (_session())
LOGIN_MARK = STATE / "telegram.login-ok"  # written only by telegram_login(); adapters never connect without it


def _session() -> Path:
    """The calling profile's Telegram session file: each person signs in to their own Telegram."""
    import profiles

    return SESSION if profiles.is_owner() else profiles.state_dir() / SESSION.name


def _login_mark() -> Path:
    import profiles

    return LOGIN_MARK if profiles.is_owner() else profiles.state_dir() / LOGIN_MARK.name


def _wacli_env() -> dict:
    """wacli's environment: another profile's WhatsApp store is its own (state/profiles/NAME/wacli)."""
    import profiles

    env = {**os.environ, "WACLI_READONLY": "1"}
    if not profiles.is_owner():
        env["WACLI_STORE_DIR"] = str(profiles.state_dir() / "wacli")
    return env
TEXT_CAP = 500
MAX_LIMIT = 100
PACE_SECONDS = 1.0  # minimum gap between Telegram requests (human-paced)

WHATSAPP_STEPS = (
    "WhatsApp is unofficial (whatsmeow): Meta may ban the number, so this server only READS wacli's local mirror.\n"
    f"1. wacli {WACLI_VERSION} is installed at ~/.local/bin/wacli (openclaw/wacli release, Apple-notarized, checksum verified).\n"
    "2. Pair once, in your own Terminal (not through an agent): wacli auth --history-days 30 --history-max-per-chat 200\n"
    "   (the limits keep the first import small; plain `wacli auth` asks the phone for its default ~3 month window).\n"
    "3. A QR code prints in that terminal. On the phone: WhatsApp > Settings > Linked devices > Link a device > scan it.\n"
    "   Alternatively `wacli auth --phone +<number>` for a pairing code instead of a QR.\n"
    "4. Keep the terminal open until it stops importing (it exits after 30 s idle). Later, refresh by hand with\n"
    "   `wacli sync --once`: the server never syncs, because wacli's --read-only mode blocks it.\n"
    "5. Check: uv run setup_cli.py test whatsapp. Reads always use `wacli --read-only --json`.")
TELEGRAM_STEPS = (
    "A Telegram user session can read every chat you have, so the session file is a secret (state/telegram.session, 0600).\n"
    "1. Create an app at https://my.telegram.org/apps; note api_id and api_hash.\n"
    "2. uv run setup_cli.py set-key TELEGRAM_API_ID   then   uv run setup_cli.py set-key TELEGRAM_API_HASH\n"
    "3. In your own Terminal: uv run personal_chat.py telegram-login   (asks phone, then the code Telegram sends to your\n"
    "   Telegram app, then your 2FA password if set; all prompts are in that terminal, nothing goes through an agent).\n"
    "4. Check: uv run setup_cli.py test telegram. Public channels already work without any of this: social_fetch t.me/s/<channel>.")


class NeedsLogin(RuntimeError):
    """The account is not paired/logged in; the message carries the fix."""


def send_enabled() -> bool:
    """The opt-in switch for sending. Off unless the user sets PERSONAL_CHAT_SEND=1 in .env."""
    import accounts

    return accounts.env("PERSONAL_CHAT_SEND") == "1"


async def send_message(app: str, to: str, text: str) -> str:
    """Where a send function would go. Nothing is implemented: reading is all this module does."""
    if not send_enabled():
        raise PermissionError(f"sending {app} messages is off (PERSONAL_CHAT_SEND=0). Reading is allowed; sending needs an explicit opt-in.")
    raise PermissionError(f"PERSONAL_CHAT_SEND=1 is set but sending is not implemented for {app}; only reading exists.")


def _clean(text: str) -> str:
    """One line, capped: chat text is written by other people."""
    return re.sub(r"\s+", " ", text or "").strip()[:TEXT_CAP]


def _limit(limit: int) -> int:
    return max(1, min(int(limit), MAX_LIMIT))


def _key(name: str) -> str:
    return name.replace("_", "").lower()


def _get(row: dict, *names: str, default=""):
    """wacli JSON uses snake_case for chats and Go field names for messages: match both."""
    folded = {_key(k): v for k, v in row.items()}
    for name in names:
        if folded.get(_key(name)) not in (None, ""):
            return folded[_key(name)]
    return default


def _when(value) -> str:
    """RFC3339 (any fraction) or unix seconds -> local 'YYYY-MM-DD HH:MM'."""
    try:
        if isinstance(value, int | float):
            return f"{datetime.fromtimestamp(value):%Y-%m-%d %H:%M}"
        text = re.sub(r"(\.\d{1,6})\d*", r"\1", str(value).replace("Z", "+00:00"))
        return f"{datetime.fromisoformat(text).astimezone():%Y-%m-%d %H:%M}"
    except ValueError:
        return str(value)[:16]


# ---- WhatsApp (wacli) -------------------------------------------------------------------------------------

def wacli_binary() -> str | None:
    """WACLI_BIN (tests), else ~/.local/bin/wacli, else PATH."""
    for found in (os.environ.get("WACLI_BIN"), str(Path("~/.local/bin/wacli").expanduser()), shutil.which("wacli")):
        if found and os.access(found, os.X_OK):
            return found
    return None


async def _wacli(*args: str, timeout: int = 30):
    """Run one allowlisted read command, always read-only, and return wacli's parsed `data`."""
    if args[:2] not in WACLI_READ and args[:1] not in WACLI_READ:
        raise PermissionError(f"wacli command {' '.join(args[:2])!r} is not a read command; only reads are allowed")
    binary = wacli_binary()
    if not binary:
        raise NeedsLogin("wacli is not installed. " + WHATSAPP_STEPS)
    proc = await asyncio.create_subprocess_exec(
        binary, "--read-only", "--json", *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        stdin=asyncio.subprocess.DEVNULL, env=_wacli_env())
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError:
        proc.kill()
        raise RuntimeError(f"wacli took longer than {timeout}s") from None
    try:
        body = json.loads(out.decode(errors="replace") or "null")
    except ValueError:
        body = None
    if not isinstance(body, dict):
        body = {"error": "no JSON on stdout: " + err.decode(errors="replace")}
    if not body.get("success"):
        if "wacli.db" in str(body.get("error")):
            raise NeedsLogin("wacli has no local store yet (not paired). " + WHATSAPP_STEPS)
        raise RuntimeError("wacli: " + _clean(str(body.get("error") or err.decode(errors="replace")))[:200])
    return body.get("data")


async def whatsapp_status(deep: bool = False) -> tuple[str, str]:
    """(status, detail): ready once wacli reports a paired session. Never touches the network."""
    if not wacli_binary():
        return "needs_login", "wacli is not installed"
    data = await _wacli("auth", "status", timeout=10)
    if not (isinstance(data, dict) and data.get("authenticated")):
        return "needs_login", "wacli is installed but not paired; run `wacli auth` in your terminal (steps: setup(action='connect', source='whatsapp'))"
    return "ready", "paired; reads wacli's local mirror (refresh it yourself with `wacli sync --once`)"


def _wa_rows(data, key: str) -> tuple[list[dict], str]:
    """(rows, last_sync note) from wacli's `data`, which is a list or {key: [...], source: {...}}."""
    if isinstance(data, dict):
        synced = _get(data.get("source") or {}, "last_sync_at")
        return [r for r in data.get(key) or [] if isinstance(r, dict)], f"mirror last synced: {_when(synced)}" if synced else ""
    return [r for r in data or [] if isinstance(r, dict)], ""


def _wa_lines(rows: list[dict], note: str) -> str:
    lines = []
    for m in rows:
        who = "me" if _get(m, "FromMe") is True else _get(m, "SenderName", "SenderJID", default="?")
        body = _get(m, "DisplayText", "Text") or (f"[{_get(m, 'MediaType')}]" if _get(m, "MediaType") else "[no text]")
        lines.append(f"{_when(_get(m, 'Timestamp'))} · {_clean(str(_get(m, 'ChatName', 'ChatJID')))} · {_clean(str(who))}: {_clean(str(body))}")
    return "\n".join(lines + ([note] if note else [])) or "(no matching messages in the local mirror)"


async def whatsapp_chats(limit: int = 30, query: str = "") -> str:
    """Chats from the local mirror, most recent first: last message time, name, kind, unread count."""
    args = ["chats", "list", f"--limit={_limit(limit)}"] + ([f"--query={query}"] if query.strip() else [])
    rows, _ = _wa_rows(await _wacli(*args), "chats")
    lines = [f"{_when(_get(c, 'last_message_ts'))} · {_clean(str(_get(c, 'name', 'jid')))} · {_get(c, 'kind')} · unread {_get(c, 'unread_count', default=0)}"
             for c in rows]
    return wrap("whatsapp", "\n".join(lines) or "(no chats in the local mirror; has `wacli auth` imported anything yet?)")


async def whatsapp_messages(chat: str, since: str = "", limit: int = 20) -> str:
    """Recent messages of one chat (name, number or JID), newest first."""
    if not chat.strip():
        raise ValueError("chat is required: a chat name, phone number or JID (see personal(source='whatsapp'))")
    args = ["messages", "list", f"--chat={chat}", f"--limit={_limit(limit)}"] + _after(since)
    return wrap("whatsapp", _wa_lines(*_wa_rows(await _wacli(*args), "messages")))


async def whatsapp_search(query: str, chat: str = "", since: str = "", limit: int = 20) -> str:
    """Full-text search over the local mirror, optionally within one chat and after a date."""
    if not query.strip():
        raise ValueError("query is required")
    args = ["messages", "search", f"--limit={_limit(limit)}"] + ([f"--chat={chat}"] if chat.strip() else []) + _after(since) + ["--", query]
    return wrap("whatsapp", _wa_lines(*_wa_rows(await _wacli(*args), "messages")))


def _after(since: str) -> list[str]:
    start = _since(since)
    return [] if start is None else [f"--after={datetime.fromtimestamp(start).astimezone().isoformat(timespec='seconds')}"]


# ---- Telegram (Telethon) ----------------------------------------------------------------------------------

_tg_lock = asyncio.Lock()  # one request at a time: the session file is SQLite, and Telegram wants human pacing
_tg_last = 0.0


def _tg_creds() -> tuple[int, str]:
    import accounts

    api_id, api_hash = accounts.env("TELEGRAM_API_ID"), accounts.env("TELEGRAM_API_HASH")
    if not (api_id.isdigit() and api_hash):
        raise NeedsLogin("TELEGRAM_API_ID / TELEGRAM_API_HASH are not set. " + TELEGRAM_STEPS)
    return int(api_id), api_hash


def _lock_session_files() -> None:
    for path in (_session(), _session().with_name(_session().name + "-journal"), _login_mark()):
        if path.exists():
            path.chmod(0o600)


def _new_client():
    """A Telethon client on our session file (created 0600). flood_sleep_threshold=0: FloodWait raises, we report it."""
    from telethon import TelegramClient

    api_id, api_hash = _tg_creds()
    STATE.mkdir(exist_ok=True)
    if not _session().exists():
        os.close(os.open(_session(), os.O_CREAT | os.O_WRONLY, 0o600))
    client = TelegramClient(str(_session().with_suffix("")), api_id, api_hash, flood_sleep_threshold=0,
                            connection_retries=1, request_retries=1)
    _lock_session_files()
    return client


def _flood(e: Exception) -> RuntimeError:
    from telethon import errors

    if isinstance(e, errors.FloodWaitError):
        return RuntimeError(f"Telegram asked us to wait {e.seconds} s (FloodWait). Nothing was retried; try again later.")
    return RuntimeError(f"Telegram refused the request: {type(e).__name__}")


class _ReadOnlyTelegram:
    """The only door to Telethon. Two reads: the dialog list and a message history/search. Nothing else is exposed."""

    def __init__(self, client):
        self._client = client

    async def dialogs(self, limit: int):
        return await self._client.get_dialogs(limit=limit)

    async def messages(self, entity, search: str, limit: int, since: float | None) -> list:
        found = []
        async for msg in self._client.iter_messages(entity, search=search or None, limit=limit):
            if since is not None and msg.date.timestamp() < since:
                break
            found.append(msg)
        return found


async def _telegram(work):
    """Connect with the saved session (never without a completed login), run work(readonly), disconnect."""
    global _tg_last
    if not _login_mark().exists():
        raise NeedsLogin("Telegram is not logged in. " + TELEGRAM_STEPS)
    from telethon import errors

    async with _tg_lock:
        await asyncio.sleep(max(0.0, _tg_last + PACE_SECONDS - time.monotonic()))
        client = _new_client()
        try:
            await client.connect()
            if not await client.is_user_authorized():
                _login_mark().unlink(missing_ok=True)
                raise NeedsLogin("The Telegram session is no longer valid (revoked or expired). " + TELEGRAM_STEPS)
            return await work(_ReadOnlyTelegram(client))
        except errors.RPCError as e:
            raise _flood(e) from None
        finally:
            _tg_last = time.monotonic()
            await client.disconnect()
            _lock_session_files()


def _kind(d) -> str:
    return "user" if d.is_user else "group" if d.is_group else "channel" if d.is_channel else "other"


def _pick_dialog(dialogs: list, chat: str):
    """One dialog by id, @username, exact name or unique name fragment. Only chats the user already has."""
    text, low = chat.strip(), chat.strip().casefold()
    if re.fullmatch(r"-?\d+", text):
        hits = [d for d in dialogs if d.id == int(text)]
    elif text.startswith("@"):
        hits = [d for d in dialogs if (getattr(d.entity, "username", None) or "").casefold() == low[1:]]
    else:
        hits = [d for d in dialogs if (d.name or "").casefold() == low] or [d for d in dialogs if low in (d.name or "").casefold()]
    if len(hits) != 1:
        names = ", ".join(f"{d.name} ({d.id})" for d in hits[:5])
        raise ValueError(f"{'several chats match' if hits else 'no chat matches'} {chat!r}" + (f": {names}; use the id" if hits else "; see personal(source='telegram')"))
    return hits[0]


def _tg_line(m) -> str:
    from telethon.utils import get_display_name

    chat = get_display_name(m.chat) if m.chat else "?"
    who = "me" if m.out else get_display_name(m.sender) if m.sender else "?"
    body = m.message or (f"[{m.media.__class__.__name__.removeprefix('MessageMedia').lower()}]" if m.media else "[no text]")
    return f"{m.date.astimezone():%Y-%m-%d %H:%M} · {_clean(chat)} · {_clean(who)}: {_clean(body)}"


async def telegram_chats(limit: int = 30) -> str:
    """Your Telegram chats, most recent first: last activity, name, kind, unread count, id."""
    async def work(ro):
        return await ro.dialogs(_limit(limit))

    lines = [f"{d.date.astimezone():%Y-%m-%d %H:%M} · {_clean(d.name or '?')} · {_kind(d)} · unread {d.unread_count} · id {d.id}"
             for d in await _telegram(work) if d.date]
    return wrap("telegram", "\n".join(lines) or "(no chats)")


async def telegram_messages(chat: str, since: str = "", limit: int = 20) -> str:
    """Recent messages of one chat (name, @username or id from telegram_chats), newest first."""
    if not chat.strip():
        raise ValueError("chat is required: a chat name, @username or id (see personal(source='telegram'))")

    async def work(ro):
        target = _pick_dialog(await ro.dialogs(200), chat)
        return await ro.messages(target.entity, "", _limit(limit), _since(since))

    return wrap("telegram", "\n".join(map(_tg_line, await _telegram(work))) or "(no messages)")


async def telegram_search(query: str, chat: str = "", limit: int = 20) -> str:
    """Search messages in one chat, or across all chats when chat is empty (Telegram's own search)."""
    if not query.strip():
        raise ValueError("query is required")

    async def work(ro):
        target = _pick_dialog(await ro.dialogs(200), chat).entity if chat.strip() else None
        return await ro.messages(target, query, _limit(limit), None)

    return wrap("telegram", "\n".join(map(_tg_line, await _telegram(work))) or "(no matching messages)")


def _has_creds() -> bool:
    import accounts

    return accounts.env("TELEGRAM_API_ID").isdigit() and bool(accounts.env("TELEGRAM_API_HASH"))


async def telegram_status(deep: bool = False) -> tuple[str, str]:
    """(status, detail). Cheap by default (files only); deep asks Telegram whether the session still works."""
    try:
        import telethon  # noqa: F401
    except ImportError:
        return "broken", "telethon is not installed (uv sync)"
    if not _has_creds():
        return "needs_key", "set TELEGRAM_API_ID and TELEGRAM_API_HASH (setup_cli.py set-key), from my.telegram.org/apps"
    if not _login_mark().exists():
        return "needs_login", "keys set; run `uv run personal_chat.py telegram-login` in your terminal"
    if deep:
        try:
            await _telegram(lambda ro: ro.dialogs(1))
        except NeedsLogin as e:
            return "needs_login", str(e).split(". ")[0]
    return "ready", "session present" + (" and accepted by Telegram" if deep else " (verified on first read)")


def telegram_login() -> None:
    """Interactive two-step login for a human terminal: phone, then the code (and 2FA password if set), via getpass.
    Refuses when stdin is not a terminal, so an agent cannot drive it. One code request, no retry loop."""
    import getpass

    from telethon import errors

    if not sys.stdin.isatty():
        raise PermissionError("telegram-login needs an interactive terminal: run it yourself, not through an agent")
    _tg_creds()

    async def login() -> None:
        client = _new_client()
        await client.connect()
        try:
            if not await client.is_user_authorized():
                phone = input("Phone number with country code (e.g. +14155550123): ").strip()
                sent = await client.send_code_request(phone)
                code = getpass.getpass("Code Telegram just sent to your Telegram app (hidden): ").strip()
                try:
                    await client.sign_in(phone, code, phone_code_hash=sent.phone_code_hash)
                except errors.SessionPasswordNeededError:
                    await client.sign_in(password=getpass.getpass("2FA password (hidden): "))
            _login_mark().touch(mode=0o600)
        except errors.RPCError as e:
            raise _flood(e) from None
        finally:
            await client.disconnect()
            _lock_session_files()

    asyncio.run(login())
    print("Telegram login saved (state/telegram.session, 0600). Check with: uv run setup_cli.py test telegram")


if __name__ == "__main__":
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    if command == "telegram-login":
        telegram_login()
    elif command == "whatsapp-steps":
        print(WHATSAPP_STEPS)
    else:
        sys.exit("usage: uv run personal_chat.py telegram-login | whatsapp-steps")
