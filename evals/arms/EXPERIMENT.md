# Experiment: CLI vs MCP vs codemode — how should an agent reach the web-search MCP?

**Status:** STOPPED by choice on 2026-12-19 after 378 graded runs of the planned 1,377, to save model quota.
The token result was already settled; more runs would only have narrowed an already near-equal success column.
`runall.sh` is resumable (finished cells are skipped) if anyone wants the rest of the grid later.
**Server under test:** the Oracle instance (`https://search.govindslife.duckdns.org/mcp`), as in the first pass.
**Where things are:** this file is the map; `RESULTS.md` is generated; the raw runs live in `state/eval-arms/`
(untracked; `state/` is blocked from the public repo by the pre-push hook).

## 1. The question

The web-search MCP exposes ~26 tools. An agent can reach them three ways:

- **MCP**: the tools are declared to the model as MCP tools; the model calls them directly.
- **CLI**: the model runs `ws <tool>` in a shell (`ws` is a wrapper around the same server).
- **Codemode**: the model writes a short JavaScript program that calls the tools; only the program's output
  reaches the model.

Which one should we recommend, and for which tasks? The user believes the CLI gives agents more capability;
this experiment is meant to settle it with numbers rather than opinion.

## 2. The three arms (exactly what each run does)

All three arms run inside **pi** with the same built-in tools (`read`, `write`, `bash`), the same
system prompt, the same model, the same task, and the same server. Only the route to the web tools differs.

| arm | how the web tools reach the model | context cost |
|---|---|---|
| `cli` | no MCP server at all; the model runs `ws` in bash. `ws help` is pasted into the system prompt | ~500 tokens (the `ws help` list) |
| `mcp` | every web tool declared directly as an MCP tool (`mcp__web_search__*`) | ~11.5k tokens of tool descriptions |
| `code` | pi's codemode: the model writes scripts that call the tools; nothing is declared up front | ~400 tokens |

Implementation: `evals/arms/arms.py` builds the pi command line for each arm; the `.pi/mcp.json` it writes in
the run's working directory sets the exposure (`direct` for `mcp`, `codemode` for `code`).

**The arms are not equally fair on every model.** Through the Antigravity bridge, Gemini reaches MCP tools only
through a generic `call_mcp_tool` bridge while its own `search_web` stays declared, so Gemini's MCP arm is not a
fair MCP test (it answered 12/12 tasks without ever touching our tools). Gemini therefore runs the `cli` and
`code` arms only, and is reported separately.

## 3. Models

| model | id | notes |
|---|---|---|
| GLM 5.3 Flash | `zai/glm-5.3-flash` | cheapest capable; the default |
| Claude Haiku 5.5 | `claude-bridge/claude-haiku-5-5` | via the Claude bridge; reports tokens mostly as cache reads |
| Kimi for Coding | `kimi-coding/kimi-for-coding` | |
| Gemini 4 Hydrogen | `antigravity/gemini-4-hydrogen` | via the Antigravity bridge; MCP arm excluded |
| MiniMax M3.1 Flash | `minimax/MiniMax-M3.1-Flash` | added in this pass; the fifth model |

## 4. The task sets (51 tasks)

`evals/arms/tasks.json` holds every task: `id`, `cat`, `set`, `prompt`, `check`.
**The full inventory, one row per task, is in `evals/arms/TASKS.md`** (generated from `tasks.json`, so it cannot
drift from what actually runs).

- **`base` (24 tasks)** — the first pass's tasks, drawn from real usage (a quick fact, reading one page,
  multi-source research, bulk lookups, a long document, browser steps, saving a file, jobs, prices, weather).
- **`hard` (15 tasks)** — added in the second pass: multi-page crawls, a 560 KB CSV, an exact arXiv count,
  20-package bulk lookups, multi-step browser work, files built from a paginated catalogue.
- **`disc` (12 tasks)** — added now, because the earlier sets saturated (~95% pass) and so could not separate
  the arms. These discriminate: a bot-walled page (IMDb: plain HTTP gets a 1,997-byte challenge stub, our
  pipeline gets the real page), a word count inside a PDF, the latest Python release, a GitHub release date and
  default branch, exact catalogue counts (1,000 books; 403 over £40; the priciest title), the total number of
  quotes, 20 PyPI versions, 10 GitHub star counts, one fact from two sources, and an RFC quotation.

