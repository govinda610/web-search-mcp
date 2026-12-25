"""A small agent harness for the web-search server: one plain loop, any model, two tool modes.

Standalone on purpose (no server.py import) so Full Control's fine-tuned 0.8B can run the same loop.
Providers: any OpenAI-compatible /chat/completions or Anthropic-format /v1/messages endpoint, from
agent.yaml, the CLI or the panel. Tool modes: "mcp" (the /mcp/small tools: find, call, status, lite)
or "bash-ws" (one bash tool that only runs `ws ...`). Guards: duplicate-call policy
(D-2026-11-04-04), step budget, observation cap, context compaction, claim check, JSONL transcript.

    uv run agent.py "who won the 2026 world cup?" [--config agent.yaml] [--model NAME] [--mode bash-ws]
"""
import argparse
import asyncio
import functools
import contextlib
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time
import uuid
from datetime import date
from pathlib import Path
from typing import ClassVar

import httpx

HERE = Path(__file__).parent
DEFAULTS = {
    "provider": "llama-server", "base_url": "", "model": "", "api": "", "key_env": "",
    "mode": "mcp", "server_url": "http://127.0.0.1:8765", "ws_path": str(HERE / "ws"),
    "max_steps": 8, "obs_cap": 6000, "context_tokens": 8192, "max_tokens": 1024, "temperature": 0.3,
    "extra_body": None, "llm_timeout": 180,
    "runs_dir": os.path.join(os.environ["WEB_MCP_STATE_DIR"], "agent-runs") if os.environ.get("WEB_MCP_STATE_DIR") else "state/agent-runs",
    "shell": "full", "shell_timeout": 900,  # shell: full (real bash) | ws (only ws commands, for tiny local models)
}
MAX_STEPS_LIMIT = 100_000  # max_steps 0 = no limit; long runs compact old results to stay in context
# base_url, api, extra_body per preset; llama.cpp / Qwen templates think unless told not to
_NO_THINK = {"chat_template_kwargs": {"enable_thinking": False}}
PRESETS = {
    "llama-server": {"base_url": "http://127.0.0.1:8080/v1", "api": "openai", "extra_body": _NO_THINK},
    "ollama": {"base_url": "http://127.0.0.1:11434/v1", "api": "openai"},
    "lm-studio": {"base_url": "http://127.0.0.1:1234/v1", "api": "openai"},
    "mlx-lm": {"base_url": "http://127.0.0.1:8080/v1", "api": "openai"},
    "custom": {"api": "openai"},
}
CLOUD = ("zai", "qwen", "minimax", "kimi")  # llm.py's chain; provider "cloud:zai" resolves like llm.py does


def load_config(path: str | None = None, **overrides) -> dict:
    """DEFAULTS, then the yaml file, then non-empty overrides; the preset fills any blank provider field."""
    cfg = dict(DEFAULTS)
    file = Path(path) if path else HERE / "agent.yaml"
    if file.exists():
        import yaml  # a transitive dependency (uvicorn/mcp); only needed when a yaml file exists
        cfg.update(yaml.safe_load(file.read_text()) or {})
    if os.environ.get("WEB_MCP_STATE_DIR"):  # an isolated (test) state: its runs never mix with the real ones
        cfg["runs_dir"] = DEFAULTS["runs_dir"]
    cfg.update({k: v for k, v in overrides.items() if v not in (None, "")})
    if os.environ.get("AGENT_SHELL") in ("ws", "full"):  # a server's .env: AGENT_SHELL=ws, and no panel can undo it
        cfg["shell"] = os.environ["AGENT_SHELL"]
    for k, v in PRESETS.get(cfg["provider"], {}).items():
        if cfg.get(k) in (None, ""):
            cfg[k] = v
    return cfg


