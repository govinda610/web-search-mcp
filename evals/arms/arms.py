"""Workdir + pi command for one run of one arm. Arms differ only in how the web tools reach the model."""
import json
import os
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
BASE = Path(os.environ.get("ARMS_DIR", REPO / "state/eval-arms"))  # results, work dirs, truth
NPM = Path.home() / ".pi/agent/npm/node_modules"
URL = os.environ.get("ARMS_MCP_URL", "http://127.0.0.1:8765/mcp")  # the server under test; WSM_TOKEN = its token
OTHER = ["context7", "StitchMCP", "alphaxiv", "maps-grounding-lite", "reading-memory", "awwwards"]
PREAMBLE = ("Today is 2026-12-15. Do the user's task with your web tools. End with a concise answer that cites the "
            "source links you used. Never invent facts, numbers or links. Work in the current directory.")
_help = subprocess.run([str(REPO / "ws"), "help"], capture_output=True, text=True, check=False).stdout.strip()
CLI_NOTE = ("Your web tools are the `ws` command, run with the bash tool. Long output is saved to a file the notice "
            "names.\n" + _help)


def mcp_json(exposure: str) -> dict:
    servers = {n: {"enabled": False} for n in OTHER}
    servers["web-search"] = {"url": URL, "headers": {"Authorization": "Bearer ${WSM_TOKEN}"}, "exposure": exposure}
    return {"mcpServers": servers}


def setup(arm: str, model: str, prompt: str, workdir: Path) -> tuple[list, dict]:
    workdir.mkdir(parents=True, exist_ok=True)
    cmd = ["pi", "-a", "-ne", "-e", str(NPM / "pi-claude-bridge"), "-e", str(NPM / "pi-agy-provider"), "-e", "builtin:mcp", "-e", "builtin:codemode",
           "--no-skills", "--no-context-files", "--no-prompt-templates", "--no-session", "--mode", "json",
           "--model", model, "--thinking", "low", "--append-system-prompt", PREAMBLE]
    env = {**os.environ}
    if arm == "cli":
        cmd += ["--no-mcp", "--tools", "read,write,bash", "--append-system-prompt", CLI_NOTE]
        env.update(PATH=f"{REPO}:{env['PATH']}", MCP_URL=URL, MCP_AUTH_TOKEN=env["WSM_TOKEN"])
    else:
        (workdir / ".pi").mkdir(exist_ok=True)
        exposure = "direct" if arm == "mcp" else "codemode"
        (workdir / ".pi/mcp.json").write_text(json.dumps(mcp_json(exposure)))
        cmd += ["--tools", "read,write,bash," + ("codemode" if arm == "code" else "mcp__web_search__*")]
    return cmd + [prompt], env
