"""Per-provider monthly usage tracking. State: state/usage-YYYY-MM.json (human-readable)."""
from datetime import date
from pathlib import Path

from store import STATE as STATE_DIR
from store import load_json, save_json


def _usage_file() -> Path:
    return STATE_DIR / f"usage-{date.today().strftime('%Y-%m')}.json"


_memo: tuple[Path | None, float, dict] = (None, -1.0, {})  # (file, mtime, counts): reread only when it changed


def _load() -> dict:
    """This month's counts. Every search asks for every provider's quota, so the file is parsed once per
    change, not once per question (other processes write it too, hence the mtime check)."""
    global _memo
    path = _usage_file()
    try:
        mtime = path.stat().st_mtime
    except FileNotFoundError:
        return {}
    if _memo[0] != path or _memo[1] != mtime:
        _memo = (path, mtime, load_json(path))
    return dict(_memo[2])


def record(provider: str) -> None:
    """Increment this month's counter for a provider."""
    global _memo
    usage = _load()
    usage[provider] = usage.get(provider, 0) + 1
    path = _usage_file()
    save_json(path, usage)
    _memo = (path, path.stat().st_mtime, usage)


def used_this_month(provider: str) -> int:
    return _load().get(provider, 0)


def remaining(provider: str, monthly_limit) -> int | None:
    """None = unlimited."""
    if monthly_limit is None:
        return None
    return max(0, monthly_limit - used_this_month(provider))


def llm_usage() -> dict:
    """LLM call counts (keys like llm:zai) from this month's ledger."""
    return {k: v for k, v in _load().items() if k.startswith("llm:")}


def status_table(providers: list[dict]) -> str:
    """Human/LLM-readable usage summary across all providers."""
    lines = ["provider     used_this_month   limit       remaining", "-" * 58]
    for p in providers:
        used = used_this_month(p["name"])
        limit = p["monthly_limit"]
        rem = "unlimited" if limit is None else max(0, limit - used)
        lines.append(f"{p['name']:<12} {used:>8} {str(limit):>12} {str(rem):>12}")
    return "\n".join(lines)