async def _fit_to_model(cfg: dict, prov: dict) -> dict:
    """context_tokens and max_tokens from what the model really has, unless set by hand: pi's record for a
    cloud model (glm-5.3-flash: 1M context), llama-server's /props for a local one. The 8K default only
    stays for a model nothing is known about, so a 1M-token model no longer compacts after a few results."""
    if cfg["context_tokens"] != DEFAULTS["context_tokens"]:
        return cfg
    limits = None
    if cfg["provider"].startswith("cloud:"):
        import llm
        limits = llm.model_limits(cfg["provider"].split(":", 1)[1], prov["model"])
    else:
        try:  # llama-server answers /props with the context it was started with (-c)
            async with httpx.AsyncClient(timeout=2) as c:
                props = (await c.get(prov["base"].removesuffix("/v1") + "/props")).json()
            n_ctx = int(props["default_generation_settings"]["n_ctx"])
            limits = (n_ctx, max(DEFAULTS["max_tokens"], min(n_ctx // 4, 8192)))
        except Exception:  # noqa: BLE001, S110 - not llama-server, or not running yet: keep the defaults
            pass
    if not limits:
        return cfg
    window, most_out = limits
    out = cfg["max_tokens"] if cfg["max_tokens"] != DEFAULTS["max_tokens"] else min(most_out, 16384)
    return {**cfg, "context_tokens": window, "max_tokens": out}  # 16K out: reasoning models think first


def resolve_provider(cfg: dict) -> dict:
    """{base, key, api, model} for the config. cloud:NAME borrows llm.py's keys and endpoints."""
    if cfg["provider"].startswith("cloud:"):
        import llm  # only for this: coding-plan endpoints and keys, as llm.ask resolves them
        name = cfg["provider"].split(":", 1)[1]
        for n, model, base, key, api in llm._providers():
            if n == name:
                return {"base": base, "key": key, "api": "anthropic" if api == "anthropic-messages" else "openai",
                        "model": cfg["model"] or model, **({"temperature": 1} if n == "kimi" else {})}  # Kimi takes only 1
        raise RuntimeError(f"cloud provider {name!r} is not configured in pi (see llm.py)")
    key = os.environ.get(cfg["key_env"], "") if re.fullmatch(r"[A-Z][A-Z0-9_]*", cfg["key_env"] or "") else ""
    if not cfg["base_url"]:
        raise RuntimeError("no base_url: pick a provider preset or set base_url")
    return {"base": cfg["base_url"].rstrip("/"), "key": key, "api": cfg["api"] or "openai", "model": cfg["model"]}


def _to_anthropic(messages: list[dict]) -> tuple[str, list[dict]]:
    """Our OpenAI-shaped history as (system, Anthropic messages); tool results merge into one user turn."""
    system, out = "", []
    for m in messages:
        if m["role"] == "system":
            system = m["content"]
        elif m["role"] == "tool":
            block = {"type": "tool_result", "tool_use_id": m["tool_call_id"], "content": m["content"]}
            if out and out[-1]["role"] == "user" and isinstance(out[-1]["content"], list):
                out[-1]["content"].append(block)
            else:
                out.append({"role": "user", "content": [block]})
        elif m["role"] == "assistant" and m.get("tool_calls"):
            blocks = [{"type": "text", "text": m["content"]}] if m.get("content") else []
            blocks += [{"type": "tool_use", "id": c["id"], "name": c["function"]["name"],
                        "input": json.loads(c["function"]["arguments"] or "{}")} for c in m["tool_calls"]]
            out.append({"role": "assistant", "content": blocks})
        elif out and out[-1]["role"] == m["role"] == "user" and isinstance(out[-1]["content"], str):
            out[-1]["content"] += "\n\n" + m["content"]
        else:
            out.append({"role": m["role"], "content": m["content"]})
    return system, out


_THINK = re.compile(r"<think>(.*?)</think>", re.DOTALL)


async def _post(c: httpx.AsyncClient, url: str, **kw) -> httpx.Response:
    """POST; one retry after a pause on rate limits, server errors and the odd transient 400; errors carry the body."""
    for attempt in (0, 1):
        r = await c.post(url, **kw)
        if r.status_code < 400:
            return r
        if attempt == 0 and r.status_code not in (401, 403, 404):
            await asyncio.sleep(2)
            continue
        raise RuntimeError(f"HTTP {r.status_code} from {url}: {r.text[:200]}")
    raise AssertionError  # unreachable


async def chat(prov: dict, cfg: dict, messages: list[dict], tools: list[dict]) -> tuple[dict, dict]:
    """One model call. Returns (assistant message in OpenAI shape, {"in": n, "out": n} token usage)."""
    async with httpx.AsyncClient(timeout=cfg["llm_timeout"]) as c:
        if prov["api"] == "anthropic":
            system, msgs = _to_anthropic(messages)
            body = {"model": prov["model"], "max_tokens": cfg["max_tokens"], "messages": msgs,
                    "temperature": prov.get("temperature", cfg["temperature"]), **({"system": system} if system else {})}
            if tools:
                body["tools"] = [{"name": t["function"]["name"], "description": t["function"]["description"],
                                  "input_schema": t["function"]["parameters"]} for t in tools]
            r = await _post(c, f"{prov['base']}/v1/messages", json=body,
                             headers={"x-api-key": prov["key"], "anthropic-version": "2023-06-01"})
            data = r.json()
            text = "".join(b.get("text", "") for b in data.get("content", []) if b["type"] == "text")
            reasoning = "\n".join(b.get("thinking", "") for b in data.get("content", []) if b["type"] == "thinking")
            calls = [{"id": b["id"], "type": "function",
                      "function": {"name": b["name"], "arguments": json.dumps(b["input"])}}
                     for b in data.get("content", []) if b["type"] == "tool_use"]
            u = data.get("usage", {})
            usage = {"in": u.get("input_tokens", 0), "out": u.get("output_tokens", 0)}
        else:
            body = {"model": prov["model"], "messages": messages, "max_tokens": cfg["max_tokens"],
                    "temperature": prov.get("temperature", cfg["temperature"]), **(cfg.get("extra_body") or {})}
            if tools:
                body["tools"] = tools
            r = await _post(c, f"{prov['base']}/chat/completions", json=body,
                             headers={"Authorization": f"Bearer {prov['key'] or 'none'}"})
            data = r.json()
            msg = data["choices"][0]["message"]
            text, calls = msg.get("content") or "", msg.get("tool_calls") or []
            reasoning = msg.get("reasoning_content") or msg.get("reasoning") or ""  # GLM, Qwen, DeepSeek, vLLM
            u = data.get("usage", {})
            usage = {"in": u.get("prompt_tokens", 0), "out": u.get("completion_tokens", 0)}
    reasoning = "\n".join([reasoning, *(m.group(1) for m in _THINK.finditer(text))]).strip()
    text = _THINK.sub("", text).strip()
    out = {"role": "assistant", "content": text}
    if reasoning:  # shown in the run's trace; popped before the message goes back to the model
        out["reasoning"] = reasoning
    if calls:
        out["tool_calls"] = [{"id": k.get("id") or f"call_{uuid.uuid4().hex[:8]}", "type": "function",
                              "function": {"name": k["function"]["name"],
                                           "arguments": k["function"].get("arguments") or "{}"}} for k in calls]
    return out, usage


class MCPClient:
    """Just enough MCP over HTTP (JSON-RPC POST): initialize, tools/list, tools/call."""

    def __init__(self, url: str, client: str = "", token: str = ""):
        self.url, self.session, self.n, self.client = url, "", 0, client
        self.token = token or os.environ.get("MCP_AUTH_TOKEN", "")  # a profile's run token, else the server's own
        self.http = httpx.AsyncClient(timeout=300)

    async def close(self) -> None:
        """End the MCP session (DELETE) and the HTTP client."""
        if self.session:
            headers = {"mcp-session-id": self.session}
            if self.token:
                headers["Authorization"] = f"Bearer {self.token}"
            with contextlib.suppress(Exception):
                await self.http.delete(self.url, headers=headers, timeout=5)
        await self.http.aclose()

    async def rpc(self, method: str, params: dict | None = None, notify: bool = False):
        body = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        if not notify:
            self.n += 1
            body["id"] = self.n
        headers = {"Accept": "application/json, text/event-stream"}
        if self.client:
            headers["X-WSM-Client"] = self.client
        if self.token:  # a server behind a token (see httpauth.py)
            headers["Authorization"] = f"Bearer {self.token}"
        if self.session:
            headers["mcp-session-id"] = self.session
        r = await self.http.post(self.url, json=body, headers=headers)
        r.raise_for_status()
        self.session = r.headers.get("mcp-session-id", self.session)
        if notify or not r.text.strip():
            return None
        text = r.text
        if "text/event-stream" in r.headers.get("content-type", ""):
            text = next(line[5:] for line in text.splitlines() if line.startswith("data:"))
        reply = json.loads(text)
        if "error" in reply:
            raise RuntimeError(reply["error"].get("message", str(reply["error"])))
        return reply["result"]


    async def connect(self) -> list[dict]:
        await self.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                      "clientInfo": {"name": "agent.py", "version": "1"}})
        await self.rpc("notifications/initialized", notify=True)
        tools = (await self.rpc("tools/list"))["tools"]
        return [{"type": "function", "function": {"name": t["name"], "description": t.get("description", ""),
                                                  "parameters": t.get("inputSchema") or {"type": "object"}}}
                for t in tools]

    async def call(self, name: str, args: dict) -> tuple[str, bool]:
        res = await self.rpc("tools/call", {"name": name, "arguments": args})
        return "\n".join(p.get("text", "") for p in res.get("content", [])), bool(res.get("isError"))


class WsBash:
    """One tool, `bash`, that only runs `ws ...`: no shell is started, so quotes are just arguments."""
    SCHEMA: ClassVar[dict] = {"type": "function", "function": {
        "name": "bash", "description": "Run one ws command (the only command allowed), e.g. ws search \"query\".",
        "parameters": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}}}
    OPERATORS: ClassVar[set] = {"|", "||", "&&", ";", "&", ">", ">>", "<", "2>&1"}

    def __init__(self, cfg: dict):
        self.cfg = cfg

    async def call(self, name: str, args: dict) -> tuple[str, bool]:
        try:
            words = shlex.split(str(args.get("command", "")))
        except ValueError as e:
            return f"error: could not parse the command ({e}). Quote the query.", True
        if not words or words[0] not in ("ws", "./ws"):
            return "error: only `ws ...` commands are allowed. Try: ws help", True
        if any(w in self.OPERATORS for w in words):
            return "error: one ws command only, no pipes or redirects.", True
        env = {**os.environ, "MCP_URL": self.cfg["server_url"].rstrip("/") + "/mcp",
               "WS_MAX_CHARS": str(self.cfg["obs_cap"]), "WS_SESSION": self.cfg.get("client", "ws"),
               **({"MCP_AUTH_TOKEN": self.cfg["token"]} if self.cfg.get("token") else {})}  # a profile's run acts as that profile
        proc = await asyncio.create_subprocess_exec(self.cfg["ws_path"], *words[1:], env=env,
                                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), 300)
        except TimeoutError:
            proc.kill()
            return "error: ws timed out", True
        return out.decode(errors="replace"), proc.returncode != 0


