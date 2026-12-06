#!/bin/bash
# Runs inside the parity-test container (see run.sh). Optional: an `export-env` file and an `export-cookies`
# file mounted at /mig (server.env, cookies.json) test real keys and logins too.
set -u
cd ~/web-search-mcp
[ -f /mig/server.env ] && cp /mig/server.env .env && chmod 600 .env
sed -i -e 's#^SEARXNG_URL=.*#SEARXNG_URL=http://host.docker.internal:8888#' \
       -e 's#^CHROME_PROFILE_DIR=.*#CHROME_PROFILE_DIR=~/.web-search-chrome#' \
       -e '/^MCP_AUTH_TOKEN=/d' -e '/^MCP_TRANSPORT=/d' .env
mkdir -p state ~/.local/state/web-search-mcp

echo "== platform"
uv run python -W ignore -c "
from dotenv import load_dotenv; load_dotenv('.env')
import hostenv, ocr, llm
print(hostenv.PLATFORM, '| sandbox:', hostenv.sandbox_possible(), '| ocr:', ocr.ENGINE, '| chrome:', hostenv.chrome_binary(), '| llm:', [p[0] for p in llm._providers()],
      '| tesseract langs:', __import__('subprocess').run(['tesseract','--list-langs'],capture_output=True,text=True).stdout.split()[-3:])"

echo "== agent Chrome started by the server code (Xvfb display, Playwright Chromium), logins imported"
[ -f /mig/cookies.json ] && uv run setup_cli.py import-cookies /mig/cookies.json
uv run python -W ignore - <<'PY'
import asyncio, os
from dotenv import load_dotenv; load_dotenv(".env")
import chrome, hostenv
async def main():
    url, html, text = await chrome.render("https://github.com/settings/profile", timeout=40, settle=2)
    print("github settings page:", url, "| logged in:", "Public profile" in text and "/login" not in url)
    print("display:", os.environ.get("DISPLAY"), hostenv.display(), "| headless flag:", "--headless" in open("/proc/" + os.popen("pgrep -f remote-debugging-port=9333 | head -1").read().strip() + "/cmdline").read())
asyncio.run(main())
PY
tail -3 state/chrome.log

echo "== camoufox headless and in a virtual window"
uv run python -W ignore - <<'PY'
import asyncio
from dotenv import load_dotenv; load_dotenv(".env")
import fetch
async def main():
    for name, fn in (("camoufox", fetch._camoufox), ("camoufox_visible (virtual display)", fetch._camoufox_visible)):
        status, ctype, body = await fn("https://example.com/", 30)
        print(name, status, b"Example Domain" in body)
asyncio.run(main())
PY

echo "== HTTP server with MCP_AUTH_TOKEN"
T=$(openssl rand -hex 12)   # a throwaway token for this check
MCP_TRANSPORT=http MCP_PORT=8766 MCP_AUTH_TOKEN="$T" nohup .venv/bin/python server.py > /tmp/auth-server.log 2>&1 &
for i in $(seq 1 60); do curl -s -o /dev/null http://127.0.0.1:8766/ -H "Authorization: Bearer $T" && break; sleep 1; done
echo "no token: $(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8766/)"
echo "bearer:   $(curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $T" http://127.0.0.1:8766/)"
echo "?token=:  $(curl -s -o /dev/null -w '%{http_code} %{redirect_url}' "http://127.0.0.1:8766/?tab=agent&token=$T") $(curl -s -D - -o /dev/null "http://127.0.0.1:8766/?token=$T" | grep -i '^set-cookie' | cut -c1-60)"
echo "ui api, cookie + header, non-local host name: $(curl -s -o /dev/null -w '%{http_code}' -H 'Host: search.example.org' -H "Cookie: wsm_auth=$T" -H 'x-requested-with: web-search-ui' http://127.0.0.1:8766/ui/api/busy)"
echo "ws with the token: $(MCP_URL=http://127.0.0.1:8766/mcp MCP_AUTH_TOKEN="$T" ./ws search 'linux kernel' -n 1 2>&1 | head -1)"
echo "ws without:        $(MCP_URL=http://127.0.0.1:8766/mcp ./ws search 'linux kernel' -n 1 2>&1 | head -1)"
kill %1

echo "== shared server for the test suite (Tor started by hand: no systemd in a container)"
(sudo -u debian-tor tor --RunAsDaemon 1 || tor --RunAsDaemon 1) >/dev/null 2>&1
MCP_TRANSPORT=http nohup .venv/bin/python server.py > /tmp/server.log 2>&1 &
for i in $(seq 1 60); do curl -s -o /dev/null http://127.0.0.1:8765/ && break; sleep 1; done
uv run test_stack.py ${TESTS:-unit_tests telegram_files_tests ocr_tests fetch_tests browser_tests download_tests agent_tests transport_stdio transport_http toolsearch_tests accounts_tests alerts_tests media_quality_tests} 2>&1 \
  | grep -E "  FAIL|PASSED|crashed"
