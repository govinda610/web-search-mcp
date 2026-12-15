# CLI vs MCP vs codemode

Measures how an agent does the same tasks when the web tools reach it three ways, all inside pi, with the same
model, the same built-in tools (read, write, bash) and the same server:

| arm | how the tools reach the model |
|---|---|
| `cli` | the `ws` command in bash, its `ws help` in the system prompt, no MCP server |
| `mcp` | every web tool declared directly as an MCP tool |
| `code` | pi's codemode: the model writes scripts that call the tools; nothing declared up front |

Each (task, model) block runs all three arms back to back in a random order, so arms are compared on the same task,
model and moment of the live web. Other MCP servers, skills, prompt templates and context files are off.

## Run

```sh
export WSM_TOKEN=...                     # the server's MCP_AUTH_TOKEN
export ARMS_MCP_URL=https://host/mcp     # default http://127.0.0.1:8765/mcp
evals/arms/go.sh 0:base                  # tasks.json "base" set, models rotated by replicate 0
evals/arms/go.sh 1:base 0:hard           # base again with every task on another model, plus the hard set
python3 evals/arms/grade.py              # one row per run: state/eval-arms/results/graded.jsonl
uv run --with scipy --with numpy evals/arms/analyze.py   # NO_GEMINI=1 leaves Gemini out
```

Results, work folders and the fetched truths live in `state/eval-arms` (`ARMS_DIR`). Two workers run at a time.

## Grading

- Mechanical checks per task (`tasks.json` `check`): patterns in the answer, a number within a tolerance, links,
  live truths (PyPI versions, GitHub stars, fetched once into `truth.json`), files written in the work folder, and
  `corpus_has` (the evidence appears in a tool result, so the answer wasn't guessed).
- Open answers: Claude Haiku grades against the rubric, told today's date and not to judge facts from memory;
  majority of three when the first vote fails (one vote flip-flops).
- `truth_toscrape.py` and `truth_apis.py` recompute the hard set's answers; update `tasks.json` if they moved.

## Reading the numbers

- Compare tokens within a model: providers report them differently (Claude bridge: nearly all as cache reads).
- `ours` counts calls of our tools (MCP tool, `ws`, `tools.mcp__web_search`); `raw_http` counts curl/requests in bash.
- Gemini through the Antigravity bridge (pi-agy-provider): its `mcp` arm is not a fair MCP test. The bridge declares
  only a fixed list of core pi tools by name (read, bash, write, codemode...); other MCP tools sit behind a generic
  `call_mcp_tool` it must discover, while agy's own `search_web`/`read_url_content` stay declared. It never called our
  tools in that arm. Its `cli` and `code` arms are fair (bash and codemode are named). `NO_GEMINI=1` leaves it out;
  testing Gemini with MCP properly needs the agy CLI on its own, with the server in ~/.gemini/config/mcp_config.json.