_MACHINE = "Mac" if sys.platform == "darwin" else "Linux server"


@functools.cache
def _ws_help(ws_path: str) -> str:
    """`ws help`: printed locally, no server call."""
    try:
        return subprocess.run([ws_path, "help"], capture_output=True, text=True, timeout=10, check=False).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


class Shell:
    """The `bash` tool: a real shell (bash -c) in the run's work folder, with ws on PATH. The agent can write and
    run scripts, loop over many items and look at what it saved. Keys and passwords from .env are left out of its
    environment (ws reaches the server, which holds them). A command that runs past shell_timeout, or a run that
    is stopped, ends with its whole process group."""
    SCHEMA: ClassVar[dict] = {"type": "function", "function": {
        "name": "bash", "description": (
            f"Run a bash command on the user's {_MACHINE} (python3, curl, ls, etc.). `ws` is the web toolbox "
            "(ws help). Several commands, pipes, loops and scripts are fine."),
        "parameters": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}}}
    SECRET = re.compile(r"KEY|TOKEN|SECRET|PASS|COOKIE|AUTH|SESSION|CREDENTIAL|_HASH|PRIVATE", re.IGNORECASE)

    def __init__(self, cfg: dict, workdir: Path):
        self.cfg, self.workdir = cfg, workdir
        workdir.mkdir(parents=True, exist_ok=True)
        try:
            from dotenv import dotenv_values
            private = set(dotenv_values(HERE / ".env"))
        except Exception:  # noqa: BLE001 - no .env: the name pattern still applies
            private = set()
        self.env = {k: v for k, v in os.environ.items() if k not in private and not self.SECRET.search(k)}
        self.env |= {"MCP_URL": cfg["server_url"].rstrip("/") + "/mcp", "WS_MAX_CHARS": str(cfg["obs_cap"]),
                     "WS_SESSION": cfg.get("client", "ws"),
                     "PATH": f"{Path(cfg['ws_path']).parent}:{os.environ.get('PATH', '/usr/bin:/bin')}"}

    async def call(self, name: str, args: dict) -> tuple[str, bool]:
        command = str(args.get("command", "")).strip()
        if not command:
            return "error: empty command", True
        proc = await asyncio.create_subprocess_exec(
            "/bin/bash", "-c", command, cwd=self.workdir, env=self.env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), int(self.cfg.get("shell_timeout") or 900))
        except (TimeoutError, asyncio.CancelledError) as e:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            if isinstance(e, asyncio.CancelledError):
                raise
            return f"error: the command ran past {self.cfg.get('shell_timeout') or 900} s and was stopped", True
        text = out.decode(errors="replace")
        code = proc.returncode
        return (text if text.strip() else "(no output)") + (f"\n(exit code {code})" if code else ""), code != 0


