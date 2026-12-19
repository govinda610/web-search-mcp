import csv
import time
import datetime
import glob
import json
import re
import subprocess
import urllib.request
from pathlib import Path

from arms import BASE

TRUTH = BASE / "truth.json"


def truth() -> dict:
    """Live answers for the version and star tasks, fetched once while the runs happen."""
    if TRUTH.exists():
        return json.loads(TRUTH.read_text())
    t = {"pypi": {}, "stars": {}}
    for p in ["requests", "numpy", "pandas", "httpx", "pydantic", "fastapi", "polars", "rich"]:
        t["pypi"][p] = json.load(urllib.request.urlopen(f"https://pypi.org/pypi/{p}/json", timeout=20))["info"]["version"]
    for r in ["pallets/flask", "psf/requests", "fastapi/fastapi", "pola-rs/polars", "Textualize/rich", "encode/httpx"]:
        t["stars"][r] = json.load(urllib.request.urlopen(f"https://api.github.com/repos/{r}", timeout=20))["stargazers_count"]
    TRUTH.write_text(json.dumps(t))
    return t


def pypi_version(pkg: str) -> str:
    """The latest version as first recorded in truth.json (kept for the older tasks' reports)."""
    t = truth()
    if pkg not in t["pypi"]:
        t["pypi"][pkg] = json.load(urllib.request.urlopen(f"https://pypi.org/pypi/{pkg}/json", timeout=20))["info"]["version"]
        TRUTH.write_text(json.dumps(t))
    return t["pypi"][pkg]


def _stable(version: str) -> bool:
    return not re.search(r"(a|b|rc|dev|alpha|beta|pre)\d*", version, re.IGNORECASE)


def pypi_history(pkg: str) -> list:
    """[(upload epoch, version)] of the package's stable, non-yanked releases, oldest first, cached in truth.json.
    Refreshed when older than 6 hours, so a release made during the grid is seen."""
    t = truth()
    hist = t.setdefault("pypi_hist", {})
    cached = hist.get(pkg)
    if cached and time.time() - cached["fetched"] < 6 * 3600:
        return cached["releases"]
    data = json.load(urllib.request.urlopen(f"https://pypi.org/pypi/{pkg}/json", timeout=30))
    releases = []
    for version, files in data.get("releases", {}).items():
        files = [f for f in files if not f.get("yanked")]
        if files and _stable(version):
            first = min(datetime.datetime.fromisoformat(f["upload_time_iso_8601"].replace("Z", "+00:00")).timestamp()
                        for f in files)
            releases.append((first, version))
    releases.sort()
    hist[pkg] = {"fetched": time.time(), "releases": releases}
    TRUTH.write_text(json.dumps(t))
    return releases


def pypi_acceptable(pkg: str, since: float) -> set:
    """Every version that was the newest stable release at some moment between `since` (the run's start, minus a
    day for index lag) and now. The live answer an agent gives during a run is in this set; a frozen truth isn't."""
    releases = pypi_history(pkg)
    if not releases:
        return set()
    start = since - 86400
    before = [v for when, v in releases if when <= start]
    during = [v for when, v in releases if when > start]
    return set(before[-1:] + during)


def gh_stars(repo: str) -> int:
    """A repository's star count, cached in truth.json for 6 hours. Uses the GitHub CLI's login when there is one
    (the anonymous API allows 60 calls an hour and the agents spend that), else the anonymous API. 0 = unknown."""
    t = truth()
    cache = t.setdefault("stars_live", {})
    hit = cache.get(repo)
    if hit and time.time() - hit["fetched"] < 6 * 3600:
        return hit["stars"]
    stars = 0
    try:
        out = subprocess.run(["gh", "api", f"repos/{repo}", "--jq", ".stargazers_count"], capture_output=True,
                             text=True, timeout=30, check=False)
        stars = int(out.stdout.strip()) if out.returncode == 0 and out.stdout.strip().isdigit() else 0
    except (OSError, subprocess.SubprocessError, ValueError):
        stars = 0
    if not stars:
        try:
            stars = json.load(urllib.request.urlopen(f"https://api.github.com/repos/{repo}", timeout=20))["stargazers_count"]
        except Exception:  # noqa: BLE001 - rate limited or down: unknown
            return t.get("stars", {}).get(repo, 0)
    cache[repo] = {"fetched": time.time(), "stars": stars}
    TRUTH.write_text(json.dumps(t))
    return stars


def _num(s: str) -> float:
    s = s.lower().replace(",", "")
    return float(s[:-1]) * 1000 if s.endswith("k") else float(s)


def lines_for(final: str, key: str) -> str:
    return "\n".join(l for l in final.splitlines() if key.lower() in l.lower())


