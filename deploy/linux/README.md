# Running web-search-mcp on a Linux server

Everything that works on the Mac works here: search, fetching through every stage (Camoufox, the agent
Chrome, a browser window on a virtual display), the `browser` tool, logged-in sites, Z-Library, Telegram,
OCR, downloads, transcripts, alerts, the search page and the Agent tab. Tested on Ubuntu 24.04 (arm64,
the Oracle A1 shape) and meant for any Debian/Ubuntu, x86_64 or arm64.

| On a Mac | On Linux |
|---|---|
| launchd job | systemd: `web-search-mcp`, `wsm-chrome`, `wsm-xvfb`, `web-search-update.timer` |
| Google Chrome, a window you can see | Playwright's Chromium (also on arm64) in a window on a virtual display `:99` (`wsm-xvfb`); watch it or log in through `wsm-vnc` |
| Camoufox's visible window for DataDome sites | the same window on the virtual display (`FETCH_VISIBLE_BROWSER=1`, needs xvfb) |
| Allow/Deny dialog for consequential browser actions and Gmail reads | an Allow/Deny card on the search page (`APPROVALS=web`), announced over Telegram when set up |
| Notification Center | Telegram messages from your bot (`TELEGRAM_BOT_TOKEN`, `TELEGRAM_NOTIFY_CHAT_ID`) |
| Apple Vision OCR | Tesseract (English and Hindi) |
| LLM keys from pi (macOS Keychain) | `LLM_ZAI_API_KEY`, `LLM_QWEN_API_KEY`, `LLM_MINIMAX_API_KEY` in `.env` |
| reachable only from the Mac | reachable through nginx with HTTPS, every request needing `MCP_AUTH_TOKEN` |

## 1. Install (on the server)

```bash
git clone https://github.com/govinda610/web-search-mcp && cd web-search-mcp
deploy/linux/install.sh            # --no-docker if SearXNG runs elsewhere; --with-whisper builds whisper.cpp
```

It installs the system packages (Xvfb, x11vnc, Tesseract, aria2, ffmpeg, Node, Tor, fonts), uv and the
Python environment, Playwright's Chromium and Camoufox, starts SearXNG in Docker on 127.0.0.1:8888, and
installs and starts the systemd units. It is safe to run again. It copies no secrets.

Sizes: about 1.2 GB on disk; the idle server uses about 80 MB of memory, Chromium 300 to 600 MB, a
Camoufox fetch 300 MB while it runs, SearXNG about 400 MB. A 1 GB machine is too small; 2 GB works with
swap; the 12 GB Oracle A1 box is comfortable.

## 2. Bring the secrets over (from the Mac, never through git)

```bash
# on the Mac, in the repo
uv run setup_cli.py export-env /tmp/wsm/server.env        # .env for the server: LLM keys resolved, auth token added
uv run setup_cli.py export-cookies /tmp/wsm/cookies.json --sites z-library,annas-archive,reddit.com  # only these logins
scp /tmp/wsm/server.env SERVER:web-search-mcp/.env
scp /tmp/wsm/cookies.json SERVER:/tmp/cookies.json
scp state/browser-cookies.json SERVER:web-search-mcp/state/                         # Camoufox's solved checks
rm -r /tmp/wsm

# on the server
chmod 600 .env state/telegram.* state/browser-cookies.json
sudo systemctl restart wsm-chrome web-search-mcp
uv run setup_cli.py import-cookies /tmp/cookies.json && rm /tmp/cookies.json
uv run setup_cli.py telegram-login                         # Telegram, if used: its own login (phone + code)
uv run setup_cli.py status                                 # what is ready, what still needs something
```

Telegram gets a login of its own on the server rather than a copy of `state/telegram.session`: the same
session used from two places at once can be revoked by Telegram (AUTH_KEY_DUPLICATED), logging the Mac out too.
`export-env` already carries `TELEGRAM_API_ID` and `TELEGRAM_API_HASH`.

Copy only the logins the server needs (`--sites`, comma-separated). The `z-library` site name, with no dot, matches every mirror. Leave out
your Google account, cloud consoles (a server holding the console of its own cloud account can take it over),
AI and API dashboards that can mint keys, and shops with saved cards.

