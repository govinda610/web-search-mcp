"""Multi-model eval of the MCP browser tool: run evals/browser_tasks.jsonl through agent.py's loop.

The server drives one shared Chrome, so runs are strictly sequential with --gap seconds between
them. Each final answer is scored with the task's regex check; steps, tokens, seconds, browser
actions used and tool errors are recorded. Ctrl-C stops cleanly and writes what has run so far.

    .venv/bin/python evals/browser_eval.py --models cloud:zai/glm-5.3-flash --tasks all
"""
import argparse
import asyncio
import json
import re
import signal
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))  # run from anywhere: import the repo's agent.py and llm.py

import httpx  # noqa: E402

import agent  # noqa: E402

TASKS_FILE = HERE / "browser_tasks.jsonl"


def load_tasks(ids: str) -> list[dict]:
    """The chosen tasks in file order: 'all' or a comma-separated id list."""
    tasks = [json.loads(line) for line in TASKS_FILE.read_text().splitlines() if line.strip()]
    if ids == "all":
        return tasks
    by_id = {t["id"]: t for t in tasks}
    want = [i.strip() for i in ids.split(",") if i.strip()]
    missing = [i for i in want if i not in by_id]
    if missing:
        raise SystemExit("unknown task ids: " + ", ".join(missing))
    return [t for t in tasks if t["id"] in want]


def score(answer: str, check: dict) -> tuple[bool, list[str]]:
    """(pass, failed rules), case-insensitive: any=one must match, all=every, none=never."""
    text = answer or ""
    fails = []
    if check.get("any") and not any(re.search(p, text, re.I) for p in check["any"]):
        fails.append("any: " + " | ".join(check["any"]))
    fails += ["all: " + p for p in check.get("all", []) if not re.search(p, text, re.I)]
    fails += ["none: " + p for p in check.get("none", []) if re.search(p, text, re.I)]
    return not fails, fails


def browser_action(name: str, args: dict) -> str | None:
    """The browser action behind a tool call: unified browser tool, browser_* tools, or ws browser."""
    if name == "browser":
        return str(args.get("action") or "?")
    if name.startswith("browser_"):
        return name.removeprefix("browser_")
    if name == "call":
        tool = str(args.get("tool") or "")
        inner = args.get("args") or {}
        if isinstance(inner, str):  # some models pass the nested args as a JSON string
            try:
                inner = json.loads(inner)
            except ValueError:
                inner = {}
        if tool == "browser":
            return str(inner.get("action") or "?") if isinstance(inner, dict) else "?"
        if tool.startswith("browser_"):
            return tool.removeprefix("browser_")
    if name == "bash":  # bash-ws mode: ws browser '{"action": ...}'
        words = str(args.get("command") or "").split(None, 2)
        if len(words) >= 3 and words[0] == "ws" and words[1] == "browser":
            try:
                return str(json.loads(words[2].strip("'\"")).get("action") or "?")
            except ValueError:
                return "?"
    return None


async def run_task(task: dict, provider: str, model: str, args, stop: asyncio.Event) -> dict:
    """One agent run of one task; the row the eval reports and saves."""
    cfg = agent.load_config(provider=provider, model=model, mode=args.mode,
                            max_steps=args.steps, server_url=args.server_url)
    row = {"task": task["id"], "model": f"{provider}/{model}" if model else provider,
           "status": "error", "final": "", "steps": 0, "tool_calls": 0, "tokens_in": 0,
           "tokens_out": 0, "seconds": 0.0, "run_id": "", "actions": [], "errors": [],
           "pass": False, "failed_checks": []}
    acts = {}  # tool_call id -> browser action, to attribute observation errors
    async for ev in agent.run(task["question"], cfg, stop):
        kind = ev.get("type")
        if kind == "tool_call":
            act = browser_action(ev["name"], ev.get("args") or {})
            acts[ev["id"]] = act
            if act:
                row["actions"].append(act)
        elif kind == "observation" and ev.get("error") and acts.get(ev["id"]):
            row["errors"].append(f"{acts[ev['id']]}: {' '.join(ev['text'].split())[:160]}")
        elif kind == "final":
            row["final"] = ev.get("text", "")
        elif kind == "done":
            s = ev["stats"]
            row.update(status=ev["status"], steps=s["steps"], tool_calls=s["tool_calls"],
                       tokens_in=s["tokens_in"], tokens_out=s["tokens_out"],
                       seconds=ev["seconds"], run_id=ev["run_id"])
    row["pass"], row["failed_checks"] = score(row["final"], task["check"])
    return row