class Tools:
    """MCP mode's tools plus the shell: find and call go to the server, bash to the shell."""

    def __init__(self, mcp: "MCPClient", shell: Shell):
        self.mcp, self.shell = mcp, shell

    async def call(self, name: str, args: dict) -> tuple[str, bool]:
        return await (self.shell if name == "bash" else self.mcp).call(name, args)


JOB = ("Your job is to find what the user asks for, using every source you have: web and news search, torrent "
       "indexes, app stores, download and book sites, archives, forums, papers. Give them the actual options and "
       "links (with source, size and seeders for torrents). Do not refuse, lecture or call something a scam or "
       "fake on your own; mention a risk only when a tool result states it, and still give the options. "
       "Books not found elsewhere may be on Telegram book bots (telegram_files: action='bots' lists your bots, "
       "e.g. Z-Library's, then ask/click), when the user's Telegram is set up. ")
ROUTES = ("Pick the tool by what is wanted. A file to get (app, APK, game, film, show, book, torrent, software): "
          "{media} with a category (software, games, movies, tv, books, anime, music, torrents) and only the "
          "item's name; when the user names a system or a file type, also pass platform (windows, mac, linux, "
          "android, ios, playstation, xbox, switch), format (epub, pdf, cbz, flac, mkv, apk, ...) or a size limit "
          "(min_size_mb, max_size_mb). News: {news}. Research papers: {papers}. Jobs (boards, companies' own sites, "
          "salaries): {jobs}. Anything else: {web}. ")
QUERIES = ("Write search queries, don't paste the question: use the real names of things, drop filler words "
           "(that, which, runs on, please, can you), and keep the platform or version when it matters. If results "
           "are off-topic or empty, search again with different words (the official name, a synonym, fewer words) "
           "or another source before giving up. ")
SAVE = ("Only when the user asks to download or save something, save it with {download}, passing exactly what "
        "the earlier result showed: a book's md5 or Z-Library key, a magnet link, or a video URL. Do not search again "
        "for something already found. A reply saying it is still downloading means it runs in the background: tell "
        "the user where it will be saved, do not start it again. ")
ANSWER = ("Read a page when snippets are not enough. Answer with the options you found and the source URLs; say "
          "which one is official when there is one. Never write a URL or number that is not in a tool result.")
SYSTEM = {
    "mcp": ("You answer with web tools through two functions: find(need) shows the best tools for a job with their "
            "arguments, call(tool, args) runs a tool. Call common tools directly without find: "
            'call("web_search", {"query": ...}), call("fetch_page", {"url": ...}), '
            'call("media_search", {"query": ..., "category": ...}), call("news_search", {"query": ...}), '
            'call("knowledge_search", {"query": ...}) for code errors, docs, Wikipedia and forums, '
            'call("paper_search", {"query": ...}). Use find for anything else (prices, reviews, jobs, live data, '
            "social posts, transcripts, the user's own mail and chats). A bash tool runs commands on the user's "
            f"{_MACHINE} (python3, curl, ls ~/Downloads/books, scripts and loops) for whatever the web tools don't cover. "
            + JOB + ROUTES.format(media="media_search", news="news_search", papers="paper_search", web="web_search",
                                       jobs='jobs_search (query, location, sources such as ["india"], ["remote"], ["freelance"] or a '
                                            'country code; url= reads one job)')
            + QUERIES + SAVE.format(download='call("download", {"target": MD5_OR_MAGNET_OR_URL})') + ANSWER),
    "bash-ws": (f"You work in a bash shell on the user's {_MACHINE}, in a scratch folder. `ws` is your web toolbox (ws help "
                "lists its commands; ws TOOL_NAME '{json}' runs any tool). You can also write and run code (python3, "
                "curl, loops), check what was saved (ls ~/Downloads/books ~/Downloads/media) and do many items in one "
                "command, e.g. a loop of ws download calls. " + JOB
                + ROUTES.format(media='ws media "NAME" --category C', news='ws news "query"',
                                papers='ws papers "query"', web='ws search "query"',
                                jobs='ws jobs "role" --in PLACE --sources india|remote|freelance|aitraining|experts|bounties|nontech|uk|us (ws jobs --url '
                                     'LINK reads one job)')
                + 'Read a page with ws fetch URL; ws find "need" lists more tools. ' + QUERIES
                + SAVE.format(download="ws download TARGET") + ANSWER),
}


URL_RE = re.compile(r"https?://[^\s<>\"'`\])]+")
NUM_RE = re.compile(r"\d[\d,]*\.?\d*")


def substantive(out: str) -> bool:
    """D-2026-11-04-04: a result under 200 chars, or one that opens with an error, is a poor result."""
    return len(out) >= 200 and "error" not in out[:120].lower()


def cap_obs(text: str, cap: int, saved: Path) -> str:
    """Cap one tool result; the full text is kept in a file and the overflow notice says how to continue."""
    if len(text) <= cap:
        return text
    saved.parent.mkdir(parents=True, exist_ok=True)
    saved.write_text(text)
    return (text[:cap] + f"\n[truncated: showing {cap} of {len(text)} chars. For a page, call again with "
            f"start={cap}; or ask for only what you need with query=...]")


def find_urls(text: str) -> list[str]:
    return [u.rstrip(".,;:!?") for u in URL_RE.findall(text)]


def _norm(url: str) -> str:
    return re.sub(r"^https?://(www\.)?", "", url.rstrip(".,;:!?)/")).lower()


def claim_check(answer: str, evidence: str) -> tuple[list[str], list[str]]:
    """(urls in the answer that no tool result or the question contained, numbers likewise).
    Evidence is everything the model saw. Small numbers (under 10, list markers) are ignored."""
    known = {_norm(u) for u in find_urls(evidence)}
    bad_urls = [u for u in dict.fromkeys(find_urls(answer)) if _norm(u) not in known]
    bare = URL_RE.sub(" ", answer)
    haystack = evidence.replace(",", "")
    bad_nums = []
    for n in dict.fromkeys(NUM_RE.findall(bare)):
        plain = n.replace(",", "").rstrip(".")
        if (len(plain) >= 2 or "." in plain) and plain not in haystack:
            bad_nums.append(n.rstrip(".,"))
    return bad_urls, bad_nums


