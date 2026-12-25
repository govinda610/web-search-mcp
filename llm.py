"""LLM calls: MCP sampling (the connected client's own model) first when available, else
coding-plan models configured in pi. Graceful: returns None on failure.

Provider chain: zai glm-5.3-flash -> qwen qwen3.8-flash -> minimax MiniMax-M2.7 -> kimi k3.2-flash. Endpoints come from
pi's models-store.json with keys in auth.json (older pi: both in models.json); each speaks
anthropic-messages or openai-completions. Quota-tracked as llm:<name>."""
import json
import logging
import os
import re
import shlex
import subprocess
from pathlib import Path

import httpx
from mcp.server.mcpserver import Context
from mcp.types import SamplingMessage, TextContent

import quota

_PI = Path(os.path.expanduser(os.environ.get("PI_AGENT_DIR") or "~/.pi/agent"))
_MODELS_FILE = _PI / "models.json"  # older pi: baseUrl and apiKey per provider
_STORE_FILE, _AUTH_FILE = _PI / "models-store.json", _PI / "auth.json"  # current pi
last_error = ""  # why the most recent ask() came back empty, for callers that report it
_CHAIN = [("zai", "glm-5.3-flash"), ("qwen", "qwen3.8-flash"), ("minimax", "MiniMax-M2.7"), ("kimi", "k3.2-flash")]
_ALIASES = {"qwen": ("qwen", "qwen-token-plan-individual"), "kimi": ("kimi-coding",)}  # pi's names for the same plans
_PI_KEY_ENV = {"kimi": "KIMI_API_KEY"}  # pi reads these plans' keys from the environment, not auth.json


