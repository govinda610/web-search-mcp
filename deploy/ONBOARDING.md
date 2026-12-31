# For your agent: set up and use "ws" (a shared web-search server)

You are setting up web access for this computer's owner (called "the person" below). They have their **own profile** on a web-search server: their own browser with their own site logins, their own Google access, browsing history, watches, files and approvals. Nothing is shared with any other person's accounts. Do the steps in order, say what you're doing, and stop at the steps marked **[person]**: only they type passwords or approve anything. Never do a [person] step for them.

## Step 1: install (you can run this)

Needs only python3 (3.7 or newer). If `ws` or this server was set up here before, these steps replace it: also remove any older token for this server from agent MCP settings and shell files, since it may belong to someone else's profile. On macOS or Linux, run:

```sh
mkdir -p ~/.local/bin ~/.config/ws
curl -fsSL https://raw.githubusercontent.com/govinda610/web-search-mcp/master/ws -o ~/.local/bin/ws
chmod +x ~/.local/bin/ws
umask 077
cat > ~/.config/ws/env <<'CONF'
MCP_URL=__SERVER__/mcp
__TOKEN_LINE__
WS_SESSION=laptop
CONF
~/.local/bin/ws search "python 3.14 release date" -n 2
```

It works if the last line prints search results. If plain `ws` is "command not found", add `export PATH="$HOME/.local/bin:$PATH"` to ~/.zshrc (or ~/.bashrc), or call `~/.local/bin/ws`. On Windows: save the file as `ws`, put the same three lines in `%USERPROFILE%\.config\ws\env`, and run it as `python ws ...`.

Then run `ws --help` and read it: it lists every command.

## Step 2: their sign-in page **[person]**

Give them this link to open in their normal browser, and suggest they bookmark it:
__SERVER__/signin?token=__TOKEN__

It shows **their own browser on the server**. They type a site in the top box and press Open, click in the picture to click there, and type after clicking a field (or use the Type box). Opening it once also signs that browser in to the rest of the server (their approvals page in Step 7); after that the link works without the `?token=...` part.

## Step 3: their sites **[person]**

Ask which sites they want their agents to use, then have them sign in to each on the sign-in page, one at a time: for example **linkedin.com/login, naukri.com/nlogin/login, indeed.com, glassdoor.co.in, wellfound.com**, plus any others (reddit.com, x.com, amazon.in, github.com...). They complete any OTP or 2FA there too. Logins stay saved, so they only do this once per site.

Checking: `ws setup '{"action":"status","group":"logins"}'` covers LinkedIn, Naukri, Indeed, Google, YouTube, GitHub, Reddit, X, Instagram, Facebook, Amazon, Flipkart, Discord and Hugging Face. Re-check one with `ws setup '{"action":"test","source":"chrome:linkedin"}'` (or chrome:naukri, chrome:indeed...). For any other site, open a page that needs the login and read it: `ws browse open URL`, then `ws browse read`, then `ws browse close`.

## Step 4: their Chrome history and bookmarks (you can run this)

```sh
ws history push            # the last 365 days (--days N for another span); Chrome, Brave, Edge, Chromium
```

It sends a slim copy (addresses, titles, visit counts) of this computer's browser history and bookmarks to their profile only. Run it again whenever they want it fresh: daily if they like (a cron job or launchd agent running `ws history push` works). Their agents then search it with `ws personal '{"source":"chrome_history","query":"..."}'` and `ws personal '{"source":"bookmarks","query":"..."}'`.

## Step 5: Gmail, Calendar and Drive (read-only), about 10 minutes **[person]** with your help

1. Run: `ws setup '{"action":"connect","source":"google_account"}'`. The first time, it returns a Google Cloud link and the steps. Guide them through it in their own browser, signed in to **their** Google account: accept the defaults (Desktop app, with "Use this client for an AI-powered agent" ticked), create the client, and if it shows "External" or "Testing", add their own Gmail address under Audience > Test users. Then download the client JSON.
2. Send it to the server: `ws files put ~/Downloads/client_secret_XXXX.json` (use the real file name).
3. Run the connect command from point 1 again. After about 30 seconds it puts Google's consent page in their server browser. They open their sign-in page, sign in with their Google account, tick every box (read-only Gmail, Calendar, Drive) and allow it.
   - If Google says the browser "may not be secure": they open the "Link:" from the connect reply in their normal browser instead and approve there. That browser then fails to load a page starting with `http://127.0.0.1:` (expected); they copy that whole address into the sign-in page's top box and press Open.
4. Check: `ws setup '{"action":"test","source":"google_account"}'` should say ready. Then, for example: `ws personal '{"source":"gmail","query":"newer_than:7d"}'`, `ws personal '{"source":"calendar"}'`, `ws personal '{"source":"drive","query":"resume"}'`.

Access is read-only: nothing can send, delete or change their mail or files. Mail from unknown senders may ask them to Allow it once, on their approvals page (Step 7).

## Step 6: daily use (run through your shell tool)

```
ws --help | ws tools | ws help TOOL | ws find "what you need"
ws search "query" -n 5   |  ws fetch URL -q "topic"   |  ws news "topic" --days week
ws jobs "data analyst" --in Bangalore --days 1 --sources linkedin,naukri,indeed   # their signed-in boards
ws jobs "data analyst" --in Bangalore --sources india          # every Indian board (also: remote, startups, freelance)
ws jobs --url JOB_LINK --follow       # one job in full, plus the company's own posting
ws jobs "ROLE" --company NAME --salary | --interviews
ws reviews employer "Company"         # what employees say
ws browse open URL | state | click N | type N "text" | read | close     # their own browser (ws help browse)
ws browse upload N ./resume.pdf       # attaches a file from this computer to a form field
ws api learn URL --want "TEXT ON THE PAGE"   # a site needed again and again: find the API behind its page once, call it from then on (ws help api)
ws files | ws files get NAME | ws files put PATH
ws personal '{"source":"gmail","query":"from:naukri newer_than:3d"}'
ws watch '{"action":"add","kind":"jobs","query":"data analyst, Bangalore, linkedin naukri"}'   # alerts for new jobs
ws TOOL '{"arg": "value"}'            # any tool with JSON arguments
```

Long output is saved to a file on this computer; the last line says where (read it with grep or sed). If a site asks them to sign in or pass a check, send them to the sign-in page, then carry on.

## Step 7: their approvals **[person]**

Consequential steps (submitting a form, applying, sending, paying, uploading a file) pause and wait for them. They allow or deny them at __SERVER__/?tab=agent (in the browser where they opened the Step 2 link). Then run the same command again. With no answer, the step doesn't happen and you get "NOT DONE". **Never apply, send or submit anything without them saying so in this chat first.**

## Notes

- If an agent can't use a shell, MCP works too: Streamable HTTP `__SERVER__/mcp` with the header `Authorization: Bearer __TOKEN__`. The CLI is preferred because it uses about a quarter of the context.
- WhatsApp and Telegram can't be connected on this profile; everything else above can.
- Searches share the server's monthly quotas: no huge loops.
- The token is the password to their profile: keep it private, and don't paste it into websites or other chats.