async def provider_note(spec: str) -> str:
    """'' when the model can run, else why to skip it: cloud must be configured, local endpoint up."""
    provider = spec.partition("/")[0]
    if provider.startswith("cloud:"):
        import llm
        names = {n for n, *_ in llm._providers()}
        return "" if provider.split(":", 1)[1] in names else "not configured in pi (see llm.py)"
    base = agent.PRESETS.get(provider, {}).get("base_url", "")
    if not base:
        return f"unknown provider {provider!r}"
    try:
        async with httpx.AsyncClient(timeout=3) as c:
            r = await c.get(base + "/models")
        return "" if r.status_code < 400 else f"endpoint answered HTTP {r.status_code}"
    except Exception as e:  # noqa: BLE001 - a down endpoint is a skip, not a crash
        return f"endpoint down ({type(e).__name__})"


def totals(results: list[dict]) -> dict:
    """Per-model pass/fail counts and summed steps/seconds."""
    out = {}
    for r in results:
        t = out.setdefault(r["model"], {"pass": 0, "fail": 0, "steps": 0, "seconds": 0.0})
        t["pass" if r["pass"] else "fail"] += 1
        t["steps"] += r["steps"]
        t["seconds"] += r["seconds"]
    return out


def print_table(results: list[dict], tasks: list[dict]) -> None:
    """model x task cells 'PASS n' / 'FAIL n' (n = steps), then per-model totals."""
    models = list(dict.fromkeys(r["model"] for r in results))
    if not models:
        print("no runs completed")
        return
    by = {(r["model"], r["task"]): r for r in results}
    ids = [t["id"] for t in tasks]
    print("model".ljust(28) + "".join(i[:11].rjust(12) for i in ids))
    for m in models:
        cells = []
        for i in ids:
            r = by.get((m, i))
            cells.append((f"{'PASS' if r['pass'] else 'FAIL'} {r['steps']}" if r else "-").rjust(12))
        print(m[:28].ljust(28) + "".join(cells))
    for m, t in totals(results).items():
        print(f"{m}: {t['pass']} pass / {t['fail']} fail, {t['steps']} steps, {t['seconds']:.0f}s")


async def main(args) -> int:
    tasks = load_tasks(args.tasks)
    plan = []
    for spec in [s.strip() for s in args.models.split(",") if s.strip()]:
        provider, _, model = spec.partition("/")
        plan.append((spec, provider, model, await provider_note(spec)))
    if args.dry_run:
        print(f"mode={args.mode} steps={args.steps} server={args.server_url} gap={args.gap}s out={args.out}")
        for spec, _, _, note in plan:
            print(f"model {spec}: {'SKIP - ' + note if note else 'ready'}")
        for t in tasks:
            print(f"task {t['id']}: needs {', '.join(t['needs'])}")
        return 0
    stop = asyncio.Event()
    try:  # Ctrl-C finishes the current run, then stops; the except below is the fallback
        asyncio.get_running_loop().add_signal_handler(signal.SIGINT, stop.set)
    except NotImplementedError:
        pass
    results = []
    out = Path(args.out)

    def write() -> None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps({"started": args.started, "mode": args.mode, "steps": args.steps,
                                   "server_url": args.server_url, "results": results,
                                   "totals": totals(results)}, indent=1))

    try:
        for spec, provider, model, note in plan:
            if note:
                print(f"SKIP {spec}: {note}")
                continue
            for task in tasks:
                if stop.is_set():
                    break
                if results:
                    await asyncio.sleep(args.gap)
                print(f"RUN {spec} {task['id']}", flush=True)
                row = await run_task(task, provider, model, args, stop)
                results.append(row)
                write()  # after every run, so Ctrl-C keeps what has finished
                mark = "PASS" if row["pass"] else "FAIL"
                print(f"  {mark} {row['status']} {row['steps']} steps {row['seconds']}s"
                      + (f" | {row['failed_checks'][0]}" if row["failed_checks"] else ""))
            if stop.is_set():
                break
    except KeyboardInterrupt:
        print("\ninterrupted")
    write()
    print_table(results, tasks)
    print(f"results written to {out}")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--models", default="cloud:zai/glm-5.3-flash",
                    help="comma list of provider/model, e.g. cloud:zai/glm-5.3-flash,llama-server/MODEL")
    ap.add_argument("--tasks", default="all", help="task ids comma-separated, or all")
    ap.add_argument("--mode", choices=["mcp", "bash-ws"], default="mcp")
    ap.add_argument("--steps", type=int, default=25)
    ap.add_argument("--server-url", default="http://127.0.0.1:8765")
    ap.add_argument("--out", default=f"/tmp/ws-browser/eval-{time.strftime('%Y%m%d-%H%M%S')}.json")
    ap.add_argument("--gap", type=float, default=5, help="seconds between runs (one shared Chrome)")
    ap.add_argument("--dry-run", action="store_true", help="print the plan and exit")
    a = ap.parse_args()
    a.started = time.strftime("%Y-%m-%d %H:%M:%S")
    raise SystemExit(asyncio.run(main(a)))