def est_tokens(messages: list[dict]) -> int:
    return int(len(json.dumps(messages)) / 3.3)


def compact(messages: list[dict], done: list[str]) -> list[dict]:
    """Over budget: keep the system prompt, the question verbatim, a handoff note of what was already
    done (so it is not redone) and the latest tool round. Old observations are dropped."""
    last = max(i for i, m in enumerate(messages) if m["role"] == "assistant")
    note = "\n\nProgress so far (earlier results were dropped to save space; do not repeat these calls):\n" + \
        "\n".join(f"- {d}" for d in done[-12:])
    question = messages[1]["content"].split("\n\nProgress so far")[0]
    return [messages[0], {**messages[1], "content": question + note}, *messages[last:]]


async def call_tool(c, tools, cfg, st, seen, good, done, messages, obs_dir, stop):
    """Run one tool call under the duplicate-call policy; yields tool_call, guard and observation events
    and appends the tool message. D-2026-11-04-04: a repeat after a poor result is a retry; a repeat after a
    substantive result is blocked; the 3rd identical call is blocked whatever the result was."""
    name, raw = c["function"]["name"], c["function"]["arguments"]
    st["tool_calls"] += 1
    try:
        args = json.loads(raw or "{}")
        if not isinstance(args, dict):
            raise TypeError("not an object")
        bad_args = ""
    except (ValueError, TypeError):
        args, bad_args = {}, "error: the arguments were not a valid JSON object. Call the tool again with valid JSON."
        st["malformed"] += 1
    sig = name + "|" + json.dumps(args, sort_keys=True)
    prev = seen.get(sig, 0)
    seen[sig] = prev + 1
    yield {"type": "tool_call", "id": c["id"], "name": name, "args": args}
    t = time.monotonic()
    if bad_args:
        out, is_err = bad_args, True
    elif prev >= 3 or (prev >= 1 and good.get(sig)):
        st["blocked"] += 1
        yield {"type": "guard", "kind": "duplicate_blocked", "message": f"{name}: identical call blocked (seen {prev}x)"}
        out, is_err = BLOCKED, False
    else:
        if prev:
            st["retries"] += 1
            yield {"type": "guard", "kind": "retry", "message": f"{name}: retry after a poor result"}
        try:
            result = await until_stopped(tools.call(name, args), stop)
            out, is_err = result if result else ("(stopped)", True)
        except Exception as e:  # noqa: BLE001 - the model gets the error and can adapt
            out, is_err = f"error: {type(e).__name__}: {e}"[:600], True
        good[sig] = substantive(out) and not is_err
        if prev:
            out = "(retry: the previous identical call returned a poor result)\n" + out
    shown = cap_obs(out, cfg["obs_cap"], obs_dir / f"{st['tool_calls']}.txt")
    messages.append({"role": "tool", "tool_call_id": c["id"], "content": shown})
    done.append(f"{name} {json.dumps(args, ensure_ascii=False)[:90]} -> {len(out)} chars")
    yield {"type": "observation", "id": c["id"], "text": shown, "chars": len(out), "error": is_err,
           "truncated": len(out) > len(shown), "ms": int((time.monotonic() - t) * 1000)}


async def until_stopped(coro, stop: asyncio.Event):
    """Await coro, but give up (return None) as soon as stop is set."""
    task, waiter = asyncio.ensure_future(coro), asyncio.ensure_future(stop.wait())
    await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
    waiter.cancel()
    if task.done():
        return task.result()
    task.cancel()
    return None


BLOCKED = ("(DUPLICATE CALL BLOCKED) You already made this exact call and got a complete result. "
           "Do not repeat it: use the result you have, or try a different query or tool.")
NO_TOOL_NUDGE = "Do not answer from memory. Look it up first: call a tool (search), then answer from its result."
NUDGE = "(Step budget used up.) Write your final answer now in plain text, from the tool results above. No tool calls."


def route_hint(question: str, cfg: dict) -> str:
    """A nudge appended to a question that asks for a file: small models otherwise web-search for it, which finds
    pages about the file; media_search searches the torrent indexes and app stores themselves."""
    import media  # the same intent rules the search page uses

    category = media.download_category(question)
    if not category:
        return ""
    cat = "" if category == "all" else category
    plat = media.query_platform(question)
    extra = f', "platform": "{plat}"' if plat else ""
    if cfg["mode"] == "bash-ws":
        call, check = 'ws media "NAME"' + (f" --category {cat}" if cat else "") + (f" --platform {plat}" if plat else ""), "ws search"
    else:
        call = 'call("media_search", {"query": NAME' + (f', "category": "{cat}"' if cat else "") + extra + "})"
        check = "web_search"
    return (f"\n\n(This asks for something to download: start with {call}, using only the item's name; it "
            f"searches torrent indexes, app stores and download sites. Use {check} after it to check what you found.)")


def conversation(run_id: str, runs_dir: str = DEFAULTS["runs_dir"]) -> list[dict]:
    """A finished run's messages without its system message, to continue it with a follow-up; [] if unknown.
    runs_dir is the person's own run folder, so a follow-up never reads another profile's runs."""
    if not re.fullmatch(r"\d{8}-\d{6}-[0-9a-f]{4}", run_id or ""):
        return []
    runs = Path(runs_dir)
    f = (runs if runs.is_absolute() else HERE / runs) / f"{run_id}.jsonl"
    if not f.exists():
        return []
    events = [json.loads(line) for line in f.read_text().splitlines() if line.strip()]
    if any(e.get("kind") == "compaction" for e in events):
        return _rebuilt(events, runs_dir)  # the saved copy lost what compaction dropped; the event log has all of it
    for ev in reversed(events):
        if ev.get("type") == "messages":
            return [m for m in ev["messages"] if m.get("role") != "system"]
    return []