Every task's ground truth was verified by hand before it went in (the counts above come from my own crawls of the
same sites), and the grader re-fetches the live facts that can change (PyPI versions, star counts) when it runs.

## 5. Grading (`evals/arms/grade.py`, `grade_checks.py`)

- **Mechanical checks** per task: required patterns, a number within a tolerance, a minimum number of links,
  live truths (PyPI versions and GitHub stars are fetched at grading time), files written in the work folder,
  and `corpus_has` — the evidence must appear in a tool result, so a guessed answer fails.
- **Open answers**: Claude Haiku grades against the rubric, told today's date and not to judge facts from memory;
  a majority of three votes when the first vote fails (one vote flip-flops on identical answers).
- **The grader's own bugs are fixed**: rubric-only tasks no longer fail automatically; an answer saying
  "couldn't retrieve the price" no longer passes; the judge no longer marks December 2026 events as invented.
- **Also recorded**: input/output/cache tokens, turns, tool calls, seconds, how many calls went to our tools
  (`ours`) versus raw `curl`/python in bash (`raw_http`), and the timeouts.

### Grader fixes made during this pass (all re-graded; every run is judged by the same rule)

| problem found | fix |
|---|---|
| Two rubrics asked the judge to confirm links "appear in the tool results", but the judge only sees the final answer, so correct answers failed | grounding is checked mechanically (`corpus_has`); rubrics judge content only |
| The `d_longdoc` rubric demanded "the value may be a date", which the prompt never asked for | rubric asks only for the quoted substance; the prompt is unchanged (all 21 runs used it) |
| `d_ghrelease` wanted `2026-05-14`; agents wrote "May 14, 2026" | either form accepted |
| `d_ghjson` expected MIT; `psf/requests` is Apache-2.0 (the agents were right) | either accepted, the truth is Apache-2.0 |
| PyPI truth was frozen on 15 Dec; packages released since (ruff 0.17.7 → 0.17.8), so live, correct answers failed | a version passes if it was the newest stable release at any moment between the run's start (minus a day) and grading, from PyPI's own upload times |
| The star check compared only the 6 repositories of an older task, not the 10 this task names, and used the anonymous GitHub API (60 calls/hour, spent by the agents) | the task's own list, through the authenticated `gh` CLI, cached 6 hours |
| MiniMax sends tool arguments as a JSON string; the parser crashed | strings are parsed |
| The judge's cache kept verdicts made under old rubrics | cleared for the changed tasks |

Lesson for whoever extends this: **grade a few runs of every new task before trusting a batch**. Four of the twelve
new tasks had a check that failed correct answers; all four were caught that way.

## 6. Statistics (`evals/arms/analyze2.py`)

- **Cells**: one (task, model, arm, rotation). Each cell is run **3 times** (repeats), so within-cell variance
  is measurable — the first pass ran every cell once, which is why its success column could not separate the arms.
- **Paired comparisons**: for each cell the arms' means are compared (McNemar for success, Wilcoxon for tokens
  and time), with bootstrap confidence intervals on the ratios.
- **Breakdowns**: by task type, by model, by task set.
- The **first pass** is kept separately (`state/eval-arms/results-legacy/`) because it ran before the server's
  listing-page and approval fixes; it is a replication of an older build, not a repeat of the same cell, and
  `analyze2.py` never merges the two into one cell.

## 7. What the first pass already showed (189 runs, 3 arms, 4 models)

| | CLI | MCP | Codemode |
|---|---|---|---|
| Success | 60/63 | 61/63 | 60/63 |
| Median context tokens | 13.7k | 44.3k | 19.5k |
| Median seconds | 40 | 25 | 31 |

Paired (51 cells, Gemini excluded): the CLI used **0.26×** MCP's context (95% CI 0.22–0.31, p < 0.001) and
**0.81×** codemode's (p = 0.02); MCP was about **1.25× faster** than the CLI (p = 0.02); success showed **no
separation** (at most 2 cells differed between any two arms). Two independent measurements support the token
result: our own server returns 6.1 KB (~1.5k tokens) per element read in 0.68 s, and the published comparison of
perception costs puts a viewport accessibility/DOM read at 229–1,516 tokens against 1,365–1,716 for a screenshot.

## 7b. Final result of this pass (378 runs; GLM, Haiku, Kimi, MiniMax; Gemini excluded)