Why cookies and not the Chrome profile folder: Chrome on a Mac encrypts its cookies with the macOS Keychain,
so a copied profile opens logged out everywhere. Sites that keep the login in localStorage instead of cookies
(Discord, a few others) need one login on the server: see step 4.

Review `.env` on the server once: `export-env` writes the home folder as `~`, drops Mac-only paths, adds
`MCP_TRANSPORT=http`, `CHROME_CDP_URL=http://127.0.0.1:9333`, `CHROME_PROFILE_DIR` and a fresh
`MCP_AUTH_TOKEN` (kept if `.env` had one). Add `TELEGRAM_NOTIFY_CHAT_ID` (your Telegram user id; send your bot
`/start` once) and `PUBLIC_URL` (e.g. `https://search.example.org`) to get approvals and alerts on Telegram.

## 3. Reach it from other machines

The server listens on 127.0.0.1:8765 only. Put nginx with HTTPS in front of it:

```nginx
server {
    server_name search.example.org;                 # certbot adds the TLS lines
    location / {
        proxy_pass http://127.0.0.1:8765;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_buffering off;                        # MCP streams
        proxy_read_timeout 1h;                      # long tools (deep_research, agent runs)
    }
}
```

With `MCP_AUTH_TOKEN` set, every request needs it:

- MCP clients: header `Authorization: Bearer <token>` with URL `https://search.example.org/mcp` (or `/mcp/small`).
- `ws` from another machine: `MCP_URL=https://search.example.org/mcp MCP_AUTH_TOKEN=<token> ws search "..."`.
- The search page: open `https://search.example.org/?token=<token>` once; a cookie keeps you signed in.

## 4. Log in to sites on the server, or solve a captcha

```bash
mkdir -p ~/.vnc && x11vnc -storepasswd ~/.vnc/passwd   # once: a VNC password
sudo systemctl start wsm-vnc                          # VNC on the server's 127.0.0.1:5900
ssh -L 5900:127.0.0.1:5900 SERVER                     # on the Mac; then open vnc://localhost:5900
uv run setup_cli.py open-chrome linkedin              # on the server: the login page opens in that window
```

Log in in the VNC window, then `sudo systemctl stop wsm-vnc`. The same window shows a visible Camoufox
fetch waiting on an "I'm not a robot" box.

## 5. Day to day

- Restart without cutting off work: `deploy/restart.sh` (waits for agent runs and downloads; `--now` forces).
- Logs: `~/.local/state/web-search-mcp/server.log` (and `update.log`), Chrome in `state/chrome.log`.
- Daily refresh at 04:30: `web-search-update.timer` (SearXNG image, yt-dlp, capability check).
- Health: `uv run setup_cli.py doctor`; alerts in the search page and `watch(action="new")`.

## Settings that matter on a server

| Variable | Default | |
|---|---|---|
| `MCP_AUTH_TOKEN` | unset | required once the server is reachable from other machines |
| `PUBLIC_URL` | unset | the address in Telegram approval messages |
| `APPROVALS` | `web` on Linux, `dialog` on a Mac | where consequential browser actions are approved |
| `APPROVAL_TIMEOUT` | 180 s (web), 90 s (dialog) | then the action is denied |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_NOTIFY_CHAT_ID` | unset | alerts and approval notices as Telegram messages |
| `LLM_ZAI_API_KEY`, `LLM_QWEN_API_KEY`, `LLM_MINIMAX_API_KEY` | unset | answer/extract/deep_research models; `LLM_<NAME>_BASE_URL`, `LLM_<NAME>_MODEL` override |
| `CHROME_BIN` | Chrome/Chromium on PATH, else Playwright's | the agent Chrome's binary |
| `CHROME_HEADLESS` | `auto` (window on a virtual display) | `1` forces headless (sites spot it more often) |
| `VIRTUAL_DISPLAY` | `:99` | the display the server starts when there is none |
| `AGENT_SHELL` | unset | `ws`: the Agent tab's shell runs only `ws` commands, whatever the panel asks (a prompt-injected page can't read files) |
| `DOWNLOAD_TORRENTS` | `1` | `0` on a cloud server: a torrent shows the server's address to the whole swarm |
| `BOOKS_PUSH_TARGET`, `BOOKS_PUSH_KEY`, `BOOKS_PUSH_KNOWN_HOSTS` | unset | send finished ebooks to `user@host:` (e.g. a Calibre inbox, with an `rrsync -wo` key there) and remove them here; `wsm-books-push.timer` |
| `OCR_ENGINE`, `OCR_LANGS` | `tesseract`, `eng+hin` | Tesseract languages (`apt install tesseract-ocr-<lang>`) |

## Small servers (1-2 GB, shared with other sites)

`install-lean.sh` sets up a server without browsers or SearXNG, for a box that already runs other things. You get
search, fetching through curl_cffi and the paid stages (Firecrawl, Jina, Exa), news, papers, knowledge,
live data, social and forum sources that need no login, OCR (Tesseract), alerts and the Agent tab. The `browser` tool,
logged-in sites, Z-Library and downloads stay on the machine with the agent Chrome. On a lean server they fail
with a message that says so.

```bash
# on the server, as a user with sudo; the repo is cloned into DIR/app
curl -fsSLO https://raw.githubusercontent.com/govinda610/web-search-mcp/master/deploy/linux/install-lean.sh
bash install-lean.sh [--user websearch] [--dir /srv/web-search-mcp] [--port 8765] \
                     [--searxng-tunnel sxtunnel@SEARXNG_HOST [--tunnel-port 8888]]
