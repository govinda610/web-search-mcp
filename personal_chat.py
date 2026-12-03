"""WhatsApp (wacli) and Telegram (Telethon): placeholders only, on purpose (R-029 s2.4, s2.5).

Neither is installed or vetted on this machine, both carry account risk (unofficial WhatsApp client = possible
number ban; a Telegram user session reaches every chat), and neither can be paired by an agent. So the tools
exist, report their status, and tell the user the exact one-time steps; they read nothing until the user
installs and pairs/logs in AND someone replaces `_not_ready` with a tested adapter."""
import shutil

WHATSAPP_STEPS = ("WhatsApp is unofficial (whatsmeow): Meta may ban the number, so read-only and human-paced only.\n"
                  "1. brew install openclaw/tap/wacli   (check the release first: github.com/openclaw/wacli)\n"
                  "2. In your own terminal: wacli auth   and scan the QR under WhatsApp > Linked devices.\n"
                  "3. wacli sync --follow in a terminal to mirror history; then run setup_test whatsapp.\n"
                  "Reads will always use `wacli --read-only --json`.")
TELEGRAM_STEPS = ("A Telegram user session can read every chat you have; the .session file is a secret (Keychain, never .env).\n"
                  "1. Create an app at https://my.telegram.org/apps to get api_id and api_hash.\n"
                  "2. Decide to add the Telethon dependency (needs vetting: PyPI release date, maintainers, install scripts).\n"
                  "3. Log in once yourself with your phone number, the code and your 2FA password.\n"
                  "Public channels already work without any of this: social_fetch on t.me/s/<channel>.")


def whatsapp_status() -> tuple[str, str]:
    if not shutil.which("wacli"):
        return "needs_login", "wacli is not installed"
    return "needs_login", "wacli found, but the read adapter is not enabled yet (not tested on this machine)"


def telegram_status() -> tuple[str, str]:
    return "needs_login", "Telethon is not a dependency and no session exists"


def _not_ready(name: str, steps: str) -> str:
    raise RuntimeError(f"{name} is not set up on this server. {steps}")


async def whatsapp_search(query: str, chat: str = "", limit: int = 20) -> str:
    """Placeholder: always explains the setup steps."""
    return _not_ready("WhatsApp", WHATSAPP_STEPS)


async def telegram_messages(chat: str, query: str = "", limit: int = 20) -> str:
    """Placeholder: always explains the setup steps."""
    return _not_ready("Telegram", TELEGRAM_STEPS)