def _rebuilt(events: list[dict], runs_dir: str = DEFAULTS["runs_dir"]) -> list[dict]:
    """A run's whole conversation from its event log, every tool result exactly as the model was shown it
    (its parent's first, for a follow-up of a follow-up). Used when the run was compacted to fit a small
    context: continuing it with a bigger model gets back everything compaction dropped."""
    start = next((e for e in events if e.get("type") == "start"), {})
    prompt = next((e for e in events if e.get("type") == "prompt"), {})
    out = conversation(start["parent"], runs_dir) if start.get("parent") else []
    out.append({"role": "user", "content": prompt.get("user") or start.get("question", "")})
    turn = None  # the assistant message the current step's tool calls belong to
    for e in events:
        kind = e.get("type")
        if kind == "step":
            turn = None
        elif kind == "text":
            turn = {"role": "assistant", "content": e.get("text", "")}
            out.append(turn)
        elif kind == "tool_call":
            if turn is None:
                turn = {"role": "assistant", "content": ""}
                out.append(turn)
            turn.setdefault("tool_calls", []).append({"id": e["id"], "type": "function", "function": {
                "name": e["name"], "arguments": json.dumps(e.get("args") or {}, ensure_ascii=False)}})
        elif kind == "observation":
            text = e.get("text") or ("(no result: the call was cut off)" if e.get("error") else "")
            out.append({"role": "tool", "tool_call_id": e["id"], "content": text})
        elif kind == "final":
            out.append({"role": "assistant", "content": e.get("text", "")})
            turn = None
    return out


def _evidence(messages: list[dict]) -> str:
    """Earlier tool results and questions: what a follow-up's answer may cite."""
    return "\n".join(str(m.get("content") or "") for m in messages if m.get("role") in ("tool", "user"))


