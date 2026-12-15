"""python3 grade.py: one row per finished run in results/graded.jsonl."""
import json
import sys
from pathlib import Path

from arms import BASE

sys.path.insert(0, str(Path(__file__).parent))
from grade_checks import check, judge
from grade_links import link_stats
from grade_parse import parse

R = BASE / "results"
TASKS = {t["id"]: t for t in json.load(open(Path(__file__).parent / "tasks.json"))}
JCACHE = R / "judged.json"
judged = json.loads(JCACHE.read_text()) if JCACHE.exists() else {}
rows = []
for mp in sorted(R.glob("*.meta.json")):
    meta = json.loads(mp.read_text()); tag = mp.name[:-len(".meta.json")]
    task = TASKS[meta["task"]]
    m = parse(R / f"{tag}.events.jsonl")
    links = link_stats(m["final"], m["corpus"], task["prompt"])
    res = check(task, m, links, meta["workdir"]) if meta["status"] == "ok" and m["final"] else {}
    ran = meta["status"] == "ok" and bool(m["final"])
    passed = ran and all(v for k, v in res.items() if not k.endswith(("_frac", "_grounded")))
    if passed and "judge" in task["check"]:
        if tag not in judged:
            judged[tag] = judge(task, m["final"]); JCACHE.write_text(json.dumps(judged))
        res["judge"] = judged[tag]; passed = judged[tag]
    rows.append({**meta, "tag": tag, "success": passed, "checks": res, "made_up": len(links["made_up_links"]),
                 "made_up_links": links["made_up_links"][:5], "native_search": m["tools"].get("antigravity", 0), "links": links["links"],
                 **{k: m[k] for k in ("input", "output", "cache_read", "cache_write", "context", "turns",
                                      "tool_calls", "tool_errors", "tools", "ours", "raw_http")}, "final": m["final"][:1500]})
with open(R / "graded.jsonl", "w") as f:
    for r in rows:
        f.write(json.dumps(r) + "\n")
print(len(rows), "graded;", sum(r["success"] for r in rows), "passed")