def check(task: dict, m: dict, links: dict, workdir: str) -> dict:
    c, final, out = task["check"], m["final"], {}
    if "all" in c:
        out["all"] = all(re.search(p, final, re.IGNORECASE) for p in c["all"])
    if "any" in c:
        out["any"] = any(re.search(p, final, re.IGNORECASE) for p in c["any"])
    if "min_links" in c:
        out["min_links"] = links["links"] >= c["min_links"]
    if "none" in c:  # an answer that says it failed
        out["none"] = not any(re.search(p, final, re.IGNORECASE) for p in c["none"])
    if "corpus_has" in c:  # proof the page was actually read, not guessed
        out["corpus_has"] = all(re.search(p, m["corpus"]) for p in c["corpus_has"])
    if "pypi" in c:
        since = m.get("started") or time.time()
        ok, known = 0, 0
        for pkg in c["pypi"]:
            try:
                good = pypi_acceptable(pkg, since)
            except Exception:  # noqa: BLE001 - PyPI unreachable: the item is skipped, not failed
                continue
            if not good:
                continue
            known += 1
            ok += any(re.search(rf"(?<![\d.]){re.escape(v)}(?![\d.])", lines_for(final, pkg)) for v in good)
        out["pypi"] = bool(known) and ok >= known - 1
        out["pypi_frac"] = round(ok / known, 2) if known else 0
    if "gh_stars" in c:
        ok, known = 0, 0
        for repo in c["gh_stars"]:
            stars = gh_stars(repo)
            if not stars:
                continue
            known += 1
            nums = [_num(x) for x in re.findall(r"\b\d[\d,]*\.?\d*k?\b", lines_for(final, repo.split("/")[1]), re.IGNORECASE)]
            ok += any(abs(n - stars) <= 0.03 * stars for n in nums)
        out["gh_stars"] = bool(known) and ok >= known - 1
        out["gh_frac"] = round(ok / known, 2) if known else 0
    if "arxiv_ids" in c:
        ids = set(re.findall(r"\b(26\d{2}\.\d{4,5})\b", final))
        grounded = {i for i in ids if i in m["corpus"]}
        out["arxiv_ids"] = len(grounded) >= c["arxiv_ids"]; out["arxiv_grounded"] = len(grounded)
    if "count" in c:
        v, tol = c["count"]["value"], c["count"]["tol"]
        out["count"] = any(abs(float(x.replace(",", "")) - v) <= tol * v for x in re.findall(r"\b\d[\d,]{1,6}\b", final))
    if "file_csv" in c:
        out["file_csv"] = _csv_ok(Path(workdir) / c["file_csv"]["name"], c["file_csv"]["years"])
    if "file_lines" in c:
        f = Path(workdir) / c["file_lines"]["name"]
        lines = [l.strip() for l in f.read_text(errors="replace").splitlines() if l.strip()] if f.exists() else []
        grounded = sum(l[:60].lower() in m["corpus"].lower() for l in lines)
        out["file_lines"] = len(lines) >= c["file_lines"]["min"] and grounded >= c["file_lines"]["grounded"] * len(lines)
    if "file_rows" in c:
        f = Path(workdir) / c["file_rows"]["name"]
        rows = [r for r in csv.reader(f.read_text(errors="replace").splitlines()[1:]) if len(r) >= 2] if f.exists() else []
        priced = [r for r in rows if re.search(r"\d+\.\d{2}", r[-1])]
        out["file_rows"] = c["file_rows"]["min"] <= len(priced) <= c["file_rows"]["max"]
    if "file_glob" in c:
        files = [Path(f) for f in glob.glob(str(Path(workdir) / c["file_glob"]["glob"]))]
        out["file_glob"] = any(f.stat().st_size >= c["file_glob"]["min_bytes"] for f in files)
    return out


def _csv_ok(path: Path, years: dict) -> bool:
    if not path.exists():
        return False
    rows = {r[0].strip().lower(): r[1].strip() for r in csv.reader(path.read_text().splitlines()[1:]) if len(r) >= 2}
    return all(any(str(y) in rows.get(lang, "") for y in ys) for lang, ys in years.items())


def judge(task: dict, final: str) -> bool:
    """Majority of up to three votes: one vote is noisy (the same answer passed and failed on two asks)."""
    votes = [_vote(task, final)]
    if not votes[0]:
        votes += [_vote(task, final), _vote(task, final)]
    return sum(votes) * 2 > len(votes)


def _vote(task: dict, final: str) -> bool:
    """Haiku grades open answers against the rubric. It is told today's date and not to judge facts from memory
    (grounding is checked separately: links and numbers against the tool results)."""
    prompt = (f"Today is 2026-12-15. Grade an AI assistant's answer against a rubric. Do NOT use your own knowledge to "
              f"decide whether facts are true or whether events/products exist: they may be newer than your training. "
              f"Judge only whether the answer does what the rubric asks (complete, specific, with sources).\n"
              f"Task: {task['prompt']}\nRubric: {task['check']['judge']}\nAnswer:\n{final[:6000]}\n\n"
              "Reply with exactly PASS or FAIL on the first line, then one short reason.")
    p = subprocess.run(["pi", "-ne", "-e", str(Path.home() / ".pi/agent/npm/node_modules/pi-claude-bridge"), "--no-skills",
                        "--no-context-files", "--no-session", "--no-mcp", "-nt", "-p",
                        "--model", "claude-bridge/claude-haiku-5-5", "--thinking", "low", prompt],
                       capture_output=True, text=True, timeout=180, check=False)
    return p.stdout.strip().upper().startswith("PASS")