async def run(question: str, cfg: dict, stop: asyncio.Event | None = None, parent: str = ""):
    """The agent loop as an async generator of events (also appended to state/agent-runs/ID.jsonl).
    parent: a finished run's id; its conversation is continued with this question as a follow-up."""
    stop = stop or asyncio.Event()
    runs = Path(cfg["runs_dir"])
    runs = runs if runs.is_absolute() else HERE / runs
    runs.mkdir(parents=True, exist_ok=True)
    run_id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
    log = open(runs / f"{run_id}.jsonl", "a")  # noqa: SIM115, ASYNC230 - closed in the finally below

    def emit(**ev) -> dict:
        ev = {"t": round(time.time(), 2), **ev}
        log.write(json.dumps(ev) + "\n")
        log.flush()
        return ev

    t0 = time.monotonic()
    st = {"steps": 0, "tool_calls": 0, "retries": 0, "blocked": 0, "malformed": 0, "compactions": 0,
          "tokens_in": 0, "tokens_out": 0}
    status, final, flags = "error", "", {}
    try:
        prov, prov_error = resolve_provider(cfg), None
    except Exception as e:  # noqa: BLE001 - reported below, after the start event
        prov, prov_error = None, e
    if prov:
        cfg = await _fit_to_model(cfg, prov)
    shown_cfg = {k: v for k, v in cfg.items() if k not in ("extra_body", "token")} | {"model": prov["model"] if prov else cfg["model"]}
    yield emit(type="start", run_id=run_id, question=question, config=shown_cfg, parent=parent)
    cfg = {**cfg, "client": f"agent-{run_id}"}  # the browser tool keeps this run's tabs apart from other agents'
    try:
        if prov_error:
            raise prov_error
        shell = Shell(cfg, runs / run_id / "work") if cfg.get("shell", "full") == "full" else None
        if cfg["mode"] == "bash-ws":
            tools, schemas = (shell, [Shell.SCHEMA]) if shell else (WsBash(cfg), [WsBash.SCHEMA])
        else:
            client = MCPClient(cfg["server_url"].rstrip("/") + "/mcp/small", cfg["client"], cfg.get("token", ""))
            schemas = await client.connect()
            tools, schemas = (Tools(client, shell), [*schemas, Shell.SCHEMA]) if shell else (client, schemas)
    except Exception as e:  # noqa: BLE001 - shown to the user as the run's error
        yield emit(type="error", message=f"{type(e).__name__}: {e}")
        yield emit(type="done", status="error", stats=st, seconds=round(time.monotonic() - t0, 1), run_id=run_id)
        log.close()
        return
    budget = int(cfg["max_steps"]) or 10**9  # 0: no step limit (Stop ends the run)
    limit_note = f" You have at most {budget} steps." if budget < 10**9 else ""
    system = SYSTEM[cfg["mode"]] + f" Today is {date.today()}." + limit_note
    if cfg["mode"] == "bash-ws":  # the commands, as an MCP client sees its tool list (~500 tokens)
        system += "\n\n" + _ws_help(cfg["ws_path"])
    earlier = conversation(parent, cfg["runs_dir"]) if parent else []
    if parent and not earlier:  # never quietly start over: the user believes the model has the earlier turns
        yield emit(type="error", message=f"This chat's earlier messages (run {parent}) could not be found, so "
                   "the model would start without them. Open the chat again from the list, or start a new chat.")
        yield emit(type="done", status="error", stats=st, seconds=round(time.monotonic() - t0, 1), run_id=run_id)
        log.close()
        return
    hint = "" if earlier else route_hint(question, cfg)  # a follow-up builds on what was already found
    messages = [{"role": "system", "content": system}, *earlier, {"role": "user", "content": question + hint}]
    yield emit(type="prompt", system=system, user=messages[-1]["content"], tools=[t["function"]["name"] for t in schemas],
               parent=parent if earlier else "", earlier=len(earlier))
    seen, good, done, evidence = {}, {}, [], question + "\n" + _evidence(earlier)
    found_before = any(m.get("role") == "tool" for m in earlier)  # a follow-up may answer from earlier results
    blocks, nudged, force, last_used, no_tool_nudged = 0, False, False, 0, found_before
    try:
        for step in range(1, budget + 1):
            if stop.is_set():
                status = "stopped"
                break
            last = step == budget or force
            if max(est_tokens(messages), last_used) > 0.75 * cfg["context_tokens"] and len(messages) > 3:
                messages = compact(messages, done)
                st["compactions"] += 1
                last_used = 0
                yield emit(type="guard", kind="compaction", message="context over 75% of budget: old results dropped")
            if last and not nudged:
                nudged = True
                messages.append({"role": "user", "content": NUDGE})
            st["steps"] = step
            yield emit(type="step", n=step, of=budget if budget < 10**9 else 0)
            try:
                reply = await until_stopped(chat(prov, cfg, messages, [] if last else schemas), stop)
            except Exception as e:  # noqa: BLE001
                yield emit(type="error", message=f"model call failed: {type(e).__name__}: {e}"[:400])
                break
            if reply is None:
                status = "stopped"
                break
            msg, usage = reply
            if reasoning := msg.pop("reasoning", ""):
                yield emit(type="thinking", text=reasoning)
            st["tokens_in"] += usage["in"]
            st["tokens_out"] += usage["out"]
            last_used = usage["in"] + usage["out"]
            messages.append(msg)
            calls = [] if last else msg.get("tool_calls", [])
            if not calls and not st["tool_calls"] and not last and not no_tool_nudged:
                no_tool_nudged = True  # small models answer from memory; one push to look it up first
                messages.pop()
                messages.append({"role": "user", "content": NO_TOOL_NUDGE})
                yield emit(type="guard", kind="no_tool", message="answered without any tool call: asked to look it up")
                continue
            if not calls:
                final = msg["content"]
                if final or last:
                    status = "answered" if not last else "forced"
                    break
                force = True  # an empty reply with no tool call: ask once more, without tools
                continue
            if msg["content"]:
                yield emit(type="text", text=msg["content"])
            for c in calls:
                async for ev in call_tool(c, tools, cfg, st, seen, good, done, messages, runs / run_id, stop):
                    yield emit(**ev)
                    evidence += ev.get("text", "") if ev["type"] == "observation" else ""
                    if ev.get("kind") == "duplicate_blocked":
                        blocks += 1
                        force = force or blocks >= 2  # nudge once (the blocked result), then force an answer
            if stop.is_set():
                status = "stopped"
                break
        if not final and status in ("answered", "forced", "error") and not stop.is_set():
            final = "(no answer was produced)"
        if final and status != "stopped":
            bad_urls, bad_nums = claim_check(final, evidence)
            revised = False
            if bad_urls:  # one chance to fix it, without tools; then strip what is still unverified
                messages += [{"role": "user", "content": "These URLs are not in any tool result: " + ", ".join(bad_urls)
                              + ". Rewrite your answer citing only URLs from the tool results. Reply with the "
                              "answer itself: no apology, no mention of this note or of a previous draft."}]
                reply = await until_stopped(chat(prov, cfg, messages, []), stop)
                if reply and reply[0]["content"]:
                    reply[0].pop("reasoning", None)
                    messages.append(reply[0])
                    final, revised = reply[0]["content"], True
                    st["tokens_in"] += reply[1]["in"]
                    st["tokens_out"] += reply[1]["out"]
                    bad_urls, bad_nums = claim_check(final, evidence)
                for u in bad_urls:
                    final = final.replace(u, "[unverified link removed]")
            flags = {"urls_unverified": bad_urls, "numbers_unverified": bad_nums[:8], "revised": revised,
                     "no_tool_calls": not st["tool_calls"] and not found_before}
            if bad_urls or bad_nums or revised or flags["no_tool_calls"]:
                yield emit(type="guard", kind="claim_check", message=_claim_note(flags))
            cites = list(dict.fromkeys(find_urls(final)))
            yield emit(type="final", text=final, urls=cites, flags=flags)
    except Exception as e:  # noqa: BLE001
        status = "error"
        yield emit(type="error", message=f"{type(e).__name__}: {e}"[:400])
    finally:
        wall = round(time.monotonic() - t0, 1)
        done_ev = {"t": round(time.time(), 2), "type": "done", "status": status, "stats": st, "seconds": wall,
                   "run_id": run_id, "flags": flags}
        names = [s["function"]["name"] for s in schemas]
        log.write(json.dumps({"type": "messages", "messages": messages, "tools": names}) + "\n")
        log.write(json.dumps(done_ev) + "\n")
        log.close()
        if st["tool_calls"]:
            await _release_browser(cfg)
        client = getattr(tools, "mcp", tools)  # Tools wraps the MCP client beside the shell
        if callable(getattr(client, "close", None)):
            await client.close()
    yield done_ev


async def _release_browser(cfg: dict) -> None:
    """Close the browser tabs this run opened. Its browser client name (agent-<run id>) belongs to this run alone, so
    nobody else would, and open tabs count against the server's tab limit until they time out."""
    client = MCPClient(cfg["server_url"].rstrip("/") + "/mcp/small", cfg.get("client", ""))
    try:
        await client.connect()
        await client.call("call", {"tool": "browser", "args": {"action": "close"}})
    except Exception:  # noqa: BLE001, S110 - the server is gone, or the run never opened a browser: nothing to release
        pass
    finally:
        with contextlib.suppress(Exception):
            await client.close()


def _claim_note(f: dict) -> str:
    parts = [f"{len(f['urls_unverified'])} unverified link(s)"] if f["urls_unverified"] else []
    parts += ["answer has no tool evidence"] if f["no_tool_calls"] else []
    parts += [f"numbers not in any result: {', '.join(f['numbers_unverified'][:5])}"] if f["numbers_unverified"] else []
    return "; ".join(parts) or "a link in the first draft was not in any tool result; the answer was rewritten once"