```

- **User and sandbox:** a system user without a login shell or sudo runs the service. The one exception is a
  sudo rule for `systemctl restart web-search-mcp`. systemd confines the service: it can't write outside DIR,
  `/home` is hidden, it can't gain privileges, and memory is capped (`MEMHIGH`=600M soft, `MEMMAX`=900M hard).
  The Agent tab's shell runs inside that sandbox too.
- **SearXNG elsewhere:** `--searxng-tunnel` creates an SSH key and a `wsm-searxng-tunnel` unit that forwards
  127.0.0.1:8888 to the remote SearXNG's 127.0.0.1:8080, so SearXNG never listens publicly. On the SearXNG
  host, add the printed line to `authorized_keys` of a user with no shell. The key can then open that single
  forward and nothing else (`restrict,port-forwarding,permitopen="127.0.0.1:8080"`). Check the host key
  fingerprints it prints against a copy you trust. SearXNG needs `json` in `search.formats`.
- **`.env`:** write it on the Mac with only the keys the server needs, copy it with scp to `DIR/app/.env`
  (mode 600, owned by the service user), then start the service. Settings for a small server:

| Variable | Lean value | |
|---|---|---|
| `SEARXNG_URL` | `http://127.0.0.1:8888` | the tunnel |
| `MCP_AUTH_TOKEN`, `PUBLIC_URL` | a long random token; `https://search.example.org` | the server refuses to start with `PUBLIC_URL` set but no token |
| `DOWNLOADS` | `0` | files would land on the server |
| `MCP_PERSONAL` | `0` | your accounts stay on your machine |
| `FETCH_VISIBLE_BROWSER`, `SOLVER`, `TOR_PROXY` | `0`, `0`, empty | no browsers, no Tor |
| `TOOLSEARCH_EMBED` | `0` | tool search with BM25 only (saves 67 MB) |
| `RERANK` / `RERANK_IDLE_SECONDS` | `1` / `120` | the reranker worker (~250 MB) exits sooner; `RERANK=0` drops it |
| `UPDATE_CAPABILITY` | `0` | the daily update skips the full capability run |

Then add an nginx vhost of its own with a certbot certificate, as in step 3. Measured on a 1 GB Lightsail box
(x86_64, Ubuntu 22.04): the server uses about 100 MB idle and peaks near 400 MB while the reranker is loaded.
The install takes 0.9 GB of disk.

## Checking Linux parity after a change

`deploy/linux/parity-test/run.sh` builds a fresh Ubuntu 24.04 container set up only by `install.sh` and runs
the platform checks (the agent Chrome on a virtual display, Camoufox headless and in a window, the access
token, `ws`) and the test suite there. Give it a folder holding an `export-env` file (`server.env`) and an
`export-cookies` file (`cookies.json`) to test real keys and logins too. Last run (2026-12-07, arm64): every
check passed, and the test suite passed in full once Tor was running.