| | CLI | MCP | Codemode |
|---|---|---|---|
| Success | **122/127 (96%)** | 121/126 (96%) | 115/125 (92%) |
| Median context tokens per task | **12,650** | 45,074 | 15,093 |
| Median output tokens | 513 | 518 | 685 |
| Median seconds | 26 | **22** | 24 |

Paired over 50 cells (same task and model, ~3 repeats each):
- **CLI vs MCP:** context **0.25×** (95% CI 0.22–0.29); success tied (2 cells vs 3, p = 1.0); MCP ~1.2× faster (p = 0.035).
- **CLI vs codemode:** context 0.71× (0.59–0.85); success 7 cells vs 3 (p = 0.34, not significant).
- **Codemode vs MCP:** context 0.36× (0.30–0.43); success 3 vs 7 (p = 0.34).

**Verdict:** for agents with a shell, use the CLI: the same success as MCP at a quarter of the tokens, a few
seconds slower. Codemode saves tokens too but succeeded least often and reached for raw curl most. Use MCP where
there is no shell (claude.ai/ChatGPT connectors, phone apps) or where a few seconds matter more than tokens.
The first pass (189 runs, older server build) gave the same picture: 0.26× context, success tied.

What would still be worth measuring, if ever: tasks hard enough that success drops below ~80% on some arm (only
then can success separate the arms), and Gemini with MCP through the `agy` CLI directly rather than the bridge.

## 8. How to run it

```sh
cd evals/arms
export WSM_TOKEN=$(security find-generic-password -s web-search-mcp-vps -w)   # the server's token
export ARMS_MCP_URL=https://search.govindslife.duckdns.org/mcp                # the server under test
./runall.sh                                     # the full grid; resumable (a finished cell is skipped)
python3 grade.py                                # grade every finished run
uv run --with scipy --with numpy python3 analyze2.py   # rebuild RESULTS.md
```

`runall.sh` takes the plan from `spec=` inside the script: `ROTATION:SET[:REPEATS]` items. Rotation 0 and 1 keep
the first pass's model round-robin so those runs stay comparable; rotation 2 is MiniMax on every task.
The grid is ordered so the discriminating tasks run first, then the hard set, then the base set: an interrupted
run still leaves complete cells.

## 9. Files

| path | what |
|---|---|
| `evals/arms/README.md` | how to run and grade, short version |
| `evals/arms/EXPERIMENT.md` | this file: the design, in full |
| `evals/arms/RESULTS.md` | generated results (tables, failures) |
| `evals/arms/tasks.json` | all 51 tasks with their checks |
| `evals/arms/TASKS.md` | the task inventory, generated: every task, its type, what it asks and how it is checked |
| `evals/arms/arms.py` | builds the pi command for each arm |
| `evals/arms/run.py`, `runall.sh` | the runner and the grid |
| `evals/arms/grade.py`, `grade_checks.py`, `grade_parse.py`, `grade_links.py` | the grader |
| `evals/arms/analyze2.py` | the statistics |
| `evals/arms/truth_*.py` | recompute the truths the hard and discriminating tasks depend on |
| `state/eval-arms/results/` | the raw runs (`*.events.jsonl` = pi's JSON event stream, `*.meta.json` = the run's record) |
| `state/eval-arms/results-legacy/` | the first pass (189 runs) and its `graded.jsonl` |
| `state/eval-arms/RESULTS-first-pass.md` | the first pass's tables, kept for comparison |
| `state/eval-arms/truth.json` | the fetched truths (PyPI versions, star counts) |

`state/` is never pushed to the public repo (the pre-push hook blocks it), so the raw runs stay on this machine.

## 10. Known limits of this experiment

1. **Success saturates on the base and hard sets** (~95%), so they cannot separate the arms on success; the
   `disc` set exists for that, and it is still small (12 tasks).
2. **Three repeats** give a usable but not large variance estimate; per-cell SD is reported so the reader can
   judge it.
3. **The server changes between passes**: the first pass ran before the listing-page fix, so a "replication"
   difference can be a server difference. That is why the passes are kept apart.
4. **Tokens are only comparable within a model**: the Claude bridge reports nearly everything as cache reads.
5. **The tasks run against the live web**: prices, star counts and the latest releases move. The grader re-fetches
   the moving facts, but a task can still fail for a reason outside the agent's control.
6. **Two workers' worth of machine**: the grid shares the Mac with the user's other work; the Oracle server does
   the fetching.