def history(runs_dir: str = DEFAULTS["runs_dir"], limit: int = 200) -> list[dict]:
    """Past runs, newest first: id, question, parent (the run it continues), model, mode, status, steps,
    seconds. Reads only each transcript's first line and its tail, so a long run costs no more than a short one."""
    d = Path(runs_dir)
    d = d if d.is_absolute() else HERE / d
    out = []
    for f in sorted(d.glob("*.jsonl"), reverse=True)[:limit]:
        row = {"run_id": f.stem}
        try:
            with f.open("rb") as fh:
                first = fh.readline()
                fh.seek(max(0, f.stat().st_size - 8192))
                tail = fh.read().decode(errors="replace").splitlines()[1:]
            ev = json.loads(first)
            if ev.get("type") == "start":
                row |= {"question": ev["question"], "parent": ev.get("parent", ""),
                        "model": ev["config"].get("model"), "mode": ev["config"]["mode"]}
            for line in reversed(tail):
                if '"type": "done"' in line:
                    ev = json.loads(line)
                    row |= {"status": ev["status"], "steps": ev["stats"]["steps"], "seconds": ev["seconds"]}
                    break
        except (OSError, ValueError, KeyError):
            continue
        out.append(row)
    return out


PANEL_KEYS = ("provider", "model", "base_url", "api", "key_env", "mode", "max_steps")


def panel_overrides(body: dict) -> dict:
    """The few settings the panel may send; types are checked, anything else is ignored."""
    out = {k: str(body[k]).strip() for k in PANEL_KEYS if k != "max_steps" and body.get(k)}
    if str(body.get("max_steps", "")).isdigit():
        out["max_steps"] = min(int(body["max_steps"]), MAX_STEPS_LIMIT)  # 0 = no limit
    if out.get("mode") not in (None, "mcp", "bash-ws") or out.get("api") not in (None, "openai", "anthropic"):
        raise ValueError("unknown mode or api")
    return out


def panel_config() -> dict:
    """Defaults, presets and the cloud providers that are configured (names only, never keys)."""
    try:
        import llm
        cloud = [{"name": f"cloud:{n}", "model": m, "models": llm.provider_models(n)} for n, m, *_ in llm._providers()]
    except Exception:  # noqa: BLE001 - the panel still works with local servers
        cloud = []
    return {"defaults": load_config(), "presets": PRESETS, "cloud": cloud}


def replay(run_id: str, runs_dir: str = DEFAULTS["runs_dir"]) -> list[dict]:
    """The events of one past run (without the training-data messages line); [] for an unknown id."""
    if not re.fullmatch(r"\d{8}-\d{6}-[0-9a-f]{4}", run_id):
        return []
    runs = Path(runs_dir)
    f = (runs if runs.is_absolute() else HERE / runs) / f"{run_id}.jsonl"
    events = [json.loads(line) for line in f.read_text().splitlines()] if f.exists() else []
    return [e for e in events if e["type"] != "messages"]


def retry_of(run_id: str, runs_dir: str = DEFAULTS["runs_dir"]) -> dict:
    """The question and parent of a finished run to retry: the new run starts from the same parent, so the
    old answer is never in its context. Refuses an unknown run and one that a follow-up continues from."""
    events = replay(run_id, runs_dir)
    if not events or events[0].get("type") != "start":
        raise ValueError("no such run")
    if any(r.get("parent") == run_id for r in history(runs_dir, limit=10**6)):
        raise ValueError("only the latest answer in a chat can be retried")
    return {"question": events[0]["question"], "parent": events[0].get("parent", "")}


def forget(run_id: str, runs_dir: str = DEFAULTS["runs_dir"]) -> None:
    """Delete a run: its transcript and its folder (shell work, saved outputs). Gone from the history and
    from every later conversation."""
    import shutil
    if not re.fullmatch(r"\d{8}-\d{6}-[0-9a-f]{4}", run_id):
        return
    runs = Path(runs_dir)
    runs = runs if runs.is_absolute() else HERE / runs
    (runs / f"{run_id}.jsonl").unlink(missing_ok=True)
    shutil.rmtree(runs / run_id, ignore_errors=True)


async def cli(args) -> int:
    cfg = load_config(args.config, provider=args.provider, model=args.model, mode=args.mode,
                      base_url=args.base_url, max_steps=args.steps, server_url=args.server_url)
    stop = asyncio.Event()
    async for ev in run(args.question, cfg, stop, getattr(args, "continue_run", "") or ""):
        k = ev["type"]
        if k == "step":
            print(f"\n[step {ev['n']}/{ev['of']}]")
        elif k == "tool_call":
            print(f"  -> {ev['name']} {json.dumps(ev['args'], ensure_ascii=False)[:160]}")
        elif k == "observation":
            print(f"     {ev['chars']} chars{' (truncated)' if ev['truncated'] else ''}: "
                  f"{' '.join(ev['text'].split())[:140]}")
        elif k in ("guard", "error"):
            print(f"  !! {ev.get('kind', 'error')}: {ev['message']}")
        elif k == "text":
            print(f"  .. {ev['text'][:200]}")
        elif k == "final":
            print(f"\n{ev['text']}")
        elif k == "done":
            s = ev["stats"]
            print(f"\n{ev['status']} | {s['steps']} steps, {s['tool_calls']} calls, {s['retries']} retries, "
                  f"{s['blocked']} blocked | {s['tokens_in']}+{s['tokens_out']} tokens | {ev['seconds']}s | {ev['run_id']}")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("question")
    ap.add_argument("--config")
    ap.add_argument("--provider", help=f"{', '.join(PRESETS)}, or cloud:{'|'.join(CLOUD)}")
    ap.add_argument("--model")
    ap.add_argument("--base-url")
    ap.add_argument("--mode", choices=["mcp", "bash-ws"])
    ap.add_argument("--steps", type=int)
    ap.add_argument("--continue", dest="continue_run", metavar="RUN_ID",
                    help="continue a finished run (its id from state/agent-runs/) with this question as a follow-up")
    ap.add_argument("--server-url", help="the web-search server (default http://127.0.0.1:8765)")
    sys.exit(asyncio.run(cli(ap.parse_args())))
