"""uv run --with scipy --with numpy analyze.py: arm comparison from results/graded.jsonl."""
import json
import math
import os
import random
import statistics as st
from collections import defaultdict

from scipy.stats import binomtest, wilcoxon

from arms import BASE

rows = [json.loads(l) for l in open(str(BASE / "results/graded.jsonl"))]
if os.environ.get("NO_GEMINI"):
    rows = [r for r in rows if "gemini" not in r["model"]]
ARMS = ["cli", "mcp", "code"]


def wilson(k, n, z=1.96):
    if not n:
        return (0, 0)
    p = k / n; d = 1 + z * z / n; c = p + z * z / (2 * n); h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return ((c - h) / d, (c + h) / d)


def summary(sel, label):
    print(f"\n## {label}\n| arm | runs | success | 95% CI | median context tok | median output tok | median turns | median tool calls | median s | used our tools | raw curl/http | timeouts |")
    print("|---|---|---|---|---|---|---|---|---|---|---|---|")
    for a in ARMS:
        r = [x for x in sel if x["arm"] == a]
        if not r:
            continue
        k = sum(x["success"] for x in r); lo, hi = wilson(k, len(r))
        def med(f, r=r):
            return round(st.median(x[f] for x in r))
        print(f"| {a} | {len(r)} | {k}/{len(r)} ({k/len(r):.0%}) | {lo:.0%}–{hi:.0%} | {med('context')} | {med('output')} | "
              f"{med('turns')} | {med('tool_calls')} | {med('seconds')} | {sum(x['ours'] > 0 for x in r)} | {sum(x['raw_http'] > 0 for x in r)} | "
              f"{sum(x['status'] == 'timeout' for x in r)} |")


def paired():
    blocks = defaultdict(dict)
    for x in rows:
        blocks[(x["task"], x["model"], x["rep"])][x["arm"]] = x
    print("\n## Paired comparisons (same task, same model)\n| pair | blocks | A wins / B wins (success) | McNemar p | "
          "context A/B (geo-mean ratio, 95% CI) | Wilcoxon p (context) | time A/B | Wilcoxon p (time) |")
    print("|---|---|---|---|---|---|---|---|")
    for a, b in [("cli", "mcp"), ("cli", "code"), ("code", "mcp")]:
        both = [v for v in blocks.values() if a in v and b in v]
        if len(both) < 3:
            continue
        aw = sum(v[a]["success"] and not v[b]["success"] for v in both)
        bw = sum(v[b]["success"] and not v[a]["success"] for v in both)
        p = binomtest(aw, aw + bw).pvalue if aw + bw else 1.0
        lr = [math.log(max(v[a]["context"], 1) / max(v[b]["context"], 1)) for v in both]
        lt = [math.log(max(v[a]["seconds"], 1) / max(v[b]["seconds"], 1)) for v in both]
        print(f"| {a} vs {b} | {len(both)} | {aw} / {bw} | {p:.3f} | {ratio_ci(lr)} | {wp(lr)} | {ratio_ci(lt)} | {wp(lt)} |")


def ratio_ci(logs, n=4000):
    rng = random.Random(0)
    boots = sorted(st.mean(rng.choice(logs) for _ in logs) for _ in range(n))
    return f"{math.exp(st.mean(logs)):.2f} ({math.exp(boots[int(.025*n)]):.2f}–{math.exp(boots[int(.975*n)]):.2f})"


def wp(logs):
    try:
        return f"{wilcoxon(logs).pvalue:.3f}"
    except ValueError:
        return "–"


def by(field, label):
    keys = sorted({x[field] for x in rows})
    print(f"\n## Success by {label}\n| {label} | " + " | ".join(ARMS) + " |\n|---|" + "---|" * len(ARMS))
    for k in keys:
        cells = []
        for a in ARMS:
            r = [x for x in rows if x[field] == k and x["arm"] == a]
            cells.append(f"{sum(x['success'] for x in r)}/{len(r)} · {round(st.median(x['context'] for x in r)) if r else '-'} tok")
        print(f"| {k} | " + " | ".join(cells) + " |")


summary(rows, f"All runs ({len(rows)})")
paired()
by("cat", "task type")
by("model", "model")
print("\n## Failures\n" + "\n".join(f"- {x['tag']}: {x['status']} {json.dumps(x['checks'])[:160]}"
                                    for x in rows if not x["success"]))