def _read(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except Exception:  # noqa: BLE001 - a missing or broken file just means no providers from it
        return {}


_resolved: dict[str, str] = {}


def _secret(value: str) -> str:
    """pi's credential syntax: "!command args" means the key is the command's output (e.g. macOS
    `security find-generic-password ... -w`). Run once per process, without a shell; "" on failure."""
    if not value.startswith("!"):
        return value
    if value not in _resolved:
        try:
            out = subprocess.run(shlex.split(value[1:]), capture_output=True, text=True, timeout=15, check=True)
            _resolved[value] = out.stdout.strip()
        except Exception as e:  # noqa: BLE001 - a missing Keychain item just skips this provider
            logging.getLogger(__name__).warning("could not read an LLM key: %s", type(e).__name__)
            _resolved[value] = ""
    return _resolved[value]


# Where each chain provider lives and what its default model can hold. Used when the key comes from the
# environment (a Linux server has no pi config and no macOS Keychain): LLM_ZAI_API_KEY, LLM_QWEN_API_KEY,
# LLM_MINIMAX_API_KEY, each optionally with LLM_<NAME>_BASE_URL / LLM_<NAME>_MODEL.
_ENDPOINTS = {
    "zai": ("https://api.z.ai/api/coding/paas/v4", "openai-completions"),
    "qwen": ("https://token-plan.maas.qwencloudapi.com/compatible-mode/v1", "openai-completions"),
    "minimax": ("https://api.minimax.io/anthropic", "anthropic-messages"),
    "kimi": ("https://api.kimi.com/coding/v1", "openai-completions"),
}
_KNOWN_LIMITS = {"glm-5.3-flash": (1_000_000, 131_072), "qwen3.8-flash": (1_000_000, 131_072),
                 "MiniMax-M2.7": (204_800, 131_072)}  # (context, max output) when pi's record is absent


def _from_env(name: str, model: str):
    key = os.environ.get(f"LLM_{name.upper()}_API_KEY", "") or os.environ.get(_PI_KEY_ENV.get(name, "-"), "")
    if not key:
        return None
    base, api = _ENDPOINTS[name]
    return (name, os.environ.get(f"LLM_{name.upper()}_MODEL") or model,
            (os.environ.get(f"LLM_{name.upper()}_BASE_URL") or base).rstrip("/"), key, api)


def _providers():
    """(name, model, base_url, key, api) for each chain model that is configured: from the environment
    (LLM_<NAME>_API_KEY) first, else from pi's config."""
    legacy = _read(_MODELS_FILE).get("providers", {})
    store, auth = _read(_STORE_FILE), _read(_AUTH_FILE)
    out = []
    for name, model in _CHAIN:
        if env := _from_env(name, model):
            out.append(env)
            continue
        for pname in _ALIASES.get(name, (name,)):
            p = legacy.get(pname, {})
            if p.get("baseUrl") and p.get("apiKey") and (legacy_key := _secret(p["apiKey"])):
                out.append((name, model, p["baseUrl"].rstrip("/"), legacy_key, p.get("api", "anthropic-messages")))
                break
            m = next((m for m in store.get(pname, {}).get("models", []) if m.get("id") == model), None)
            key = _secret((auth.get(pname) or {}).get("key") or "")
            if m and m.get("baseUrl") and key:
                out.append((name, model, m["baseUrl"].rstrip("/"), key, m.get("api", "anthropic-messages")))
                break
    return out


_NOT_CHAT = re.compile(r"image|video|audio|tts|asr|^wan|happywan|^auto$|decision-model|legal", re.I)
# Listed by a plan's /models but refused when called (checked 2026-12-25): not in the subscription, or retired.
_REFUSED = {"glm-5.3-flashx", "k3.1-pro-highspeed", "kimi-for-coding-highspeed", "MiniMax-M2", "MiniMax-M2.1",
            "MiniMax-M2.1-highspeed", "MiniMax-M4-Highspeed"}
_listed: dict[str, tuple[float, list[str]]] = {}  # provider -> (when, model ids its /models endpoint gave)


def _plan_models(name: str) -> list[str]:
    """The chat models a plan's own /models endpoint lists (older and smaller ones pi's catalog leaves out),
    cached for 6 hours; [] when the endpoint can't be reached."""
    import time
    if name in _listed and time.time() - _listed[name][0] < 6 * 3600:
        return _listed[name][1]
    ids: list[str] = []
    for n, _model, base, key, api in _providers():
        if n != name:
            continue
        url = base + ("/v1/models" if api == "anthropic-messages" else "/models")
        try:
            r = httpx.get(url, headers={"Authorization": f"Bearer {key}", "x-api-key": key,
                                        "anthropic-version": "2023-06-01"}, timeout=8)
            ids = [m["id"] for m in r.json().get("data", []) if m.get("id") and not _NOT_CHAT.search(m["id"])]
        except Exception:  # noqa: BLE001 - offline or no list: pi's catalog still names the main models
            ids = []
    _listed[name] = (time.time(), ids)
    return ids


def provider_models(name: str) -> list[str]:
    """Every chat model a chain provider serves (its default first): pi's catalog, then the plan's own list,
    which adds the older and smaller models. The same key and endpoint serve them all."""
    store, default = _read(_STORE_FILE), dict(_CHAIN).get(name, "")
    ids = [m.get("id") for pname in _ALIASES.get(name, (name,)) for m in store.get(pname, {}).get("models", [])]
    ids = [i for i in dict.fromkeys([default, *ids, *_plan_models(name)]) if i and i not in _REFUSED]
    return ids if default else []


def model_limits(name: str, model: str) -> tuple[int, int] | None:
    """(context window, most output tokens) pi records for a chain provider's model, or None if unknown."""
    store = _read(_STORE_FILE)
    for pname in _ALIASES.get(name, (name,)):
        m = next((m for m in store.get(pname, {}).get("models", []) if m.get("id") == model), None)
        if m and m.get("contextWindow"):
            return int(m["contextWindow"]), int(m.get("maxTokens") or 8192)
    return _KNOWN_LIMITS.get(model, (131_072, 16_384))  # every coding-plan model holds at least 128K


def llm_available() -> bool:
    return bool(_providers())


def can_sample(ctx: Context | None) -> bool:
    """Whether ctx is a live request whose client declared the sampling capability."""
    if ctx is None:
        return False
    try:
        caps = ctx.client_capabilities
    except ValueError:  # ctx not attached to a request
        return False
    return caps is not None and caps.sampling is not None


async def _ask_client(ctx: Context, prompt: str, max_tokens: int, system: str) -> str | None:
    """Ask the connected client's own model via MCP sampling. None on any failure or refusal."""
    try:
        result = await ctx.session.create_message(
            messages=[SamplingMessage(role="user", content=TextContent(type="text", text=prompt))],
            max_tokens=max_tokens,
            system_prompt=system or None)
    except Exception:  # noqa: BLE001 - client declined, doesn't support it, or errored
        return None
    if not isinstance(result.content, TextContent):
        return None
    return result.content.text.strip() or None


async def ask(prompt: str, max_tokens: int = 600, system: str = "", ctx: Context | None = None,
              timeout: int = 45) -> str | None:
    """Try MCP sampling via ctx first, then each coding-plan model in order. Returns text or None (never raises)."""
    global last_error
    last_error = ""
    if not prompt:
        return None
    if can_sample(ctx):
        text = await _ask_client(ctx, prompt, max_tokens, system)
        if text:
            quota.record("llm:client-sampling")
            return text
    for name, model, base, key, api in _providers():
        try:
            async with httpx.AsyncClient(timeout=timeout) as c:
                if api == "openai-completions":
                    messages = ([{"role": "system", "content": system}] if system else []) + [
                        {"role": "user", "content": prompt}]
                    r = await c.post(f"{base}/chat/completions", headers={"Authorization": f"Bearer {key}"},
                                     json={"model": model, "max_tokens": max_tokens, "messages": messages})
                    r.raise_for_status()
                    text = ((r.json().get("choices") or [{}])[0].get("message") or {}).get("content") or ""
                else:
                    r = await c.post(
                        f"{base}/v1/messages",
                        headers={"x-api-key": key, "anthropic-version": "2023-06-01"},
                        json={"model": model, "max_tokens": max_tokens,
                              **({"system": system} if system else {}),
                              "messages": [{"role": "user", "content": prompt}]})
                    r.raise_for_status()
                    blocks = r.json().get("content", [])
                    text = "".join(b.get("text", "") for b in blocks if b.get("type") == "text")
            text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()
            if text:
                quota.record(f"llm:{name}")
                return text
        except Exception as e:  # noqa: BLE001 - try the next model
            last_error = f"{name}: {e!r}"
            logging.getLogger(__name__).warning("LLM call failed: %s", last_error)
    return None
