"""Metrics from one run's pi JSON events."""
import json
import re
from pathlib import Path

URL = re.compile(r"https?://[^\s<>\"'`\])]+")


def norm(u: str) -> str:
    u = u.rstrip(".,;:*_)").split("#")[0].split("?")[0].lower()
    return re.sub(r"^https?://(www\.)?", "", u).rstrip("/")


def parse(events_path: Path) -> dict:
    m = {"final": "", "input": 0, "output": 0, "cache_read": 0, "cache_write": 0, "turns": 0,
         "tool_calls": 0, "tool_errors": 0, "ours": 0, "raw_http": 0, "tools": {}, "corpus": ""}
    corpus = []
    for line in events_path.read_text(errors="replace").splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        kind = e.get("type")
        if kind == "message_end" and e["message"].get("role") == "assistant":
            msg = e["message"]; u = msg.get("usage") or {}
            m["turns"] += 1
            m["input"] += u.get("input", 0); m["output"] += u.get("output", 0)
            m["cache_read"] += u.get("cacheRead", 0); m["cache_write"] += u.get("cacheWrite", 0)
            text = " ".join(c.get("text", "") for c in msg.get("content", []) if c.get("type") == "text").strip()
            if text:
                m["final"] = text
        elif kind == "tool_execution_start":
            m["tool_calls"] += 1; m["tools"][e["toolName"]] = m["tools"].get(e["toolName"], 0) + 1
            corpus.append(json.dumps(e.get("args", {})))
            args = e.get("args")
            if isinstance(args, str):  # some models send the arguments as a JSON string
                try:
                    args = json.loads(args)
                except ValueError:
                    args = {"command": args}
            args = args if isinstance(args, dict) else {}
            cmd = str(args.get("command", "")) + str(args.get("code", ""))
            if e["toolName"].startswith("mcp__web_search") or re.search(r"(^|[;&|(\s])(\./)?ws\s|tools\.mcp__web_search", cmd):
                m["ours"] += 1
            elif e["toolName"] == "bash" and re.search(r"\b(curl|wget|requests|urllib|httpx)\b", cmd):
                m["raw_http"] += 1
        elif kind == "tool_execution_end":
            m["tool_errors"] += bool(e.get("isError"))
            for c in (e.get("result") or {}).get("content", []) or []:
                if isinstance(c, dict) and c.get("type") == "text":
                    corpus.append(c["text"])
    m["corpus"] = "\n".join(corpus)
    m["context"] = m["input"] + m["cache_read"] + m["cache_write"]
    return m
