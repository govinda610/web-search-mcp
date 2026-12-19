"""python3 run.py WORKER(0|1) [REPLICATE]: runs this worker's (task, model) blocks, all arms in random order."""
import json
import os
import random
import subprocess
import sys
import time
from pathlib import Path

from arms import BASE

sys.path.insert(0, str(Path(__file__).parent)); import arms

# The first pass ran four models round-robin over the base tasks (rotations 0 and 1) and three over the hard set.
# That mapping is kept so those runs count as repeat 0; MiniMax was added afterwards as rotation 2.
OLD4 = ["zai/glm-5.3-flash", "claude-bridge/claude-haiku-5-5", "antigravity/gemini-4-hydrogen",
        "kimi-coding/kimi-for-coding"]
FAIR3 = ["zai/glm-5.3-flash", "claude-bridge/claude-haiku-5-5", "kimi-coding/kimi-for-coding"]
MINIMAX = "minimax/MiniMax-M3.1-Flash"
MODELS = OLD4 + [MINIMAX]
WORKER_MODELS = {0: {OLD4[0], OLD4[3]}, 1: {OLD4[1], OLD4[2]}, 2: {MINIMAX}}
ARMS = ["cli", "mcp", "code"]
OUT = BASE / "results"
TIMEOUT = 360


def schedule(rotation: int = 0, which: str = "base", repeats: int = 1) -> list:
    """The (task, model, repeat) blocks to run.

    rotation 0/1 keep the first pass's round-robin over the four original models (so those runs are repeat 0);
    rotation 2 is MiniMax on every task. The hard and discriminating sets use the three fair models, because
    Gemini's mcp arm is not a fair MCP test (it reaches MCP tools only through a generic bridge)."""
    tasks = sorted((t for t in json.load(open(Path(__file__).parent / "tasks.json")) if t.get("set", "base") == which),
                   key=lambda t: t["cat"])
    if rotation >= 2:  # MiniMax (the fifth model) is measured on every task, not round-robin
        pairs = [(t, MINIMAX) for t in tasks]
    elif which == "base":
        pairs = [(t, OLD4[(i + rotation) % 4]) for i, t in enumerate(tasks)]
    else:
        pairs = [(t, FAIR3[(i + rotation) % 3]) for i, t in enumerate(tasks)]
    return [(t, m, r) for r in range(repeats) for t, m in pairs]


def run_one(task: dict, model: str, arm: str, pos: int, rep: int, rotation: int = 0) -> None:
    tag = f"{task['id']}__{model.replace('/', '_')}__{arm}__rot{rotation}_r{rep}"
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
                               timeout=600 if task.get("set") in ("hard", "disc") or task["cat"] == "browser"
                               else TIMEOUT, check=False)
            if p.returncode:
                status, err = "error", p.stderr[-500:]
        except subprocess.TimeoutExpired:
            status = "timeout"
    meta = {"task": task["id"], "cat": task["cat"], "model": model, "arm": arm, "pos": pos, "rep": rep,
            "rotation": rotation,
            "status": status, "seconds": round(time.time() - t0, 1), "started": t0, "workdir": str(wd)}
    if status == "error":
        meta["stderr"] = err
    meta_path.write_text(json.dumps(meta))
    print(time.strftime("%H:%M:%S"), tag, status, meta["seconds"], flush=True)


# The order cells are run in: the sets that discriminate first (the new "disc" tasks, then the hard ones), then the
# saturated base set. Within a set, the missing repeats come before the remaining rotations, so an interrupted run
# still leaves complete cells.
SET_PRIORITY = {"disc": 0, "hard": 1, "base": 2}


def plan_blocks(spec: str) -> list:
    """SPEC: comma-separated ROTATION:SET[:REPEATS] items, e.g. "0:disc:3,1:disc:3,0:hard:3,2:base:3,0:base:2"."""
    blocks = []
    for item in spec.split(","):
        bits = item.split(":")
        rotation, which = int(bits[0]), bits[1]
        repeats = int(bits[2]) if len(bits) > 2 else 1
        blocks += [(t, m, r, rotation) for t, m, r in schedule(rotation, which, repeats)]
    return blocks


if __name__ == "__main__":
    worker, spec = int(sys.argv[1]), (sys.argv[2] if len(sys.argv) > 2 else "0:base")
    workers = int(os.environ.get("ARMS_WORKERS", "3"))
    OUT.mkdir(exist_ok=True)
    blocks = plan_blocks(spec)
    blocks.sort(key=lambda b: (SET_PRIORITY.get(b[0].get("set", "base"), 3), b[3], b[2]))
    for i, (task, model, rep, rotation) in enumerate(blocks):
        rng = random.Random(f"{task['id']}{model}{rep}")  # the arm order of a block doesn't depend on the worker
        if i % workers == worker:
            order = ARMS[:]
            rng.shuffle(order)
            for pos, arm in enumerate(order):
                if "gemini" in model and arm == "mcp":
                    continue  # not a fair MCP test for this model (see FAIR_MODELS)
                run_one(task, model, arm, pos, rep, rotation)
