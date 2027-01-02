# web-search-mcp

**Web access for AI agents, on your own machine:** search, page and PDF reading, papers, news, jobs, prices, reviews,
social posts and a real browser, as one MCP server, a command line (`ws`) and a search page.

Any MCP-capable coding agent (pi, Claude Code, Cursor, Codex CLI) can use it. Runs fully locally: self-hosted SearXNG for search, local
extraction for pages and PDFs, a stealth browser for bot-protected sites, and a Chrome of your
own (logged in once) for sites that need an account. Cloud search APIs are optional fallbacks,
used only when local search fails, and every one is quota-tracked.

## Quick start

Needs [uv](https://docs.astral.sh/uv/) (it installs Python if you don't have it) and Docker, which runs your own SearXNG search
engine. No API keys.

```bash
git clone https://github.com/govinda610/web-search-mcp && cd web-search-mcp
uv sync
cp .env.example .env
sed "s/GENERATE_ME_openssl_rand_hex_16/$(openssl rand -hex 16)/" deploy/searxng/settings.yml.example > deploy/searxng/settings.yml
docker compose -f deploy/docker-compose.yml up -d searxng
MCP_TRANSPORT=http uv run server.py        # leave it running: http://127.0.0.1:8765
```

In a second terminal, in the same folder:

```bash
./ws search "python 3.14 release date" -n 3
./ws fetch https://example.com
```

Open http://127.0.0.1:8765 for the search page, and give the server to an agent with
`claude mcp add -s user --transport http web-search http://127.0.0.1:8765/mcp` (others: "Wiring agents").
This much covers search, page and PDF reading, papers, news and most job boards. "Setup" adds the stealth browser for
bot-protected sites, downloads, and a logged-in Chrome for sites that need an account.

## Tools

28 tools are advertised. Several merged tools stand in for the narrower ones they replaced (`download`
for `book_download` and `media_download`, `browser` for the 13 `browser_*` tools, and so on; the table
in "Older tool names" below lists them). The old names still work through `call` and direct MCP calls,
but are not listed, so a small model sees one tool per job. Parameters shown are the ones agents see.

| Tool | What it does |
|---|---|
| `web_search(query, num_results, include_domains, recency, depth, more_queries)` | Local SearXNG first, other providers only when it fails. `include_domains`: only these sites (subdomains count). `recency`: `day`/`week`/`month`/`year`. `more_queries`: up to 9 extra phrasings run in parallel. `depth="advanced"`: reads the top 5 pages and adds their most relevant passages. Results are numbered, with publish dates when known, reranked by a small local cross-encoder, and de-duplicated by URL, by title and by arXiv id / DOI. SearXNG's own extras are shown when it has them: `Did you mean:` corrections, a `Direct answer:`, and `Related searches:`. **Accepted but not advertised** (to save context): `strategy` (`fallback` / `merge` / `exhaustive`), `exclude_domains`, `filetype` (`pdf`, `pptx`, `csv`: the operator is sent and the URLs are checked too, since several engines ignore it), `page`, `language` (`en`, `en-IN`), `safesearch`, `max_chars` (output budget), `answer` (LLM synthesis with [n] citations). `similar_to` (a URL): pages like that one from other sites, its title and key terms searched and reranked against its opening text |
| `news_search(query, num_results, recency, trends)` | Recent news from SearXNG's news engines and Google News in parallel (Google's redirect links resolved to the publisher's URL), Tavily as fallback. `trends`: daily coverage volume plus articles from GDELT (it allows one request per 5 seconds per IP: a refusal is retried once after 15 s, answers are cached 2 minutes, and a rate limit is reported in plain words) |
| `image_search(query, num_results)` | Image results via SearXNG image vertical |
| `reverse_image_search(image, num_results, match, sources)` | Search with a picture (a link, a file or a `data:` link): what it shows, pages with the same picture, the first sighting and largest copy, and the closest lookalikes. See "Reverse image search" |
| `knowledge_search(query, sites, num_results)` | Sites that web search indexes poorly, asked through their own APIs in parallel. 36 sources, listed below. Default: wikipedia, hackernews, stackoverflow, github, openreview, huggingface_papers |
| `live_data(kind, query)` | Current numbers: stocks, currency, crypto, weather, economy, places, SEC filings, flights, sports, weather alerts, Spotify, Twitch. Kinds listed below |
| `reviews(kind, query, num_results)` | Ratings, counts and 1-4 review excerpts per source, labelled positive or negative, from several review sites at once. Kinds listed below. A source that found a different thing says "no matching result" and the others still count. If the first line is `LOGIN NEEDED: ...`, log in in the agent Chrome and call again |
| `jobs_search(query, location, sources, num_results, posted_within, sort, page, url, follow, company, salary, interviews)` | Fresh jobs from LinkedIn, Naukri, Indeed, Glassdoor, foundit, Shine, TimesJobs, Internshala and other Indian boards, UK/US/UAE/Singapore/Australia/Swiss/French boards, remote boards and companies' own boards (Workday, Greenhouse, Lever, Ashby, Oracle...). `salary=true` = what a role pays at `company`. `url` = one job in full, `follow=true` = and the company's own posting with its apply link, `company` = one company's board. See "Job boards, company career sites and applying" |
| `paper_search(query, num_results, year_from, year_to)` | Papers from arXiv, Semantic Scholar, Google Scholar, PubMed, EuropePMC, OpenAIRE (via SearXNG), plus direct arXiv, Semantic Scholar (`SEMANTIC_SCHOLAR_API_KEY` optional) and OpenAlex (`OPENALEX_API_KEY` optional) APIs, Crossref, bioRxiv/medRxiv and CORE (with `CORE_API_KEY`) in parallel, merged by title: authors, venue, citations, DOI, PDF link |
| `paper_fetch(ref, save_dir, max_chars, start)` | arXiv id / DOI / URL → full text. DOIs resolve to open-access copies via OpenAlex, then Unpaywall, then Anna's Archive SciDB and LibGen. Optionally saves the PDF |
| `fetch_page(url, max_chars, start, query, extract, method, as_of, urls)` | Page or PDF → markdown. Reddit, YouTube and social URLs auto-route. `query`: only the most relevant passages, ranked by a small local cross-encoder. `extract`: LLM pulls structured JSON. `method`: force one stage (`plain`, `browser`, `chrome`, `tor`, `archive`). `as_of` (`2019`, `2019-06`, `2019-06-01`): the Wayback Machine copy closest to that date. `urls`: up to 20 pages at once instead of `url`, one section each, a failed page shows why without sinking the batch. Long documents are paged with `start`. Also accepted, not advertised: `max_age` (oldest cached copy to accept in seconds, `0` = live) |
| `crawl_site(url, query, num_pages, max_depth, path_filter, max_chars_each, mode)` | `mode="read"` (default): reads up to 100 pages of one site (sitemap first, then links, most relevant first, staying under the start path) and returns each page's passages most relevant to `query`. `mode="map"`: lists up to 1000 of the site's page URLs from its sitemaps (robots.txt, sitemap.xml, nested indexes, .gz), or its front-page links when it has none, topped up from Common Crawl's URL index |
| `page_history(url, num_results, year_from, year_to)` | A page's Wayback Machine snapshots, newest first, one per distinct version |
| `transcript(url, episode, lang, max_chars, start, comments)` | A video's or podcast episode's transcript with [m:ss] marks, paged with `start`. Videos (YouTube and others): captions or auto captions, or the audio transcribed locally with whisper.cpp when there are none (`brew install whisper-cpp` and a ggml model, see `WHISPER_MODEL`); `comments=N` adds the top N comments. Podcasts (an RSS feed URL from `knowledge_search(sites=["podcasts"])` or an Apple Podcasts link; `episode`: words from its title, empty = newest): the feed's own `<podcast:transcript>` when it has one, otherwise whisper.cpp (about 5 s per minute of audio, 90 minutes at most) |
| `social_fetch(target, num_results, sort, window)` | Posts, profiles, channels and feeds. Reddit (post, `r/name`, `u/name`, `search: words`, `r/name search: words`; `sort` hot/new/top/best, `window` hour to all for `sort=top`), X/Twitter, Bluesky, Mastodon (any instance), Telegram (`t.me/s/<channel>?q=word` searches a channel), Tumblr, Pinterest, TikTok, Instagram, Threads, LinkedIn, Facebook, Quora, and Discord channels. The first line of a Reddit answer names the route used. X profiles (`@handle`) come from fxtwitter, retried because it fails at random, then X's own embed timeline; Bluesky profiles start with a header line (followers, posts, joined) and mark reposts. A failure names what to try for that platform. **Long lists are read to the end**, not just the first screenful: see "Reading whole lists" below. See Fetching and Reddit below for which need the agent Chrome |
| `deep_research(question, depth, sub_questions, report)` | Multi-round research: plans sub-queries (or takes yours in `sub_questions`), searches, reads the best pages, notes gaps, searches again, then writes a report citing every claim as [n]. `report=False` returns the sources and their best passages without the write-up, for an agent that writes its own. `standard` ~4 min / 8 sources, `deep` ~8 min / 16 |
| `media_search(query, category, num_results, sites, platform, format, min_size_mb, max_size_mb, language)` | Books, comics, magazines, manga/manhwa, anime, movies, TV/K-drama, games, audiobooks, music, podcasts, software, subtitles. Parallel across sources; filters by system (windows, mac, linux, android, ios, playstation, xbox, switch: also passed to The Pirate Bay and Knaben as their own category codes), file format (epub, pdf, cbz, flac, mkv, apk, ...) and size; searches the torrent indexes, app stores, book libraries and download sites directly and returns what the title is and where to get it: magnets with seeders and md5s (both saved with `download(target)`), install commands for packages and app stores, direct links. Sources per category below |
| `download(target, format, max_height, save_dir, playlist, subtitles, language, files, wait_seconds)` | Saves what `media_search` or `paper_fetch` found. `target` is a book md5 or Z-Library key (books, comics, papers: LibGen, then Z-Library with a free account in the agent Chrome, then Anna's Archive; every file is checked against its md5 and named `Title - Author`), a magnet link (aria2c with public trackers, no seeding afterwards; a torrent stalled for 5 minutes is abandoned), or a page URL (YouTube and ~1800 other sites through yt-dlp + ffmpeg: mp4, mkv, webm, or audio as mp3, m4a, opus, flac, wav; `max_height` caps the resolution; `playlist` takes up to 50 items, in a folder of their own). Also any other link: see "What `download` takes" below. Waits up to `wait_seconds` (90); a slower download carries on as a background job (shown in the search page's Downloads panel), and calling again with the same target reports on it |
| `prices(query, country, history)` | Prices across stores, cheapest first, for the exact model asked about. Up to 3 listings per store; listings of another model (a "141" query never shows a 148) and accessories are dropped and counted. `IN`: Smartprix, Amazon.in and Flipkart directly, plus Croma, Reliance Digital, Tata CLiQ and Vijay Sales through the agent Chrome. `US`: Amazon.com and Walmart. UK, DE, AE, SG...: that country's Amazon in its own currency (Google Shopping was dropped: it answers scripted visits with a CAPTCHA). `history=True`: pricehistory.app for an Amazon.in/Flipkart URL, ASIN or name: current, lowest (+date), average, highest (+date), MRP, recent drops and a good / average / high verdict. Cached 6 h |
| `watch(action, kind, query, interval_hours, category, min_quality, since)` | Subscriptions that bring news to you, checked by the HTTP server in the background. `kind`: `rss`, `hn`, `hn_hiring`, `ats_jobs`, `jobs` ("role, place, boards or groups": new postings), `reddit`, `github_releases`, `search`, `page` (a URL: `check` shows what changed since the last check, optionally only paragraphs with given words) or `release` (a film/show/anime title: a notification (macOS, or Telegram on a server) when a copy at `min_quality`, WEB-DL by default, appears). `action`: `new` (what arrived; call it at the start of a session), `add`, `remove`, `list`, `read`, `clear`, `check` |
| `telegram_files(action, bot, text, message_id, button)` | Books and other files over Telegram, with your own Telegram login: `ask` sends text to a bot (a book bot, Z-Library's personal bot) and returns its reply with numbered buttons; `click` presses one; `find` searches your chats and channels for files. A file shows a `tg:@Bot/1234` target for `download`. Messages go only to accounts Telegram marks as bots, never to people, groups or channels, and each one is logged to `state/telegram-sent.jsonl` |
| `browser(action, url, ref, ...)` | The full browser: `open`, `state`, `read` (page text, passages or LLM fields), `click` (by ref or x,y), `type`, `select`/`options`, `hover`, `drag`, `press`, `scroll`, `wait`, `form`, `batch` (several steps), `upload`, `back`/`forward`/`reload`, `tabs`/`new_tab`/`switch_tab`/`close_tab`, `dialog`, `handoff` (ask the user to do a captcha or 2FA step), `block` (skip ads and images), `emulate` (timezone, language, location), `login` (the user's saved passwords, never shown to the agent), `network`/`request` (the API calls behind a page), `console`, `eval` (JavaScript), `screenshot` (optionally with the refs drawn on), `pdf`, `device`, `solve` (bot checks), `downloads`, `close`. See "Browser actions" below |
| `site_api(action, name, args, url, want, ...)` | Learns the API behind a site's page from one use of it, then gets the data by calling that API, without the browser: `learn`, `save`, `call`, `list`, `show`, `check`, `remove`. Reads only. See "Learning a site's API" below |
| `personal(source, query, item, since, until, ...)` | The user's own data, read-only: `gmail`, `calendar`, `drive`, `chrome_history`, `bookmarks`, `whatsapp`, `telegram`. See "Personal accounts" below |
| `setup(action, source, group)` | `status`: every key, login, local service and personal account, one line each, problems first. `connect`: the login page or sign-up link for a source, to hand to the user. `test`: re-check one source. Always on |
| `find(need, num_results)`, `call(tool, args)` | Tool search for small agents, see "Tool search and small agents" below |
| `server_status(check_new_sources)` | Monthly usage per search provider, LLM call counts, current working mirror per site, download folder sizes, sources skipped after repeated failures. `check_new_sources`: what's new or moved in Prowlarr's indexer list and FMHY's starred sites since the last check |

### Older tool names

These still work (direct MCP calls, `call`, `ws call`) and keep their own parameters, but are not listed:

| Old name | Now |
|---|---|
| `book_download(md5)`, `media_download(url)` | `download(target)` |
| `youtube_transcript(url)`, `podcast_transcript(feed, episode)` | `transcript(url, episode)` |
| `shop_compare(query, country)`, `price_history(product)` | `prices(query, country, history)` |
| `alerts`, `alerts_subscribe`, `alerts_unsubscribe`, `page_watch`, `release_watch` | `watch(action, kind)` |
| `setup_status`, `setup_connect`, `setup_test` | `setup(action)` |
| `site_map(url)` | `crawl_site(url, mode="map")` |
| `similar_pages(url)`, `fetch_pages(urls)` | `web_search(similar_to=url)`, `fetch_page(urls=[...])` |
| `browser_open`, `browser_click`, ... (13) | `browser(action="open")`, `browser(action="click")`, ... |
| `gmail_search`, `gmail_thread`, `calendar_events`, `drive_search`, `drive_read`, `chrome_history_search`, `chrome_bookmarks`, `whatsapp_*`, `telegram_*` | `personal(source, query, item)` |

Common argument slips are accepted too: `q` for `query`, `limit`/`n` for `num_results`, `url` or `query`
for `social_fetch`'s `target`, `product` for `prices`' `query`.

### `knowledge_search` sources

Pass names in `sites`. Each result has its URL, date and signals (stars, score, downloads, answers).

| Area | Sources |
|---|---|
| Reference | `wikipedia`, `wikidata` (structured facts), `wiktionary`, `devdocs` (MDN plus Read the Docs sites), `suggest` (search-box completions) |
| Code and packages | `github` (repos), `github_issues` (issues and PRs, GitHub query syntax works), `github_releases` (`owner/repo`), `code` (grep.app, across public GitHub repos), `packages` (npm, crates.io, Maven Central, Docker Hub, Go, and PyPI on an exact name) |
| Q&A and forums | `stackoverflow`, `stackexchange` (ten sites by default, or `site:dba query`), `hackernews`, `hackernews_comments`, `lobsters`, `lemmy`, `discourse` (`forum.example.com query`, else nine big forums), `fourchan` (ten boards, about 10 s), `reddit` (posts matching the words through the agent Chrome's search page; `r/rust async` searches one subreddit) |
| Writing and products | `medium` (`tag:x`, `@user`, or search), `substack` (`name.substack.com words`, or search), `producthunt` |
| ML and papers | `openreview`, `huggingface_papers`, `huggingface_models` |
| Media | `youtube` (video search through yt-dlp), `podcasts` (episode search; the feed URL goes to `transcript`) |
| Health, law, government | `clinicaltrials`, `openfda` (drug labels), `courtlistener` (US case law, needs a free `COURTLISTENER_TOKEN`; skipped without one while the others answer), `federalregister`, `patents` (US, needs `USPTO_ODP_API_KEY`), `indiankanoon` (Indian case law), `datagovin` (India's open data catalogue), `rbi` (RBI press releases and notifications) |
| Local | `history`: every page this server has fetched, from a local SQLite full-text index, offline |

### `live_data` kinds

| Kind | Query | Source |
|---|---|---|
| `stock` | ticker or company: `RELIANCE.NS`, `AAPL`, `nvidia`, `reliance NSE`, `nifty 50` (`.NS` = NSE, `.BO` = BSE) | Yahoo Finance |
| `currency` | `USD INR`, `100 EUR to USD` | ECB via Frankfurter |
| `crypto` | coin name or symbol | CoinGecko |
| `weather` | place name; current plus 4-day forecast | Open-Meteo |
| `weather_alerts` | place; active warnings in the US, India and Europe | NWS, IMD, MeteoAlarm |
| `economy` | `India GDP growth`, `US inflation`, `world population` (gdp, gdp growth, inflation/cpi, unemployment, population, debt). Name a source for others: `mospi India CPI`, `IMF Brazil gdp growth`, `OECD Japan inflation`, `Eurostat Germany unemployment`, `fred fed funds rate` or a series id. `FRED_API_KEY` adds FRED search by name | World Bank, MoSPI, IMF, OECD, Eurostat, FRED |
| `places` | `cafe near Koramangala, Bangalore` | OpenStreetMap |
| `sec_filings` | `AAPL 10-K`, `tesla 8-K`; needs `SEC_USER_AGENT` | EDGAR |
| `flights` | `BLR to DEL 2026-12-20`, `Bangalore to Goa next friday`, optional `return 2026-12-27` and `2 adults`; prices in INR. A flight number (`6E 2131`, `AI101 status`) gives live status | Google Flights, then Amadeus (test environment, with `AMADEUS_*`), then the agent Chrome; Flightradar24 for status |
| `sports` | `IPL`, `india vs australia`, `today`, `IPL table`, `premier league table`, `champions league fixtures`, `nba scores`, `nfl`, `f1 standings` | Cricbuzz, ESPN, Jolpica |
| `spotify` | a Spotify URL (track, album, playlist, artist, show, episode) or `track bohemian rhapsody` | Spotify's web pages and search; the official API when `SPOTIFY_*` are set |
| `twitch` | a channel (`lck`, `xqc videos`, `lck clips`) or a game (`top streams just chatting`) | Twitch's public GraphQL; the Helix API when `TWITCH_*` are set |

### `reviews` kinds

| Kind | Sources |
|---|---|
| `product` | Amazon.in, Amazon.com, Flipkart. Amazon shows price and a mix of negative and positive excerpts |
| `place` | OpenStreetMap, Google Maps, TripAdvisor, and Yelp only with `YELP_API_KEY` (its pages block scripts and cover few places outside the US). Put the city in the query. `GOOGLE_PLACES_API_KEY` and `YELP_API_KEY` switch Google Maps and Yelp to their official APIs |
| `film`, `tv` | IMDb, Rotten Tomatoes, Letterboxd |
| `book` | Goodreads |
| `game` | Steam |
| `app` | App Store, Google Play |
| `employer` | Glassdoor, AmbitionBox |

Pages are fetched with plain HTTP first; when a site shows a bot check, or for Google Maps and
Glassdoor, the agent Chrome renders them (one page at a time).

## How fetching works

1. **curl_cffi** with a Chrome TLS fingerprint (plain HTTP clients get 403s from Wikipedia, Medium, …)
2. **Camoufox** stealth Firefox, only when step 1 is blocked (401/403/429/503 or a challenge
   page) or gets a JavaScript app shell. A 200 page that is really a bot check ("Checking your
   browser") or a shop search page whose products only load with JavaScript counts as blocked too,
   and is never cached. Solves Cloudflare's JS challenge; on shop search pages it scrolls until prices
   load, and product listings come back as one line per product rather than the article extractor's guess.
3. **The agent Chrome**, only if `CHROME_CDP_URL` is set. See below.
4. **Camoufox in a visible window**, only when everything before it was blocked.
   DataDome (e.g. G2) detects headless browsers but lets a real window through. If the site
   shows a check that needs a person (DDoS-Guard's captcha on Anna's Archive, an "I'm not a
   robot" box), the window waits up to 2 minutes for you to solve it. The cookies it earns are
   saved to `state/browser-cookies.json` and reused by every later browser fetch, so each
   site's check is solved once. Set `FETCH_VISIBLE_BROWSER=0` to turn this stage off.
5. **Firecrawl scrape** (paid, 1 credit a page) if `FIRECRAWL_API_KEY` is set, then the **Jina reader** if `JINA_API_KEY` is set.
6. **archive.today, then the Wayback Machine**, when every live stage fails or the page is a
   paywall teaser (a short page with "subscribe to continue reading" or similar).

`fetch_page(method=...)` runs one of these on its own when you know what a site needs:
`plain` (1), `browser` (2, 4 and 5), `chrome` (3), `tor` (1 through Tor), `archive` (7).

If the connection itself fails (how an ISP block looks: timeouts, resets, DNS failures), the
whole chain runs again through Tor and the site is remembered as Tor-only for the session.

HTML → markdown with title/author/date metadata via trafilatura; PDF → text via pymupdf.
Real 404s and unresolvable domains fail immediately instead of escalating. Challenge pages
(Cloudflare, Turnstile, Anubis, captchas) are never returned as content. Extracted text is cached for an hour in `state/cache/`
(`max_age` narrows that per call) and added to a full-text index, `state/index.db` (SQLite
FTS5, newest 20,000 pages), which `knowledge_search(sites=["history"])` searches offline.

### The agent Chrome

A real Chrome with its own profile, logged in once to the sites you want an agent to read
(Instagram, LinkedIn, Facebook, X, Quora, Discord, GitHub, Glassdoor…). It is read-only: pages
are rendered and read, never posted to, liked or followed.

Tabs are opened in the background, at most `CHROME_MAX_TABS` (6) at a time per process, and closed
when the read is done. Every tab the server opens is recorded with its owner process, and a janitor
in the HTTP server closes leftovers once a minute: tabs whose process is gone, working tabs open over
20 minutes, login pages nobody used in 30 minutes, the `browser` tool's tab after 15 idle minutes,
and stray blank tabs. Your own tabs in that Chrome are never recorded, so never closed.

```bash
# .env
CHROME_CDP_URL=http://127.0.0.1:9333
CHROME_PROFILE_DIR=~/.web-search-chrome
```

- **Starts itself.** If nothing answers at `CHROME_CDP_URL` and `CHROME_PROFILE_DIR` is set, the
  server launches Chrome with that profile and debugging port, without taking focus (local addresses
  only; on Linux, Chrome/Chromium in a window on a virtual display, see `deploy/linux/README.md`). Chrome refuses remote debugging on your default profile, so use a dedicated one.
  To log in the first time, start it yourself: `open -na "Google Chrome" --args --user-data-dir="$HOME/.web-search-chrome" --remote-debugging-port=9333`.
- **Background tabs.** Pages open in new tabs that don't raise the window and close when read.
  Loads on one site are 2.5 to 5 seconds apart.
- **Your settings stay yours.** Attaching doesn't change your open tabs (Playwright's defaults would force the light theme on
  them). Where Chrome saves files is one setting for all tabs, so for about 30 seconds after an agent's step files go to a
  folder of the server's; anything you download in that time is moved to your own download folder, without a "save as" question.
- **Login wall.** When a page lands on a login screen, the tab stays open at it, in front, and the
  call fails with `Not logged in to <site>. A tab is open at its login page in the agent Chrome:
  ask the user to log in there, then call again`. `reviews` starts with `LOGIN NEEDED:` and still
  returns the sources that worked. Log in in that tab and repeat the call. A repeat reuses the
  waiting tab: one login tab per site.
- **Paywalls.** A paywalled article that redirects to a login page tries archive.today and the
  Wayback Machine first; the login request comes only when there is no archived copy.
- **Who uses it.** `fetch_page(method="chrome")` and the `chrome` stage of the chain;
  `social_fetch` for LinkedIn, Facebook, Quora, Discord, Instagram/Threads/TikTok/Pinterest when
  their public routes fail; Reddit feeds and search; `reviews` for Google Maps, Glassdoor and
  bot-checked shops; `live_data(kind="flights")` as a last resort.

## Reddit

Anonymous Reddit is walled: RSS answers 429 or 404 and `.json` answers 403, and the server never
scrapes it directly. `fetch_page` and `social_fetch` send every Reddit URL through these routes
instead, first success wins, the first line of the answer names the route, and each result is
cached for 5 minutes.

| Ask for | Routes in order |
|---|---|
| Post and comments | Arctic Shift archive, agent Chrome, RSS. A post under 2 days old with no comments in the archive is kept as a last resort and Chrome is tried first |
| Subreddit feed (`r/name`, `sort`, `window`) | Agent Chrome (the real hot / new / top / best ranking), RSS, Arctic Shift (newest only) |
| User (`u/name`) | Arctic Shift, agent Chrome |
| Search (`search: words`, `r/name search: words`) | Agent Chrome's search page (relevance, or `sort` top/new), Arctic Shift (one subreddit, last 30 days only) |

RSS is throttled to one request a minute with backoff on 429. Share links (`/r/x/s/...`) are resolved first.
`knowledge_search(sites=["reddit"])` uses the same search routes.

## Media search

| Category | Sources |
|---|---|
| books | Goodreads (ratings), LibGen, Anna's Archive, Z-Library, Open Library, Project Gutenberg, Knaben (ebook torrents), 1337x, TheRARBG |
| comics | LibGen comics, GetComics, Anna's Archive, Z-Library |
| magazines | LibGen, Anna's Archive |
| manga | AniList, MangaUpdates, MangaDex, WeebCentral, Nyaa, LibGen |
| anime | AniList, SubsPlease, AnimeTosho, Nyaa, Knaben, Torlink, TorrentGalaxy, Torlock, AniLibria, NekoBT, AniRena, Tokyo Toshokan, TheRARBG |
| movies | IMDb (what the title is, runtime, where it's streaming), YTS, Knaben, The Pirate Bay, Torrents-CSV, LimeTorrents, 1337x, TorrentGalaxy, Torlock, Torrentio, Torlink, TheRARBG, Rutor, your Prowlarr/Jackett |
| tv | IMDb, TVmaze, MyDramaList (Kuryana), EZTV (episodes: "show s01e02"), Kisskh, Knaben, The Pirate Bay, Torrents-CSV, LimeTorrents, 1337x, TorrentGalaxy, Torlock, Torrentio (needs an episode), Torlink, TheRARBG, Rutor, showRSS (newest episodes), your Prowlarr/Jackett |
| subtitles | 21 sites: OpenSubtitles, Subf2m, YIFY Subtitles, Subtitle Cat, Gestdown (Addic7ed), Moviesubtitles, TVsubtitles, Kitsunekko (anime), Subtitulamos.tv, Subtis (Spanish), SousTitres.eu, SubSynchro (French), Titrari, RegieLive, Subtitrări-Noi (Romanian), Vladoon, Subsunacs (Bulgarian), SuperSubtitles (Hungarian), SubClub (Estonian), Nekur (Latvian), SubtitleStar (Persian). See "Subtitles" below |
| audiobooks | iTunes, Internet Archive (incl. every LibriVox recording), LibriVox, AudioBookBay |
| music | iTunes, Internet Archive, Knaben, LimeTorrents, 1337x, TorrentGalaxy, Torlock, TheRARBG, Rutor |
| podcasts | iTunes |
| games | Steam (price, review summary), FitGirl, Xatab, Online-Fix (repackers; Xatab and Online-Fix give a .torrent link, no magnet), Internet Archive, Torlink, and the general torrent indexes: Knaben, The Pirate Bay, Torrents-CSV, Nyaa, LimeTorrents, 1337x, TorrentGalaxy, Torlock, TheRARBG, Rutor, your Prowlarr/Jackett |
| software | Internet Archive, the general torrent indexes (as games), and package catalogs with a copyable install command: Homebrew (`brew install`), winget, Chocolatey, F-Droid, Flathub (`flatpak install`), Snapcraft, the App Store and Mac App Store (iTunes), Google Play, APKMirror; Linux and BSD images from LinuxTracker and DistroWatch |
| torrents | Knaben, The Pirate Bay, Torrents-CSV, Nyaa, LimeTorrents, 1337x, TorrentGalaxy, Torlock, TheRARBG, FileMood, LinuxTracker, Rutor, MegaPeer (Russian), OxTorrent, Torrent9 (French), your Prowlarr/Jackett |
| hentai | Knaben, Sukebei (adult anime and manga torrents) |
| adult | Sukebei, MyPornClub, XXXClub, XXXTracker, ZeroMagnet, U3C3. Never part of `all`; anything that looks like sexual content with minors is refused and dropped |

When a category's own sources find nothing, `media_search` also asks the regional ones and those that are hard to reach: Rutor, MegaPeer,
OxTorrent, Torrent9, FileMood, BTSOW, TorrentKitty, ePubLibre (Spanish books), BlueRoms (games), ACG.RIP, Bangumi Moe, DMHY and Mikan
(Chinese anime), and BitSearch, EXT, TorrentDownload and TorrentDownloads. The last four answered nobody when they were added (one was
down, three sit behind a check nothing here passes), so they are written from their page layout and untested. `sites=[...]` asks any
source by name.

**Subtitles.** `media_search(category="subtitles", language="fr", query="some show s01e02")` asks every site that has the language. The
query is a title (with a year), an episode, a release name, or the path of a video file on the same computer: then the file's own hash
finds the exact subtitle, and it is saved next to the video under its name. `language` takes one or more codes (`"en"`, `"hi,en"`, 56 of
them). `download(target="sub:...")` saves the result as UTF-8 text, picks the asked episode out of a season's archive, and refuses to
guess when it isn't there. Machine translations are labelled and listed last. RAR and 7z archives need `bsdtar` (on macOS already there;
Linux: `libarchive-tools`).

**What `download` takes** besides books, magnets, videos and Telegram files:

- **Any file link.** Big files come in four parts at once, an interrupted download goes on where it stopped, and a site this network
  blocks is asked through the exits. Every redirect is checked against private addresses.
- **Share links** of Google Drive (files, and Docs, Sheets and Slides as Office files), OneDrive, SharePoint, MediaFire and Dropbox.
- **A `.torrent` link, or the page of one torrent.** `files="list"` shows what is inside without saving anything; `files="1,3-5"` or
  `files="s01e05"` saves only those. Today's best public trackers are added, except to private torrents.
- **A post's photos** in full size: X, Reddit, Bluesky, Tumblr, Flickr, Pinterest.
- **Videos** get their title, date and chapters, audio its cover, `subtitles=True` the captions in `language`. One that asks for a login
  is tried again with the agent Chrome's cookies for that site.

Games run code on your machine, so any game or software torrent that doesn't come from FitGirl,
Xatab or Online-Fix is flagged "unverified game/software torrent: scan it and prefer an
official/store download", and flagged rows sort below clean ones.

**Torlink** (`npx -y torlnk@1.11.1`, pinned) merges several torrent sites with tracker-ready
magnets. It needs Node.js (`npx` on `PATH`; the first search downloads it), serves movies, TV,
anime and games only, and gives up after 40 seconds.

Each source uses the site's lightest endpoint (JSON API, RSS, or its search page): one
request per search, at most one request per second per host, results cached for an hour.
Sites your ISP blocks are retried through Tor (`brew install tor && brew services start tor`;
`TOR_PROXY` overrides the default `socks5h://127.0.0.1:9050`). A source that fails twice in a row is skipped for a
while, and `media_search` says so.

**Domains that move.** Shadow libraries and trackers change domains often. `mirrors.py`
remembers which domain last worked and tries it first. When every known domain fails, it
refreshes the list (at most every 6 hours) from Prowlarr's indexer definitions (updated
almost daily), [SLUM](https://open-slum.org), the shadow-library uptime monitor, or
annas-archive.info for Anna's Archive. A new
domain is kept only if the adapter parses real results from it, so parked domains and
look-alike clones are rejected. State lives in `state/mirrors.json`.

**Best first.** Rows whose title has every word of the query come first (however episodes, numerals, accents and joined words are
written: "5x14" is "s05e14", "Part II" is "part two"), then the exact title before longer ones ("alien": *Alien 1979* before *Alien:
Romulus*), then a library's own copy of a book, torrents, files and pages, in that order, then rows without a warning, then the most
seeders. For software, rows without a warning come before torrents. Torrent sites are asked for 50 rows each, whatever `num_results` is, and a
file several of them carry is one row with the highest seeder count. Rows from a torrent site that share no word with the query are dropped.

**Speed.** A film, show, anime, music, game or torrent search ends after 5 seconds (`all`: 15) if it has `num_results` live matches with
every word; otherwise, and for books, comics, software and named `sites`, it waits up to 45 seconds. Sites left out are named, and the
same search again includes them (they finish in the background and are kept for an hour). The search page shows the merged list from the first
answer on and ranks it again as more come in; once you point at, scroll or step through the list, the rows you have seen stay where they are.

**Quality.** Video results are tagged with a release tier (BluRay REMUX > BluRay > WEB-DL > WEBRip > HDTV/DVD > unknown > screener/telecine > telesync > cam). Cinema recordings get their own section, and fakes (`.exe` files, password-protected archives, files far too small for the runtime) carry warnings. The same release re-uploaded under a slightly different name is shown once (fuzzy title match within the same year, episode and resolution), noting which other sources carry it. A film or show search that finds nothing downloadable is retried without the year, then under an alternate title. Book downloads are checked against their md5 and rejected if the server returns a login page instead.

**Debrid.** A debrid service fetches a torrent on its own servers and hands over plain file links: popular ones at once and at full speed,
and no one in the swarm sees your address, so torrents work on a cloud server too. All are paid. Set one key (`TORBOX_API_KEY`,
`REALDEBRID_API_KEY`, `ALLDEBRID_API_KEY`, `PREMIUMIZE_API_KEY` or `OFFCLOUD_API_KEY`; the first one set is used) and `download` sends every
magnet and public `.torrent` there, `files=` included; if the service fails it says so and does not fall back to the swarm. Private torrents
never go there. Written from the services' API pages and tested against made-up answers, not yet with a real account.

**Your own indexers.** Set `PROWLARR_URL`/`PROWLARR_API_KEY` or `JACKETT_URL`/`JACKETT_API_KEY` and their results join movies, TV and torrent searches.

**New sources.** `server_status(check_new_sources=True)` compares Prowlarr's indexer definitions and FMHY's starred
picks against the last check (`state/discovery.json`) and lists additions, removals and sites
whose domains changed.

**Anna's Archive downloads.** Free, no account: `download` opens a "slow partner server" page in the agent Chrome (it needs a real browser for DDoS-Guard), waits out the countdown (about a minute), and downloads the file, resuming when the partner server drops the connection (common; a 5 MB book can take ten minutes). Faster, optional: a membership is a one-time donation that lasts its period (from a month), with a daily fast-download quota. Set its account key as `ANNAS_SECRET_KEY` and the members' API is tried first; when it is unset, expired or over quota, the free route still runs. Anna's search also falls back to the agent Chrome when DDoS-Guard blocks the plain fetch.

**Z-Library.** Search works without an account. Downloads need a free account: set
`ZLIB_EMAIL` and `ZLIB_PASSWORD` in `.env`. The login is cached in `state/zlibrary-login.json`
(readable only by you) because Z-Library rate-limits logins.

## Setup

On a Mac, as below. On a Linux server (Ubuntu/Debian, x86_64 or arm64) one script does all of it, and
`deploy/linux/README.md` covers moving logins and keys over, HTTPS and the access token. On a small shared
server (1-2 GB), `deploy/linux/install-lean.sh` installs it without browsers. Use it alongside a Mac or Linux machine that keeps
the logged-in Chrome, browser tools and downloads ("Small servers" in that file).

```bash
uv sync                                   # creates .venv, installs deps
uv run setup_cli.py stealth-browser       # one-time: the stealth browser (Camoufox, about 1.2 GB), in the version
                                          # that works here; `python -m camoufox fetch` gets a newer one that doesn't
cp deploy/searxng/settings.yml.example deploy/searxng/settings.yml   # set secret_key
docker compose -f deploy/docker-compose.yml up -d searxng   # SearXNG on 127.0.0.1:8888
cp .env.example .env                      # SEARXNG_URL is the only required value
```

SearXNG's defaults leave general search depending on DuckDuckGo alone. The example settings
enable Google, Bing, Yahoo, Mojeek, Yep and Mwmbl too, so one upstream throttling you doesn't
take search down, plus Crossref, OpenAlex and Open Library for papers and books.

Other things to install, each only for the feature that needs it:

| Needs | For |
|---|---|
| Node.js (`npx`) | Torlink in `media_search` (movies, TV, anime, games) |
| `ffmpeg` (`brew install ffmpeg`), `aria2` | `download` of video/audio and magnet links |
| `whisper-cpp` and a ggml model (`WHISPER_MODEL`) | `transcript` of videos and podcasts without captions |
| Tor (`brew install tor`) | sites your ISP blocks |
| Google Chrome | the agent Chrome (`CHROME_CDP_URL`, `CHROME_PROFILE_DIR`) |
| Docker | SearXNG: `cd deploy && docker compose --env-file ../.env up -d` |

Optional keys in `.env`; a missing key skips its source quietly. LLM features (`answer`,
`extract`, `deep_research`) read coding-plan credentials from `~/.pi/agent/models.json`
(zai → qwen → minimax → kimi chain; on a server, `LLM_<NAME>_API_KEY`, and Kimi also `KIMI_API_KEY`); if none
respond, searches return plain result lists. The Agent tab's model list for each plan comes from the plan's
own `/models` (older and smaller models included), minus image/audio models and ones the plan refuses.

| Group | Variables |
|---|---|
| Search and fetch fallbacks | `EXA_API_KEY`, `TAVILY_API_KEY`, `FIRECRAWL_API_KEY`, `JINA_API_KEY` |
| Your own services | `CHROME_CDP_URL`, `CHROME_PROFILE_DIR`, `TOR_PROXY`, `WHISPER_MODEL`, `PROWLARR_URL`/`PROWLARR_API_KEY`, `JACKETT_URL`/`JACKETT_API_KEY` |
| Behaviour | `MCP_TOOLS`, `FETCH_VISIBLE_BROWSER` (`0` = never open a visible browser), `FETCH_ALLOW_PRIVATE`, `DOWNLOAD_ALLOW_ANY_DIR`, `WATCH_COUNTRY` (where `media_search` checks legal streaming, default `IN`), `WATCH_INTERVAL_HOURS` |
| Media accounts | `ZLIB_EMAIL`/`ZLIB_PASSWORD` (Z-Library downloads); one debrid key (see "Debrid") |
| Papers, law, finance | `UNPAYWALL_EMAIL` (a contact address Unpaywall asks for), `SEC_USER_AGENT` (`"Your Name you@example.com"`, which EDGAR requires), `FRED_API_KEY`, `USPTO_ODP_API_KEY`, `COURTLISTENER_TOKEN` (higher rate limit only), `CORE_API_KEY`, `SEMANTIC_SCHOLAR_API_KEY`, `OPENALEX_API_KEY` (the last two raise rate limits) |
| `knowledge_search` limits and sources | `GITHUB_TOKEN` (without one: 10 searches a minute, 60 other requests an hour), `STACKEXCHANGE_KEY` (free from stackapps.com; 300 requests a day per IP without), `PRODUCTHUNT_TOKEN` (without one, Product Hunt is searched through SearXNG) |
| Official APIs instead of keyless routes | `AMADEUS_CLIENT_ID`/`AMADEUS_CLIENT_SECRET` (flights fallback), `SPOTIFY_CLIENT_ID`/`SPOTIFY_CLIENT_SECRET`, `TWITCH_CLIENT_ID`/`TWITCH_CLIENT_SECRET`, `GOOGLE_PLACES_API_KEY`, `YELP_API_KEY` |

Not in `.env.example`: `LOG_FILE` (default `~/Library/Logs/web-search-mcp.log`) and `LOG_MAX_MB` (20)
cap the log the HTTP server appends to; `DOWNLOAD_ARCHIVE_DAYS` moves older downloads into an
`_old/` subfolder (off by default); `MCP_MAX_OUTPUT_CHARS` and `MCP_OUTPUT_DIR` cap each tool's
output for small-context clients and save the full text to a file.

## For agents

The server sends a short "which tool when" guide as MCP instructions. Every parameter has a
description, fixed choices are enums (`strategy`, `recency`, `depth`, `category`, `sort`, `window`,
`kind`, `sites`), numbers have ranges, and tools carry read-only / writes-files hints so clients
can auto-approve the safe ones. Failed calls are MCP errors (`isError`) with a sentence saying
what went wrong; batch tools report each failed item inline instead. Slow tools (`fetch_page`,
`web_search` with `depth="advanced"`, `crawl_site`, `deep_research`, `download`) send
progress notifications. When the client supports MCP sampling, LLM steps (`answer`, `extract`,
`deep_research`) use the client's own model instead of the coding-plan chain. Page text comes
back between `--- page text ---` markers, and the guide tells the agent to treat it as data.

Three prompts are included: `literature_review(topic, years)`, `company_dossier(company)` and
`compare_options(options, criteria)`.

**Pick the tools.** Every tool's description costs context in every request, used or not. Set
`MCP_TOOLS` to the groups or tool names you want; the guide and descriptions then stop mentioning
the rest, and a prompt is dropped when a tool it needs is off. Empty or `all` means all.

| Group | Tools |
|---|---|
| `search` | web_search, news_search, knowledge_search |
| `read` | fetch_page, crawl_site, page_history, watch |
| `papers` | paper_search, paper_fetch |
| `research` | deep_research |
| `social` | social_fetch, transcript |
| `live` | live_data, reviews |
| `images` | image_search |
| `media` | media_search, download, watch |
| `shopping` | prices |
| `jobs` | jobs_search |
| `alerts` | watch |
| `browser` | browser, site_api |
| `google`, `chrome_history`, `chat` | personal |
| `find` | find, call |
| `lite` | web_search, news_search, fetch_page, knowledge_search, live_data, paper_search, media_search (nothing that writes files) |

`server_status` and `setup` are always on. Tools an agent sees:

| `MCP_TOOLS` | Tools |
|---|---|
| (empty) | 27 |
| `search,read,papers,research` | 12 |
| `lite` | 9 |
| `search,read` | 9 |
| `web_search,fetch_page` | 4 |

**Safety.** Page content can contain prompt injections, so the fetch tools only open public
`http(s)` URLs: `file://` and addresses on this machine or network (SearXNG, the Chrome debug
port, your router) are refused. Set `FETCH_ALLOW_PRIVATE=1` to allow private addresses.
Downloads are saved under their own file name only, inside `save_dir`, never over an existing
file, and `save_dir` must be inside your home folder but not a hidden folder or `~/Library`
(so a page can't talk an agent into writing to `~/.ssh` or a LaunchAgent). Set
`DOWNLOAD_ALLOW_ANY_DIR=1` to lift that. Batch reads never open a visible browser window and give each page at most 45 seconds.
## Tool search and small agents

The 28 listed tools cost roughly 13k tokens of schema. Small-context agents (a 0.8B model with an 8k window) cannot hold that, so the server can show them less and let them look the rest up.

- `find(need)` returns the best 4 tool cards: name, group, one-line purpose, arguments (type, default, choices), what it returns, an example, and what to use instead in confusable cases. `find("tools")` lists every tool in one line each; `find("web_search")` gives that tool's card. Ranking is BM25 over name, purpose, argument names and choices, group and a few hand-written keyword lines per tool (`META` in `toolcards.py`), fused with `bge-small-en-v1.5` embeddings (67 MB, fastembed, lazy) when that loads; `TOOLSEARCH_EMBED=0` turns the embeddings off. Cards are generated from the live registry, so a new tool gets a card at once (add a `META` line for good keywords; `test_stack.py toolsearch_tests` lists tools without one).
- `call(tool, args)` runs any tool, including ones a client does not see in tools/list, through the same wrapper as a direct call: unknown arguments and bad values return a teaching error listing the allowed arguments. `args` may be an object or a JSON string.
- `/mcp` is unchanged: everything, plus `find` and `call`. `/mcp/small` is the same process and the same state, listing only `find` and `call` (every tool stays reachable through `call`; the common ones need no `find`), (about 400 tokens against 9.2k). Point a small agent at `http://127.0.0.1:8765/mcp/small`.
- Stdio: `MCP_TOOLS=find` lists only `find`, `call` and the always-on tools; all other tools stay reachable through `call`. `MCP_TOOLS=find,lite` also lists the lite group.
- `ws` (repo root, standard library only) is the same server as a command line, for agents whose only tool is bash: `ws search|fetch|news|papers|paper-fetch|images|deep|knowledge|live|reviews|social|media|download|transcript|prices|jobs|browse|api`, any tool by name with JSON (`ws crawl_site '{...}'`, `ws watch '{...}'`), `ws tools`, `ws help TOOL`, `ws find "need"`, `ws call TOOL '{json}'`. `ws browse` covers every browser action except `form` and `batch` (their lists of objects go through `ws call browser`). Output over `WS_MAX_CHARS` (6000) is cut and saved to `WS_OUT_DIR` (/tmp/ws-<uid>), with a notice line; screenshots are saved there as files. The server's tips are written for MCP (`browser(action='state')`); `ws` rewrites them as the matching `ws` command, except inside a fetched page's text. A misspelled argument is dropped and named on the first line of the reply (`(ignored days: not an argument of jobs_search; it takes ...)`). `MCP_URL` defaults to `http://127.0.0.1:8765/mcp`; `MCP_AUTH_TOKEN` comes from the environment or the `.env` beside `ws`. `ws --help` is about 650 tokens.
- `toolsearch_eval.jsonl` holds 240 labelled needs (tool, a hard negative, and the round they were written in). `uv run test_stack.py toolsearch_tests` checks the top-3 accuracy and both endpoints.

## Reverse image search

```bash
./ws reverse-image ./photo.jpg                      # a file on this computer, or a picture's link
./ws reverse-image https://example.com/a.jpg --match exact -n 20
```

`reverse_image.py` asks three sites at once and merges their pages:

| Site | Gives | How |
|---|---|---|
| Google Lens | what the picture shows, copies, lookalikes | a signed-out tab of the agent Chrome |
| TinEye | copies with dates and sizes, the first sighting, the largest copy | its API, called from its own page in the agent Chrome |
| Yandex | copies and lookalikes | plain HTTP |

- **Ranking:** every thumbnail is compared with the picture itself (its light-and-dark structure and its colours), so a resized or
  recompressed copy is recognised whichever site found it. Lookalikes are ordered by that, by each site's own rank, and by whether
  the title names what most other sites say the picture shows; a page that matches on none of them is dropped. At most two pages
  of one site come ahead of the others. No model is downloaded for this.
- **What is sent:** a copy of at most 1200 px without metadata, so the place a phone photo was taken stays here. Your own files go
  to Google Lens and TinEye; Yandex gets them only with `--sources yandex`. A public link goes to all three.
- **Limits:** without the agent Chrome only Yandex answers. TinEye's bot check turns some Linux servers away; the answer
  then says so and uses the others. Google opens only a few of its exact matches per search, so its count is higher than its list.

## Transports (MCP SDK v2)

```bash
uv run server.py                          # stdio (per-harness subprocess)
MCP_TRANSPORT=http uv run server.py       # ONE shared instance on 127.0.0.1:8765/mcp
```

Prefer HTTP mode when running multiple agents: one process = shared rate limiter,
cache, and quota ledger across all of them. It listens on loopback only and rejects requests
whose `Host` isn't localhost, so a web page can't reach it through DNS rebinding.

### Start at login (macOS)

Save as `~/Library/LaunchAgents/com.web-search-mcp.plist` (fix the two paths), then
`launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.web-search-mcp.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key><string>com.web-search-mcp</string>
    <key>ProgramArguments</key>
    <array>
        <string>/Users/YOU/.local/bin/uv</string><string>--directory</string>
        <string>/path/to/web-search-mcp</string><string>run</string><string>server.py</string>
    </array>
    <key>EnvironmentVariables</key>
    <dict>
        <key>MCP_TRANSPORT</key><string>http</string>
        <key>MCP_PORT</key><string>8765</string>
        <key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string>
    </dict>
    <key>RunAtLoad</key><true/>
    <key>KeepAlive</key><true/>
    <key>ThrottleInterval</key><integer>30</integer>
    <key>StandardOutPath</key><string>/tmp/web-search-mcp.log</string>
    <key>StandardErrorPath</key><string>/tmp/web-search-mcp.log</string>
</dict>
</plist>
```

`PATH` must reach ffmpeg, deno, tor and node (`npx`). After pulling changes:
`launchctl kickstart -k gui/$(id -u)/com.web-search-mcp`.

### Daily update job

`deploy/update.sh` refreshes what goes stale on its own, once a day:

1. Pulls the Docker image for SearXNG (engine parsers break when sites change) and
   restarts its container, then prunes old images. Skipped, with a log line, if Docker isn't running.
2. Upgrades yt-dlp (`uv lock --upgrade-package yt-dlp && uv sync`, so it edits `uv.lock`), since
   its site extractors break often.
3. Restarts the server through `deploy/restart.sh` only if yt-dlp changed; it waits until no agent run,
   download or tool call is in progress (launchd on a Mac, systemd on Linux).

It logs to stdout with timestamps and is safe to run by hand: `deploy/update.sh`. `LABEL` (launchd) or
`UNIT` (systemd) names the service `deploy/restart.sh` restarts. To run it at 05:15 every day, save as
`~/Library/LaunchAgents/com.web-search-mcp.update.plist` and bootstrap it like the server's:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key><string>com.web-search-mcp.update</string>
    <key>ProgramArguments</key>
    <array>
        <string>/bin/sh</string><string>/path/to/web-search-mcp/deploy/update.sh</string>
    </array>
    <key>EnvironmentVariables</key>
    <dict>
        <key>MCP_LABEL</key><string>com.web-search-mcp</string>
        <key>PATH</key><string>/Users/YOU/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string>
    </dict>
    <key>StartCalendarInterval</key>
    <dict>
        <key>Hour</key><integer>5</integer>
        <key>Minute</key><integer>15</integer>
    </dict>
    <key>StandardOutPath</key><string>/tmp/web-search-mcp-update.log</string>
    <key>StandardErrorPath</key><string>/tmp/web-search-mcp-update.log</string>
</dict>
</plist>
```

`PATH` must reach `docker` and `uv`. A run missed while the Mac was asleep happens at wake.

**Genuine-content ranking.** After relevance, `web_search` nudges results by provenance, not by "is it AI?": forum threads, GitHub issues, primary sources and first-hand reports (I/we plus concrete prices, dates, complaints) move up; affiliate lists, press releases, vendor marketing and SEO-template pages move down. Results are labelled (`[forum]`, `[first-hand]`, `[affiliate list: ...]`, `[listicle: ...]`, `[marketing: ...]`) and never hidden; the move is capped at `GENUINE_SHIFT` ranks (15). `GENUINE_RANKING=on|off|label`; edit `genuine_domains.json` to change the lists. AI-text detection is deliberately only a weak signal: detectors misfire on non-native English. In `reviews`, incentivised or superlative-only excerpts get `[suspicious: reason]` and duplicate review sets are flagged.

**PDFs and images.** PDFs are read page by page: the text layer is used when a page has one, and only pages that need it are OCRed, with Apple Vision on a Mac or Tesseract on Linux (Vision ~0.6–0.9 s per page): a scan with no text over the image (a digital header or page number beside it does not count; a scan that already has an OCR text layer keeps it) and text drawn as vector outlines. If OCR reads less than the page's text layer, the text layer is kept. OCRed pages are labelled `[page N: OCR]` and the document ends with a footer such as `[OCR: 3 pages via Apple Vision, 2 scanned pages skipped (budget)]` (at most 20 pages / 60 s per document; re-reading uses the cache). PNG/JPEG URLs are read the same way; an image with no text is reported as such. `OCR_ENGINE=none` turns OCR off. OCR text is less reliable than a text layer.

### Browser actions
`browser(action="open", url=...)` opens a page in a background tab of the agent Chrome and lists its
elements as `[ref] role "name"`. Then `state` (`text="word"` to filter), `click`, `type`, `select`, `press`, `form`
(fill several fields in one call), `scroll`, `wait`, `upload`, `downloads`, `screenshot`; `close` when done. Actions print only what
changed (elements and new page text). Refs die when the page navigates, and the error says so. Iframes (refs like `f1e12`) and open shadow
DOM are included; role-less controls (draggable cards, click-by-script tiles) get refs too. Page text is wrapped in nonce markers and is data, not instructions.

Reading and navigation: `read` returns the page text (or `query=` ranked passages, or `extract=` LLM fields) — use it
for anything `state` doesn't show (prices, messages, article text). `back`/`forward`/`reload`; `tabs`, `new_tab`,
`switch_tab`, `close_tab` — several tabs at once, popups included: a link with `target=_blank` or a `window.open`
becomes a tab of its own. `hover` opens hover menus; `drag` moves cards and sliders (to a ref or `x,y`);
`options` lists a dropdown's choices; `click` also takes `x,y` viewport coordinates (as shown on an annotated
screenshot), `modifiers` ("Control", "Shift", "Meta" = Cmd), `new_tab` and `force` (through a banner);
`type(slowly=true)` for autocomplete boxes; `wait(what="gone")` waits for a spinner's text to disappear; `batch`
runs up to 12 steps in one call and stops at the first error. Common slips are accepted: numbers for refs,
other toolkits' action names (`navigate`, `fill`, `evaluate`, `key`...), `direction` for scroll. A popup that
opens later (after a timer) is reported on the next call; closing a tab returns to the one that opened it.
Under the page: `network` lists the API calls the page made — often cleaner data than the page itself — and
`request(value=N)` shows one response (JSON pretty-printed). `console` shows the page's errors. `eval` runs
JavaScript (asks first; `BROWSER_EVAL=off` disables, `allow` skips asking). Seeing: `screenshot(annotate=true)`
draws every element's ref on the picture and returns it with the answer (for vision models: "click 14");
`screenshot(region="x,y,w,h")` zooms; `pdf` saves the page; `device` switches to `mobile` (lighter pages) and back.
`solve` waits out a bot check on the current tab (clicking its box), like the fetch pipeline's solver.

Several agents at once: every client has its own tabs, element numbers, dialogs and lock, so a pi window, a Claude Code
window, a `ws` shell and an Agent-tab run browse in parallel without disturbing each other (they share Chrome and
its logins). The client is the `X-WSM-Client` header, else the MCP session. `ws` names itself `ws` (all `ws` commands
share one browser session; `WS_SESSION=name` gives a shell its own, and a Pots bot's child gets its own by itself) and Agent-tab runs use `agent-<run id>`. Tabs are
capped per client (`BROWSER_MAX_TABS`, 5) and in total (`BROWSER_MAX_TABS_TOTAL`, 12); a client's tabs close after
15 idle minutes. `new_tab(isolated=true)` opens a clean browser with no logins or cookies (compare prices logged
out). `state(query="how do I pay")` returns the elements most about a question, ranked by the local reranker.
`read` also works on a tab showing a PDF (scanned pages are OCRed). `scroll(x, y, amount)` turns the mouse wheel
at a point (a map or inner list); `modifiers="Control"` zooms. `block("ads images")` skips trackers and images
(faster, fewer tokens); `emulate("tz=Europe/Paris lang=fr-FR geo=48.85,2.35")` changes what a page sees. A server can
limit the sites the tool visits with `BROWSER_ALLOW_HOSTS` / `BROWSER_DENY_HOSTS` (comma-separated, subdomains
included). Scroll, hover-free waits and other actions that cannot change the page skip re-reading it.

Saved logins: `uv run setup_cli.py login-save SITE` stores a username and password (macOS Keychain, or
`state/credentials.json` 0600 on Linux). In the browser, `{{username}}` and `{{password}}` are replaced by the
server: only on that exact host (save the sign-in page's host, e.g. `accounts.google.com`; `*.example.com`
covers subdomains), over HTTPS, into a form that posts to the same site, and a password only into a password
field. `login` signs in on the current page with one call; a sign-in page says whether a login is saved. The agent never sees a password: it is scrubbed from every answer, error and log.
`logins` lists the saved sites. Passwords the agent is given by the user are typed with `secret=true`
(`BROWSER_SECRETS=ask` makes those ask first; card numbers always ask).

Safety: clicking or pressing Enter on something that submits, buys, pays, orders, posts, sends, deletes, books,
etc., Enter in a chat box or Ctrl/Cmd+Enter (sends a message), opening such a link in a new tab, accepting a
dialog whose text sounds consequential (each dialog: an accept armed for one never covers another), a card
number, an upload, and a script (shown in full, unless Chrome itself proves that it only reads) always ask you first: a native macOS Allow/Deny
dialog (Deny by default, 90 s timeout), or on a server an Allow/Deny card on the search page (180 s, also
announced over Telegram when `TELEGRAM_NOTIFY_CHAT_ID` is set). `BROWSER_CONFIRM=always|consequential|never` (default consequential; `never` covers only the owner's agents, other profiles are always asked). `BROWSER_OFF_LIMITS` is a pattern of steps no agent may ever take

**The door** (`door.py`, `BROWSER_DOOR=owner,wife`, off by default): instead of asking by the name of a button, Chrome holds every request that writes something (POST, PUT, PATCH, DELETE, a form that puts
its answers into an address) from the tabs agents work in, also from frames, workers and new windows, and whatever a script sends. `GET /ui/api/door?wait=20` with the person's own token gives the questions (the request,
the page around it, which of the answers on it leave, the agent's last step) and what became of those let out; `POST /ui/api/door {"id", "allow", "why", "final", "watch"}` answers one. An agent's token can do neither. Nobody
there, or no answer in 45 seconds: it doesn't leave, and the agent is told. The person's own clicks go at once. Captchas and plain visit counters pass; a counter that carries the person's details is dropped. Not seen: WebSocket
messages, and data in the address of a picture. Check: `python tests_data/door_check.py`.
(on "ADDRESS ACTION"); `linkedin-send` in it stands for LinkedIn's Send button, its message box and scripts that could press them. The person can stop every agent in their browser at once and let them go on later (`/ui/api/signin`, `{"type": "hold", "on": true}`; `/ui/api/driving` says who has it); it
lets go by itself 30 minutes after their last touch. A page's
own text is never typed into a password field, and a click whose target is covered by a banner is refused
instead of hitting the banner (`force=true` clicks by script). Every action is logged to
`state/browser-actions.jsonl` (secret values never). Navigation is SSRF-checked and paced per host. Drop the tools with `MCP_TOOLS` if not wanted.

### Getting past network blocks (a free exit) and mirrors
Some sites are cut at the network level (an ISP blocklist: the connection never opens, or a filtering proxy swaps the
certificate). A browser on the same network can't help; a second route out does. `egress.py` tries, for a host that can't be
reached directly: **your own exit** (`EGRESS_PROXY=socks5h://127.0.0.1:1081`), then Tor. A host that needed an exit goes straight
to it next time, and the `via` line says `+exit` or `+tor`. YouTube transcripts use the same exits when YouTube blocks this
machine's address for captions, which it does to most servers.

The exit is an SSH tunnel to a VPS you already have (an Oracle free-tier instance works): free, and the same on every OS
because they all ship `ssh`. `deploy/egress/exit-server.sh` (on the VPS, as root) creates a user that can do nothing but open
web connections: its key allows port forwarding only (no shell, no commands), and a firewall chain rejects everything else that
user tries (the VPS's own services, SearXNG, Chrome's debug port, private and cloud-metadata addresses, every port but 80 and
443). `deploy/egress/install.sh <vps-host> [ssh-port]` (macOS/Linux) or `install.ps1 -VpsHost <host>` (Windows) generates a key,
prints the line to give the VPS, and installs the tunnel as a login service. Then add `EGRESS_PROXY` to `.env` and restart.
A second VPS can be a second exit: comma-separate them.

**Sites that stop a browser from a data centre** (Indeed, Glassdoor, JobStreet): `CHROME_EXIT_SITES` leave through `CHROME_EXIT`, SOCKS ports
tried in order. `deploy/egress/tailscale-exit.sh` (on the server) makes the owner's own phones and computers that way out: any
device of their tailnet that offers itself as an exit node (Android, iPhone, Mac, Windows, Apple TV), one at a time, checked every minute, the next one taking over.
`deploy/egress/home-exit.sh` does the same with one Mac and ssh, without Tailscale. Application forms weigh a data-centre address against the applicant:
`CHROME_HOME_SITES` leave through `CHROME_HOME_EXIT` (the owner's own devices) or not at all.

Mirrors: `mirrors.py` keeps seed domains per site and refreshes them from Prowlarr's indexer definitions and the SLUM uptime
monitor. LibGen answers plain HTTP clients with an nginx stub, so `net.html_page` reads it with the stealth browser, and files
are saved through the browser too (`media_dl._browser_file`). `CONSENT_DISMISS=0` stops page reads from pressing a cookie
banner's "reject / necessary only" button.

### Mirrors are kept working every day
Sites whose domains keep changing (LibGen, Anna's Archive, Z-Library, 1337x, LimeTorrents, TorrentGalaxy, Torlock, YTS, Nyaa,
EZTV, AudioBookBay) are swept daily by `mirror_sweep.py` (run from `deploy/update.sh` on every server; by hand:
`uv run mirror_sweep.py [site...]`). For each site the candidates are the saved list, the seeds in the code, Prowlarr's indexer
definitions, the SLUM and annas-archive.info uptime monitors, and a web search for "<site> mirror / proxy" (only hostnames
containing the site's name). Each is tested with the site's own reader and a real query, so a parked domain or a clone that only
answers HTTP 200 never counts. Working domains go first, fastest first; one bad night never empties a list; a non-seed domain
that failed every sweep for 14 days is dropped. Report: `state/mirrors-report.json`. `UPDATE_MIRRORS=0` skips it.

### Browser: JavaScript, DevTools, forms and uploads
`browser` gives an agent a real Chrome. Beyond open / state / click / type / scroll / `form` (several fields at once) /
`upload` / `login` (a saved password, filled server-side) / `handoff` (the user does a captcha):
- `eval code=...` runs JavaScript in the page or on an element (`this`). `network` / `request` show the page's API calls.
- `cdp value=Domain.method code='{"param": 1}'` is a raw DevTools Protocol call (DOM, CSS, Emulation, Accessibility...).
  Refused: cookie reads/writes, closing tabs or the browser, navigation (use `open`, which checks the address), Fetch,
  Runtime.evaluate, security settings.
- `inject code='script'` runs before the page's own scripts in every new document of the tab (patch an API, stub a check);
  `code=off` removes it. There is no `<html>` yet at that moment: use `DOMContentLoaded` for DOM work.
- `rewrite code='{"match": "*/api/items*", "find": "sold out", "replace": "in stock"}'` changes what the page receives
  (also `status`, `body`, `headers`, `block`, `regex`; a list of rules; `off`). Only matching requests are paused; if anything goes
  wrong the original response goes through.
- `eval`, `cdp`, `inject` and `rewrite` share one switch, `BROWSER_EVAL`: `ask` (default: the user sees each call and approves
  it), `allow`, `off`. They are as powerful as each other (a script can click anything), so `allow` means you trust the page.
- `upload ref path`: the path is a file in your home folder, or an `https://` link to one (for a server that can't see your
  disk: a resume in cloud storage; public addresses only, 25 MB, kept an hour). If `ref` is an "Attach" / "Upload resume"
  button, the hidden file input next to it is found.
- Applying: open the posting (`jobs_search(url, follow=true)` finds the company's own), `form` the fields, `upload` the
  resume, `login` where an account is needed (Workday wants one per employer), then the submit click asks the user. Tested on a
  real Greenhouse application (fields filled, file attached, not submitted) and on test endpoints (submitted).

### Learning a site's API
Most pages get their data from an API of their own. `site_api` finds it from one use of the page and calls it directly from
then on: a call takes about 0.5-5 s, returns clean rows, and needs no clicking. On the command line:

```bash
ws api learn "https://shop.example/search?q=lamp" --want "Red lamp" --want "499"   # texts of one item, as the page shows them
ws api save search --request 12 --test q=chair                                     # 12 = the number learn gave
ws api search q=desk page=2 -n 50                                                  # any agent, any day
ws api                                                                             # what is saved; show / check / remove NAME
```

- **learn** opens the page in the agent Chrome (or, without a URL, reads the page you have been using, with everything a search,
  a scroll or "Load more" brought) and ranks its requests by how much of the screen they hold. Data inside the page's own HTML
  (`__NEXT_DATA__`, JSON-LD, `window.X = {...}`) counts too. It shows the evidence, the parameters and a sample row; the agent picks.
- **save** keeps nothing until the request has answered again with the page's own values *and* with a different value (`--test`).
  It also finds paging (even when the page never sent a page number), and the cheapest way that works: `plain` (HTTP, no browser), `page` (sent from a background tab of the
  site, with its login) or `listen` (opens the page and reads its own answer, for signed requests).
- **Tokens are never saved.** A login token or CSRF value is marked and taken fresh from the page at each call. A key is stored
  only when a clean, signed-out browser is given the same one, which makes it the site's public key.
- **Reads only.** A request that changes something is refused; one that can't be told is never sent, only listened to. A site that
  answers 429 is left alone for as long as it asks.
- A saved API that stops working says so and how to learn it again (`check` tests one). `fetch_page` and `browser(action="open")` on a
  site with saved APIs end with a tip naming them. They are files in `state/site-apis/` (one folder per profile), readable by you only.
- **Limits:** a site that asks for its data from a web worker (AniList) shows no request to learn from; a page whose first results
  come ready-made in the HTML (Unsplash) needs "Load more" or a scroll first. `site_api.py` runs the calls, `site_apis.py` holds the rules.

### Making it easy for agents
Measured on real agent sessions (~1,700 calls): 88% were `web_search` or `fetch_page`; `prices`, `reviews`, `jobs_search` and
`live_data` were almost never called, and a third of the failures were client timeouts. So the tools every agent does call do more:
- **Pointers.** A `web_search` question a purpose-built tool answers better ("cheapest...", "is X a trusted seller", "jobs", "share price")
  ends with a one-line `Tip: reviews(...)`; a store product page ends with `prices(...)` / `reviews(...)` (`hints.py`; only enabled tools, never on a plain question).
- **Page facts.** A store product page starts with `PAGE FACTS`: price, stock, seller, who fulfils it, rating, the seller's profile link (JSON-LD
  and the Amazon buy box). An Amazon seller profile (`/sp?seller=`) gives its rating, legal name, and how many complaints are struck through
  because Amazon fulfilled the order (`product_facts.py`).
- **A time budget.** `fetch_page` waits `MCP_TOOL_BUDGET` seconds (50; MCP clients give up near 60). A slower read isn't thrown away: it
  finishes on the server, and the answer says to call again with the same arguments in ~30 s for the cached page.
- **Out-of-range numbers are clamped**, not rejected (`max_chars=400` -> 500, `num_results=25` -> 20): a rejection costs the agent a turn.
- **Gate pages are not answers.** Noon's "Powered and protected by", Amazon's "Continue shopping" (EN/AR), a store's `{}` in place of a page: the next step up is tried and none of them is cached.
- **A client that shows only a short description** (pi's `exposure: "codemode"`) should list `prices`, `reviews`, `jobs_search`, `live_data`, `social_fetch` and `browser` in it:
  the routing text in the server's own instructions isn't shown there. And in codemode scripts, `await main()`: a bare `main();` returns empty in 0.1 s.

### Reading whole lists (`social_fetch`)
Feeds, grids and saved lists load more as you scroll, and many unload what scrolled away (Instagram keeps ~50 posts in the page,
X about 10), so reading a page once after scrolling returns only its last screens. `social_fetch(target, num_results=N)` reads
after every scroll and merges (`harvest.py`): items are kept once, in page order, and the loop ends for a stated reason, which the
last line says: `(164 items: the whole list...)`, `(450 items, as requested; more exist: ask for a larger num_results)`, or a time
budget / scroll limit. The wheel is turned like a person would, 1.4-2.6 s apart; nothing is clicked. A list that loads slowly
isn't mistaken for the end: the end is "at the bottom with nothing new for 18 s". About 2.5 items a second; the budget is
`60 + 0.8 s` per item up to `SOCIAL_MAX_SECONDS` (600).

| Where | What is read |
|---|---|
| Instagram | a profile's whole grid, `user/reels`, `user/tagged`, `explore/tags/x`, **saved**: `user/saved` lists the collections (name + URL) then every saved post, `user/saved/<name>/<id>` is one collection (post link, kind, view count, caption) |
| YouTube | a playlist or channel (public: yt-dlp pages it all), **Watch later, Liked videos, private playlists and the saved-playlists library** (`youtube.com/feed/playlists`) in the signed-in Chrome |
| X | a profile beyond ~20 posts, **bookmarks** (`x.com/i/bookmarks`), likes, replies, lists, in the signed-in Chrome |
| Reddit | feeds, search and every comment of a thread, scrolled and merged (was: 4 scrolls) |
| Bluesky, Mastodon, Telegram, Tumblr | the API's cursor / `max_id` / `?before=` / `page/N` followed to the limit; replies of a post at every depth |
| LinkedIn, Facebook, Quora, Threads, Instagram post comments | the page text scrolled and merged (posts of a company, an activity feed, every answer) |
| Pinterest, TikTok | a board's pins, a profile's videos (Pinterest needs its login in the agent Chrome; signed out only the feed's latest ~25) |

Limits: replies under a comment ("View all N replies") stay collapsed (open them with the browser tool); a site that
rate-limits is slowed by the pauses, not tricked; `num_results` goes to 2000.

### Job boards, company career sites and applying
`jobs_search` covers these sources (`sources=[...]`; the default set is the keyless public ones). A group name works too:
`india`, `internships`, `freelance`, `aitraining`, `experts`, `bounties`, `nontech`, `remote`, `startups`, or a country code (`uk`, `us`, `ae`, `sg`, `ch`, `au`, `fr`).

| Kind | Sources | How it is read |
|---|---|---|
| Big boards | `linkedin`, `naukri`, `indeed`, `glassdoor` | the data the site itself loads first (LinkedIn's guest job API, Naukri's search JSON, Indeed's embedded results, Glassdoor's page data), the page layout as a fallback; LinkedIn tries the signed-in view first. Rows carry salary, experience, skills, type and posted age |
| Indian boards | `foundit`, `shine`, `hirist`, `iimjobs`, `apna`, `timesjobs`, `unstop`, `internshala`, `internshala_internships` | public JSON APIs and page data, no login |
| Country boards | `reed` (UK), `dice` (US), `bayt` (UAE), `naukrigulf` and `gulftalent` (the Gulf), `jobstreet` and `mycareersfuture` (Singapore), `seek` (Australia), `jobup` (Switzerland), `hellowork` (France) | public APIs and page data; Bayt and HelloWork from the page cards (nothing structured there) |
| Freelance and contract | `upwork`, `freelancer`, `truelancer`, `alignerr` (paid AI-expert work); `guru` by name | Freelancer's REST API (the role is matched to its skills), Truelancer and Alignerr page data, Upwork's job tiles (no structured data there); rows carry the budget or hourly rate. Sites whose own search is loose keep only gigs that name the role |
| AI-training work | `aitraining` (open roles on 65 platforms: Mercor, micro1, Handshake AI, Alignerr, Turing, Outlier, Invisible/Meridial, Mindrift, Braintrust...), and `micro1`, `handshake`, `mindrift`, `braintrust`, `mercor` for one platform | aitraining.jobs's public read-only MCP server (the platforms' own boards, read hourly; CC BY 4.0, no key), so we don't crawl those sites. Rows carry the advertised hourly pay; a place narrows to roles open in that country |
| India's non-tech boards | `urbanpro` (tutoring and training categories with their indicative monthly earnings per subject and city), `proz` (translation and interpreting jobs: title, language pair, field, deadline) | UrbanPro's category pages (jobs.urbanpro.com) and ProZ.com's public job list. TeacherOn needs a tutor login, Superprof's bot wall holds, Pepper Content and Gengo have no public listing (a form and a dashboard) |
| Expert-network projects | `maven` | Maven's public Open Projects feed (RSS). GLG, AlphaSights and Guidepoint publish no open projects: their work comes by invitation |
| Competitions and bounties | `kaggle` (official API; needs your Kaggle token: `KAGGLE_API_TOKEN` or `~/.kaggle/access_token`), `opire` (public bounty API) | Algora is not a source: it stopped open-source bounties in 2025-26 and now lists only completed ones |
| Remote boards | `weworkremotely`, `workingnomads`, `jobicy`, `remotive`, `himalayas`, `remoteok`, `arbeitnow` | public feeds |
| Startups and global | `ycombinator`, `workatastartup` (YC), `wellfound`, `remoterocketship`, `builtin`, `fourdayweek` | public pages and JSON |
| Companies' own boards | `ats` (130+ companies on Workday, Greenhouse, Lever, Ashby, SmartRecruiters, Workable, Oracle Cloud HCM), `companies` (finds more such boards for the role by web search and remembers them in `state/jobs-companies-found.json`), `hn` | the applicant systems' public APIs |

Why the order "API, then embedded JSON, then page layout": a site's redesign changes class names and layout often, its data
rarely. Readers that depend on the layout are the fallback, and `jobs.health` catches them when they break. Not covered (with
the reason in the module docstrings): Cutshort, Instahyre and AmbitionBox jobs (nothing without a login or a bot check),
Freshersworld, NCS (encrypted API), StepStone/Totaljobs/CV-Library, the German Federal Employment Agency (down when tested),
Japan's boards (bot walls), InfoJobs Italy (closed), Canada's Job Bank and Eluta; Toptal (no public listings: it matches
screened freelancers to clients), Braintrust, Contra, Turing, Mercor, Arc.dev and Topcoder (login or app-only listings).

**Salaries:** `jobs_search(company="Flipkart", query="data scientist", salary=true)` (or `ws jobs "data scientist" --company
Flipkart --salary`) gives levels.fyi total compensation (in USD, mostly tech) and AmbitionBox India CTC, each with its median,
percentiles and number of salaries. Without a company (`ws jobs "data science mentor" --salary`): what independent
work pays: Topmate's real 1:1-call prices in India for the matching service (median, middle half, calls, experts) and
AI-training hourly pay by kind of work. Contra (0% commission) has no public job list; its official MCP server
(OAuth) is the way to read and draft there.

**Interviews:** `jobs_search(company="Flipkart", query="data scientist", interviews=true)` (or `ws jobs "data scientist"
--company Flipkart --interviews`) gives candidates' write-ups from AmbitionBox and Glassdoor: rounds, questions asked,
difficulty, result and date, the role's own first; plus AmbitionBox's HR questions and the questions asked for the role
at other companies (labelled). Glassdoor is read in the agent Chrome and blocks datacenter addresses (it says so).

**New postings as alerts:** `watch(action="add", kind="jobs", query="data scientist, Bangalore, linkedin naukri")` checks
the boards (or groups: `india`, `uk`, `remote`, `freelance`...) every 6 hours and raises an alert for each posting from
the last 3 days it hasn't seen; the first check records the baseline.

`posted_within=1` means the last 24 hours, `sort="date"` newest first (re-sorted by posted age, which is "8 minutes ago" on
LinkedIn and "Just now" on Naukri; a board that shows no age says "within 1 day" or nothing: nothing is invented), `page` goes
deeper.

**One job in full:** `jobs_search(url=...)`: description, salary, experience, applicants, skills, requisition number. For
a posting on Workday, Greenhouse, Lever, Ashby, SmartRecruiters, Workable, Recruitee or Oracle Cloud HCM it comes from the
system's own API, complete; any other careers page is read through the schema.org `JobPosting` data it carries for Google
Jobs. `fetch_page` and `browser` open on a job page add a one-line pointer to `jobs_search`. **To the company's own posting:** `jobs_search(url=<LinkedIn/Naukri/Indeed/... job>, follow=true)` also looks for the
company's original: a link inside the description, the same title on the company's public board, then a web search (only
results on an applicant system or the company's own domain, with a matching title). When it finds one on a known system it reads it
too, with the `apply:` link. **One company's board:** `jobs_search(company="Nvidia" | "https://x.wd5.myworkdayjobs.com/Site",
query=..., posted_within=...)`; any Workday, Greenhouse, Lever or Ashby careers URL works, and the registry names 130+ companies.

**Applying** is the browser tool: `browser(action="open", url=<the posting>)`, `form` / `fill` / `browser_upload` for the
resume, `login` with a saved login for the sites that need an account (Workday asks for one per employer). The
aggregators' own "Apply" and "Apply on company website" buttons are never pressed by `jobs_search`: on LinkedIn that records an
application click (and can share the profile) on the user's account. Pressing them, and submitting any application, goes through the
browser tool's approval gate: the user sees an Allow/Deny each time.

Sign-ins: LinkedIn's signed-in view needs one (without it the guest API answers); Naukri and Indeed work signed out, and signing in
(`uv run setup_cli.py connect chrome:naukri`, `chrome:indeed`) is what shows personalised results. `setup status` shows
which are signed in. LinkedIn is capped at `LINKEDIN_DAILY_PAGES` (120) page views a day so the account isn't flagged.
Wellfound, Instahyre (signed in), Cutshort and any other site open in the agent Chrome with the browser tool; they have no dedicated source.

Is it still working? A site changes its markup now and then, and a board then returns nothing or half a job. `capability.py`
runs `jobs.health(board)` for every board: a search must return 3+ rows with title, company and link, those that carry a date must include
recent ones, and the first job must open in full. The daily update (`deploy/update.sh`) runs it and raises a health alert on a failure.
`JOBS_HEALTH_BOARDS=naukri,indeed,foundit` limits which boards are checked (set it on a server that has no LinkedIn login).
Run one by hand: `uv run python -c "import asyncio, jobs; print(asyncio.run(jobs.health('naukri')))"`.

### Personal accounts (read-only)
`personal(source=...)` reads the user's own data. `gmail` (`query` searches, `item` reads a thread), `calendar` and
`drive` (`item` reads a file) go through Google's official Workspace
CLI (`gwscli`, read-only scopes; it keeps the login, the server never sees a token). One-time: install gwscli, run
`gwscli auth login gmail calendar --bundle=readonly` and `gwscli auth login "drive search_files" "drive read_file_content"`
in your own terminal and allow access in the browser. `chrome_history` and `bookmarks` read copies of
Chrome's History and Bookmarks files (never cookies or saved passwords). Every result is wrapped in
`--- personal record (untrusted content) ---` markers, and reading mail from outside senders asks the user first.
These tools are on for every agent; `MCP_PERSONAL=0` leaves them out unless `MCP_TOOLS` names `google` or
`chrome_history`. `whatsapp` (no query: the chat list; `query`: search; `item`: one chat) reads a local mirror kept by `wacli` (pinned 0.26.1, always run `--read-only`; pair it once with `wacli auth --history-days 30 --history-max-per-chat 200` and refresh with `wacli sync --once`). `telegram` (same arguments) uses a Telethon user session (`uv run setup_cli.py telegram-login`; session in `state/` at 0600). Both are unofficial clients with account risk (WhatsApp ban, Telegram ToS grey zone): read-only, paced, and they never send, join or leave. Sending stays off behind `PERSONAL_CHAT_SEND=0` and is not implemented. Slack and Notion are not built yet (`setup_cli.py status personal`).

### Profiles: one server, several people

Each person gets a profile with its own token. The token decides whose request it is, and everything that belongs
to a person follows from that:

| Own per profile | Shared by everyone |
|---|---|
| agent Chrome and every site login in it (LinkedIn, Naukri, Indeed, Glassdoor, X, Reddit...) | search providers and their monthly quotas |
| saved passwords for the browser tool, approval questions, tabs | API keys in `.env` (only the owner sets them) |
| watches and alerts, release and page watches | sources that need no login |
| Gmail/Calendar/Drive (own gwscli home), WhatsApp store, Telegram session | |
| downloads, uploaded files, screenshots, page cache, Agent-tab runs | |

The owner is the server as it always was: `MCP_AUTH_TOKEN`, `state/` and the Chrome at `CHROME_CDP_URL` (always on).
Anyone else lives in `state/profiles/NAME/` (0700); their Chrome starts on first use on a port of its own and
stops after `PROFILE_IDLE_MINUTES` (30) unused, keeping its logins. Chrome history and bookmarks and the local page
index stay the owner's. Another profile's approval questions never reach the owner's Mac dialog or Telegram bot.

```sh
uv run setup_cli.py profile-add NAME --message /tmp/NAME.md   # token printed once (only its hash is kept), and the
                                            # onboarding message for their agent; works without a restart
uv run setup_cli.py onboarding /tmp/me.md   # the same message for the owner's own computers (MCP_AUTH_TOKEN)
uv run setup_cli.py profile-list | profile-token NAME [--message F] | profile-remove NAME [--delete-files]
uv run setup_cli.py --profile NAME CMD      # any setup command, for that person
uv run setup_cli.py agent-token NAME        # a token for that person's agent (or owner's), printed once
```

**An agent of its own token.** Whoever has a person's token is that person: it answers approvals and works the sign-in page.
An agent that runs on its own (a server, a schedule) gets an agent token instead: the same browser, logins and state, but it
can't answer an approval, use the sign-in page, set keys, start agents, read personal mail and chats, or upload anything but
its own files.

**Onboarding:** `deploy/ONBOARDING.md` is the one message every person's agent gets, with `PUBLIC_URL` and their token
filled in. It has the agent install `ws`, open the sign-in page for every site login, push the browser history
(`ws history push`), connect Google read-only, and use approvals; it stops at every step only the person may do.

**Google (Gmail, Calendar, Drive), read-only, per profile:** gwscli on the server (`/usr/local/bin`), its login kept
in the profile's own home. The person makes a free Desktop OAuth client in their own Google account, sends its JSON
with `ws files put`, and `setup connect google_account` opens Google's consent page in their server Chrome (the
callback is that Chrome's own 127.0.0.1, so no SSH). On a Mac server only the owner can (gwscli uses the Keychain).

**Browser history:** `ws history push [--days 365]` on the person's computer sends a slim copy (address, title,
visits) of Chrome, Brave, Edge and Chromium history plus bookmarks to their profile; `personal chrome_history` and
`bookmarks` read it. WhatsApp and Telegram stay the owner's (their logins are terminal-only).

**Signing in:** `PUBLIC_URL/signin?token=TOKEN` shows the person's own agent Chrome in their own browser (pictures of
one tab, with clicks, typing, keys and scrolling sent over DevTools; no VNC, and nobody else's Chrome). They open a
site, sign in, and pass any 2FA or captcha there; their agents then use those logins. `browser(action='handoff')`
and `setup connect` point them to the same page.

**Files:** the server can't read a person's laptop, so `ws browse upload REF ./resume.pdf` sends the file first
(`/ui/api/files`, 25 MB; nginx needs `client_max_body_size` above that) and `ws files` / `ws files get NAME` lists
and fetches what their downloads saved.

### Setup and accounts
`uv run setup_cli.py` walks through what is not set up yet, most valuable first. `setup_cli.py status [--json]`
lists every optional key, local service, AI model, agent-Chrome site login and personal account with its status
(ready / needs_key / needs_login / waiting_for_user / broken), what it unlocks and where to get it.
`set-key NAME` stores a key in `.env` without echoing it; `open-chrome <site>` opens a site's login page in the
agent Chrome; `doctor` re-checks everything. Agents use the same core through `setup(action="status"|"connect"|"test")`, always on: they relay login pages and sign-up links to the user and never handle passwords.

## Search page

In HTTP mode the same server also serves a search page for people at `http://127.0.0.1:8765/`.
The tools merge their sources into one answer for an agent; the page shows what every source
returned on its own, as each one finishes, next to the merged list. Dark by default, light when
the system asks for it. Its look is documented in `DESIGN.md`.

- **Tabs.** Web (any SearXNG category: general, news, images, videos, science, IT, files, music,
  social media; options for time, language, safe search and result page), News (SearXNG's news
  engines and Google News, inside a past day/week/month/year window, with a coverage-trend
  checkbox from GDELT), Papers, Knowledge, Media (movies, TV, books, anime, games, torrents…),
  Social (a post URL, handle, `r/name`, `u/name` or `search: words`, with the subreddit order and
  post count) and Live (pick a kind, then a query: the same twelve kinds as `live_data`). Social
  and Live show the tool's text answer, as the tools return it. Tabs and sources are discovered
  from the server, not hard-coded.
- **Status strip.** One channel per source: a status light, name, result count, time and a meter
  scaled to the busiest source. Pending sources pulse, empty ones show a hollow light, and a summary
  reads "N of M sources answered · results · seconds". A source that failed ("google: Suspended:
  CAPTCHA", "duckduckgo: timeout") or is being skipped for failing repeatedly is folded into one
  "N failed" line with its reason; it opens by itself only when nothing came back. Click a channel
  to show only that source.
- **Pick sources.** Choose which sources to ask (`s`); the choice is remembered per tab and category.
- **Merged or by source.** Merged is the tool's own merge. For Media that means quality grades,
  fake and cinema-recording warnings, and near-duplicate releases shown once; a film with nothing
  downloadable offers the year-less and alternate-title searches as buttons. By source puts each source's
  panel one under the other.
- **Filter and sort** without searching again: text, minimum seeders, resolution, hide cinema
  recordings or flagged results; sort by seeders, size, date or title.
- **Reader panel.** Read a page or PDF as clean text (same fetching as `fetch_page`) in a side panel
  with a serif body, a byline and styled tables and code. On screens 1200px and wider the page
  makes room beside it; on narrower ones it covers the page.
- **Downloads tray.** Copy a magnet (with public trackers added, so any torrent client finds peers),
  or download a torrent, book or video/audio (same as the download tools). Each job shows in the tray,
  opened from the header button, with its progress bar (a real fraction when the tool reports one),
  the folder it saves to with a copy-path button, and **Cancel** while it runs (a partial file may
  be left behind) or Dismiss when it ends; "Clear finished" empties the list.
- **Keyboard.** `/` focus the search box, `j`/`k` next and previous result, `Enter` open, `r` read,
  `d` download, `c` copy magnet or link, `s` choose sources, `?` list the keys, `Esc` close the
  reader, tray or menu.
- Searches go into the address bar, so back/forward and bookmarks work.
- **A site that won't open** (The Pirate Bay, 1337x, LimeTorrents…) is usually blocked by your
  ISP's DNS, which the server gets around via Tor but your browser doesn't. Use Read to see the
  page through the server, or turn on encrypted DNS: Chrome → Settings → Privacy and security →
  Use secure DNS → Cloudflare (1.1.1.1).

It answers only as `127.0.0.1`/`localhost`, and its API calls need a header a cross-site page
can't send without a CORS preflight, which these routes never answer, so a web page you visit
can't make your server search or download things.

The **Agent** tab is a chat: the message box continues the open conversation (the model gets every earlier
turn, tool results included), and each reply shows its work in order as it happens: the model's thinking
and words, then every tool call with the first lines of its result (click it for the arguments and the whole
result), then the answer. The page follows the reply down unless you scroll up to read. A message sent while
the agent works is queued and goes out as the next follow-up when the answer is done (**Edit**, remove, or
**Send now**, which stops the current run first; **Stop** keeps the queue waiting). **Retry** on the newest
answer asks the same question again from the same point and deletes the old answer, so it never comes back
as context. Chats are listed on the left, one per conversation; **New chat** starts fresh.
A run cut off part-way, or one that was compacted, is continued with everything it found
(`uv run agent.py --continue RUN_ID "..."` from a terminal). **Steps** sets how
many steps it may take: 8 by default, 0 for no limit (`uv run agent.py --steps N` from a terminal).
**Shell** gives the model a real bash on this Mac in a scratch folder, with `ws` on its PATH: it can write and
run code, loop over many items and look at what it saved. Keys and passwords from `.env` are not in its
environment, and a command is stopped after 15 minutes (`shell_timeout`). **MCP tools + shell** adds the same
shell beside the MCP tools. `shell: ws` in agent.yaml limits it to ws commands, for very small local models. The context
budget is the model's own (pi's record for a cloud model: 1M tokens for glm-5.3-flash, 128K for a plan model pi
doesn't know; llama-server's `-c` for a local one; 8K only when nothing is known), and old tool results are dropped from the model's
context once it is three-quarters full, so long runs keep going.

Restart the server with `deploy/restart.sh`: it waits (up to 30 minutes) until no agent run, download or
tool call is in progress, since a restart ends them; `--now` restarts at once. The daily update job uses it.
## Wiring agents

```bash
# Claude Code (all projects), shared HTTP instance
claude mcp add -s user --transport http web-search http://127.0.0.1:8765/mcp
# or one private subprocess per session
claude mcp add -s user web-search -- ~/.local/bin/uv --directory /path/to/web-search-mcp run server.py
```

pi (`~/.pi/agent/mcp.json`), Cursor (`.cursor/mcp.json`) and Codex (`~/.codex/config.toml`)
take the same URL, or the same command and args.

## Testing

The job-board and review tests run on made-up pages (`tests_data/made_up.py`, `tests/made_up_reviews.py`). Never commit a page
saved from a real site: it carries that site's keys, session ids and the address of whoever saved it.

```bash
uv run test_stack.py                      # every group, local providers only, no paid quota used
uv run test_stack.py --paid               # also exercises the cloud providers
uv run test_stack.py media_tests fetch_tests   # only the named groups
```

Groups: `unit_tests`, `search_tests`, `paper_tests`, `fetch_tests`, `reddit_tests`, `social_tests`,
`download_tests`, `discover_tests`, `llm_tests`, `research_tests`, `degradation_tests`,
`media_tests`, `media_quality_tests`, `data_tests`, `usage_test`, `transport_stdio`,
`transport_http`, and `download_sources_tests` (torrent and subtitle sites, share links, partial torrents, resumed files: offline).
Tests hit the live network and run on a copy of `state/`, so your mirrors,
cookies and snapshots are untouched.

`eval.py` measures answer quality on public benchmarks, graded by an LLM judge: SimpleQA short
facts through `web_search(answer=True)`, FRAMES multi-hop questions through `deep_research`.
A fixed seed picks the same questions every run, so scores compare across changes; per-question
results go to `state/eval/`.

```bash
uv run eval.py simpleqa 50
uv run eval.py frames 20
```

## Design notes

- Where things live: `server.py` registers the tools; `surface.py` the merged tools (`download`, `transcript`,
  `prices`, `watch`, `setup`, `personal`, `browser`); `site_api.py` the learned site APIs; `websearch.py` the web_search pipeline; `fetch.py` the
  page fetcher; `net.py` the one HTTP client every source uses (public-address checks on every redirect,
  politeness, Tor fallback, bot-check solving through `solver.py`); `media.py` routes a media search to
  `media_sources.py`, `torrent_sites.py` and `subtitles.py` (one function per site; `debrid.py` for torrents through a service), filters and orders the rows with `media_rank.py`, and
  `media_dl.py` downloads books; `ui.py`/`ui.html` the search page, which calls the same functions as the tools
- Memory: the idle HTTP server uses about 76 MB (Python and the MCP libraries are ~70 MB of that). PDF
  reading (pymupdf), yt-dlp, page extraction (trafilatura) and torrent-name parsing (RTN) load on first use.
  The two small models (the reranking cross-encoder and tool search's embedder, ~250-350 MB together while
  in use) run in a separate worker process, `rerank_worker.py`, which exits after 10 idle minutes: memory
  freed inside a long-lived Python process is never returned to the system, an exited process's is.
  A restart waits at most 5 s for open client streams, so an old process never lingers beside the new one.
  All requests share one reranking model, one at a time; a request that waits over 6 seconds for it is ranked by keywords (BM25) instead.
- Provider order, monthly limits, merge set: `config.json`
- Usage ledger: `state/usage-YYYY-MM.json`
- SearXNG binds to loopback only, JSON API enabled, limiter off
- Add a search provider: write `async def search_x(...)` in `providers.py`, register it in
  `REGISTRY`, add it to `config.json`

## License

MIT, see `LICENSE`. Dependencies keep their own licences; PyMuPDF (PDF reading) is AGPL-3.0 or commercial.
