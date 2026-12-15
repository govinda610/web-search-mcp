"""python3 run.py WORKER(0|1) [REPLICATE]: runs this worker's (task, model) blocks, all arms in random order."""
import json
import random
import subprocess
import sys
import time
from pathlib import Path

from arms import BASE

sys.path.insert(0, str(Path(__file__).parent)); import arms

MODELS = ["zai/glm-5.3-flash", "claude-bridge/claude-haiku-5-5", "antigravity/gemini-4-hydrogen", "kimi-coding/kimi-for-coding"]
WORKER_MODELS = {0: {MODELS[0], MODELS[3]}, 1: {MODELS[1], MODELS[2]}}
ARMS = ["cli", "mcp", "code"]
OUT = BASE / "results"
TIMEOUT = 360


def schedule(rep: int = 0, which: str = "base") -> list:
    tasks = sorted((t for t in json.load(open(Path(__file__).parent / "tasks.json")) if t.get("set", "base") == which),
                   key=lambda t: t["cat"])
    if which == "hard":  # Gemini answers from its own Google search instead of the tools: not in the hard set
        trio = [m for m in MODELS if "gemini" not in m]
        return [(t, trio[(i + rep) % 3]) for i, t in enumerate(tasks)]
    return [(t, MODELS[(i + rep) % 4]) for i, t in enumerate(tasks)]  # round robin: each model gets 6, across types


def run_one(task: dict, model: str, arm: str, pos: int, rep: int) -> None:
    tag = f"{task['id']}__{model.replace('/', '_')}__{arm}__r{rep}"
    meta_path = OUT / f"{tag}.meta.json"
    if meta_path.exists():
        return
    wd = BASE / "work" / tag
    cmd, env = arms.setup(arm, model, task["prompt"], wd)
    env["WS_SESSION"] = tag  # the CLI's browser state, separate per run like an MCP session
    t0, status = time.time(), "ok"
    with open(OUT / f"{tag}.events.jsonl", "w") as out:
        try:
            p = subprocess.run(cmd, cwd=wd, env=env, stdout=out, stderr=subprocess.PIPE, text=True,
                               timeout=600 if task.get("set") == "hard" else TIMEOUT, check=False)
            if p.returncode:
                status, err = "error", p.stderr[-500:]
        except subprocess.TimeoutExpired:
            status = "timeout"
    meta = {"task": task["id"], "cat": task["cat"], "model": model, "arm": arm, "pos": pos, "rep": rep,
            "status": status, "seconds": round(time.time() - t0, 1), "started": t0, "workdir": str(wd)}
    if status == "error":
        meta["stderr"] = err
    meta_path.write_text(json.dumps(meta))
    print(time.strftime("%H:%M:%S"), tag, status, meta["seconds"], flush=True)


if __name__ == "__main__":
    worker = int(sys.argv[1])
    plan = [(int(r), w) for r, w in (x.split(":") for x in sys.argv[2:])] or [(0, "base")]  # e.g. 1:base 0:hard
    OUT.mkdir(exist_ok=True)
    blocks = [(task, model, rep) for rep, which in plan for task, model in schedule(rep, which)]
    for i, (task, model, rep) in enumerate(blocks):
        rng = random.Random(f"{task['id']}{model}{rep}")  # the arm order of a block doesn't depend on the worker
        if i % 2 == worker:
            order = ARMS[:]
            rng.shuffle(order)
            for pos, arm in enumerate(order):
                run_one(task, model, arm, pos, rep)
