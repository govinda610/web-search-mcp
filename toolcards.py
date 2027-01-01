"""Tool cards and tool search, for agents that cannot afford 40 tool schemas.

A card is a short, fixed-shape description of one tool (about 100-180 tokens, against 250-600
for its JSON schema). It is generated from the live tool registry (name, docstring, parameters),
plus a few hand-written lines per tool in META: a short purpose, keywords people use when they
need the tool, a returns line, one example, and what to use instead in the confusable cases.

`find(need)` ranks the cards with BM25 over name, purpose, argument names, enum values, group and
keywords. BM25 is plain stdlib; see toolsearch_eval.jsonl and test_stack.py for its measured accuracy.
"""
import json
import math
import os
import re
from collections import Counter

STOP = {"a", "an", "the", "of", "to", "for", "in", "on", "at", "by", "is", "are", "be", "do", "does", "i", "me", "my", "we",
        "you", "it", "and", "or", "with", "from", "that", "this", "what", "which", "how", "can", "could", "would", "should",
        "please", "want", "need", "find", "get", "tool", "use", "using", "about", "any", "some", "http", "https", "www",
        "com", "org", "net", "tell", "did", "will"}
# NOTE: "find", "get", "need", "use" are stop words: every need contains them, so they separate nothing.


def stem(word: str) -> str:
    """Tiny suffix stripper so "reviews", "prices" and "watching" match review, price and watch."""
    if len(word) > 5 and word.endswith("ing"):
        return word[:-3]
    if len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "ws")):
        return word[:-1]
    return word


def tokens(text: str) -> list[str]:
    text = re.sub(r"https?://(?:www\.)?([\w.-]+)\S*", r" url \1 ", text.lower())  # a link: the word url + its site
    words = re.findall(r"[a-z0-9]+", text)
    return [stem(w) for w in words if w not in STOP]


# name: (short purpose in 6 words, keywords, returns, example args, optional "not for" hint)
META: dict[str, tuple] = {}
META.update({
    "web_search": ("Search the web for anything", "who what when where which why how built invented founded fact facts famous meaning definition google look up lookup general question topic answer information who why explain explanation history overview learn guide compare best tutorial genuine first-hand honest experiences real opinions",
                   "numbered results: title, url, date, snippet", {"query": "uv vs poetry python"},
                   "recent events: news_search; reviews: reviews; forum threads by URL: social_fetch"),
    "similar_pages": ("Find sites like a given URL", "alternatives alternative resemble resembles related competitors similar like this site pages",
                      "numbered results like web_search", {"url": "https://linear.app"}, ""),
    "news_search": ("Recent news articles on a topic", "latest newest developments updates breaking headlines today yesterday this week happened happening recent events articles press coverage announced announcement announcements reports report reported morning earthquake disaster news",
                    "articles: title, source, date, url", {"query": "ISRO launch", "recency": "week"},
                    "background or how-to, not news: web_search"),
    "image_search": ("Find pictures and photos", "pictures photos images pics wallpaper logo diagram illustration icon screenshot",
                     "image results: page title, page url, image url", {"query": "red panda"}, "searching with a picture instead of words: reverse_image_search"),
    "reverse_image_search": ("Search with a picture: what it shows, where it appears, lookalikes", "reverse image search search by image identify this picture photo what is this where is this from who made source original of image find copies same picture duplicate stolen reused higher resolution larger version similar looking lookalike closest google lens tineye yandex fake profile photo catfish",
                             "what it shows; pages with the same picture (size, date); similar pictures", {"image": "https://example.com/photo.jpg"}, "finding pictures by words: image_search"),
    "knowledge_search": ("Wikipedia, GitHub, StackOverflow, HN and more", "wikipedia encyclopedia definition search reddit reddit forum community discussion stackoverflow stack overflow error message exception traceback segfault crash bug dataframe pandas crate github repo issues releases hacker news hackernews hn huggingface model npm pypi package library clinical trial drug openfda court case law patent openreview arxiv wikidata devdocs documentation lobsters medium substack producthunt podcasts",
                         "results per source: title, url, snippet", {"query": "ModuleNotFoundError numpy", "sites": ["stackoverflow"]},
                         "general web questions: web_search; reading one reddit thread URL: social_fetch"),
    "live_data": ("Live prices, weather, scores, flights", "flight flights cricket score scores match sports weather forecast temperature rain alerts stock stocks share price ticker quote exchange rate currency rupees dollars euro pounds convert crypto bitcoin ethereum economy inflation gdp unemployment interest rate sec filing 10-k earnings places nearby restaurants cafe spotify twitch live now current won win winner match game result annual quarterly report filing filed edgar rain",
                  "the current numbers for the kind", {"kind": "weather", "query": "Bangalore"},
                  "opinions or ratings: reviews; news about a company: news_search"),
    "jobs_search": ("Job search: LinkedIn, Naukri, Indeed, Glassdoor, TimesJobs, Internshala and other Indian boards; UK/US/UAE/Singapore/Australia/Swiss/French boards; remote, startup and freelance sites (Upwork, Freelancer); companies' own career sites (Workday, Greenhouse, Lever, Ashby, Oracle); one job in full; the company's own posting; salaries (levels.fyi, AmbitionBox); interview questions", "jobs job hiring career careers vacancy vacancies opening openings engineer machine learning ml ai data scientist developer software remote who is hiring fresh new latest posted today last 24 hours days salary experience skills apply linkedin naukri indeed glassdoor foundit shine hirist iimjobs apna weworkremotely remoterocketship wellfound ycombinator yc startup workatastartup builtin workday greenhouse lever ashby oracle company careers page internship internships freelance freelancer gig contract upwork contractor hourly ai training ai trainer rlhf annotation evaluation micro1 mercor handshake mindrift braintrust outlier alignerr turing expert network expert call consulting maven glg kaggle competition bounty bounties opire topmate mentor rates reed dice bayt dubai uae uk usa singapore jobstreet seek australia jobup switzerland hellowork france timesjobs internshala unstop salary pay compensation ctc levels.fyi ambitionbox interview questions interview experience rounds job description details of this job original posting company website apply on company site", "job lines: title, company, place, remote, salary, experience, type, posted, skills, url; with url the whole job; follow=true also the company's own posting; company= one company's board; company + salary=true what the role pays there; company + interviews=true interview questions and experiences", {"query": "data scientist", "location": "Bangalore", "sources": ["linkedin", "naukri", "foundit"], "posted_within": 1}, "company reviews: reviews kind=employer; to apply: browser open the posting's url"),
    "price_history": ("Price history and good-price verdict", "price history prices price drop lowest lowest-ever all-time low ever been cheaper wait buy now good price average highest mrp deal discount worth buying amazon flipkart croma pricehistory tracking", "store, current, lowest, average, highest, MRP, recent drops, verdict", {"product": "https://www.amazon.in/dp/B09Y2MYL5C"}, "cross-store prices now: shop_compare"),
    "shop_compare": ("Cross-store price comparison", "compare prices comparison cheapest store stores amazon flipkart croma reliance smartprix google shopping buy deal us uk india", "prices cheapest first with currency and seller", {"query": "sony wh-1000xm5", "country": "IN"}, "price history over time: price_history"),
    "gmail_search": ("Search the user's own Gmail", "my email emails mail inbox gmail message messages sent received from invoice receipt order confirmation booking ticket otp newsletter thread",
                     "threads: id, date, sender, subject, snippet", {"query": "from:amazon.in newer_than:30d"}, "web pages: web_search"),
    "gmail_thread": ("Read one of the user's mail threads", "read email open mail thread message body full text conversation reply",
                     "the thread's messages, oldest first", {"thread_id": "18c2f0a9b3"}, ""),
    "calendar_events": ("The user's calendar events", "my calendar schedule meetings meeting events appointments agenda busy free today tomorrow this week next week",
                        "events: time, title, place, attendees", {"start": "2026-12-04"}, ""),
    "drive_search": ("Search the user's Google Drive", "my drive google drive docs doc sheets sheet slides spreadsheet document file files folder resume pdf stored saved",
                     "files: id, name, type, modified", {"query": "resume"}, ""),
    "drive_read": ("Read a file from the user's Drive", "read open drive file doc sheet document contents text",
                   "the file as text", {"file_id": "1MOTx..."}, ""),
    "chrome_history_search": ("Pages the user visited in Chrome", "my history browsing history visited pages sites earlier yesterday last week that page I saw opened read before",
                              "date, title, url, visits", {"query": "uv workspaces", "since": "7d"}, ""),
    "chrome_bookmarks": ("The user's Chrome bookmarks", "bookmarks bookmarked saved links favourites favorites reading list",
                         "folder, title, url", {"query": "pytorch"}, ""),
    "alerts": ("What is new since the last visit", "alerts alert notifications new since last visit unread queue inbox updates subscribed watch subscription jobs posts releases feed downtime outage down recovered",
               "newest first, unread marked NEW, then the watchers", {"action": "list", "since": 24}, "to subscribe: alerts_subscribe"),
    "alerts_subscribe": ("Get alerts when something new appears", "subscribe alert notify watch follow track keyword new jobs hiring posts releases feed rss subreddit page changes saved search",
                         "the watcher and when it is next checked", {"kind": "hn_hiring", "query": "LLM", "interval_hours": 6}, "a film or show release: watch; a page diff on demand: page_watch"),
    "alerts_unsubscribe": ("Stop a subscription", "unsubscribe stop remove watch alert subscription cancel", "confirmation", {"watcher_id": 3}, ""),
    "whatsapp_chats": ("The user's WhatsApp chats", "whatsapp chats groups contacts conversations recent unread wa",
                       "chats: last message time, name, kind, unread", {"query": "family"}, ""),
    "whatsapp_search": ("Search the user's WhatsApp messages", "whatsapp message messages said sent texted wa chat group find search what did",
                        "messages: time, chat, sender, text", {"query": "flight tickets", "since": "30d"}, ""),
    "whatsapp_messages": ("Recent messages in one WhatsApp chat", "whatsapp latest messages in chat group conversation read recent wa",
                          "messages newest first", {"chat": "Family", "limit": 20}, ""),
    "telegram_chats": ("The user's Telegram chats", "telegram tg chats channels groups conversations recent unread",
                       "chats: last activity, name, kind, unread, id", {"limit": 20}, ""),
    "telegram_search": ("Search the user's Telegram messages", "telegram tg message messages said posted find search channel group",
                        "messages: time, chat, sender, text", {"query": "meeting link"}, "public channels without login: social_fetch"),
    "telegram_messages": ("Recent messages in one Telegram chat", "telegram tg latest messages in chat channel group read recent",
                          "messages newest first", {"chat": "@durov", "limit": 20}, ""),
    "reviews": ("Ratings and reviews of anything", "ratings rating opinions opinion recommend recommended experiences experience stay staying hotel restaurant happy think thoughts users customers players critics critic employees employee culture salary good bad worth buying worth it stars complaints pros cons verdict feedback amazon flipkart tripadvisor google maps imdb rotten tomatoes goodreads metacritic play store glassdoor product place film tv book game app employer",
                "ratings, counts and positive/negative excerpts per site", {"kind": "product", "query": "sony wh-1000xm5"},
                "facts or specs: web_search; discussion threads: knowledge_search sites=[reddit]"),
    "paper_search": ("Search research papers", "papers paper research studies arxiv academic literature scholar semantic pubmed europepmc citations study studies preprint survey journal authors publication",
                     "papers: title, year, authors, venue, doi, pdf link", {"query": "sparse autoencoders", "year_from": 2023},
                     "model or dataset pages: knowledge_search sites=[huggingface_models]"),
    "paper_fetch": ("Read a paper's full text", "full text of a paper pdf arxiv id doi open access content section",
                    "plain text of the paper, paged with start=", {"ref": "1706.03762"}, "any other web page: fetch_page"),
})
META.update({
    "fetch_page": ("Read a web page or PDF", "read open url link says page article webpage pdf content summarize extract text passages visit fetch wayback as_of",
                   "page text as markdown, paged with start=; query= returns only matching passages", {"url": "https://example.com/post", "query": "pricing"},
                   "a reddit/x/bluesky post URL also works; a research paper id: paper_fetch; clicking or forms: browser(action='open')"),
    "site_api": ("Learn the API behind a site's page once, then call it directly",
                 "reverse engineer website api endpoint hidden private internal network requests xhr json scrape site repeatedly automate again and again "
                 "without browser faster save learned saved call graphql",
                 "the page's requests ranked; then rows of data, one JSON object a line", {"action": "learn", "url": "https://shop.example/search?q=lamp", "want": ["Red lamp", "499"]},
                 "reading one page once: fetch_page; clicking and forms: browser"),
    "fetch_pages": ("Read several pages at once", "several multiple many urls batch pages", "one section per page", {"urls": ["https://a.com", "https://b.com"]}, "prefer fetch_page urls=[...]"),
    "site_map": ("List a site's page URLs", "list urls publish published pages of a site sitemap sitemap.xml robots structure all pages index directory",
                 "page URLs, 50 at a time", {"url": "docs.astral.sh/uv", "path_filter": "/guides/"}, "reading the pages: crawl_site"),
    "youtube_transcript": ("Text of a YouTube video", "youtube video captions subtitles transcript comments watch said spoken lecture talk",
                           "transcript with [m:ss] marks, optional top comments", {"url": "https://youtu.be/dQw4w9WgXcQ"}, "downloading the file: download"),
    "podcast_transcript": ("Text of a podcast episode", "podcast episode transcript rss feed audio show listen said",
                           "transcript with [m:ss] marks", {"feed": "https://feeds.example.com/show.xml", "episode": "AI"}, ""),
    "crawl_site": ("Read many pages of one site", "crawl docs documentation site follow links read many pages whole site section relevant pages spider",
                   "matching passages from each page crawled", {"url": "docs.astral.sh/uv", "query": "lockfile"}, "just the URL list: crawl_site mode=\"map\"; one page: fetch_page"),
    "page_history": ("Archived versions of a page", "wayback archive.org archive ago years year back look looked old versions snapshots previous earlier deleted removed used to say history past changed over time",
                     "snapshot dates with change notes", {"url": "example.com/pricing", "year_from": 2022},
                     "what changes from now on: watch(kind='page')"),
    "social_fetch": ("Read Reddit, X, Bluesky, Telegram, Instagram posts and whole lists (saved collections, playlists, bookmarks)", "reddit thread subreddit tweet tweets x twitter bluesky telegram instagram linkedin facebook threads tiktok quora discord mastodon post comments replies profile account channel feed url link saved collection collections playlist playlists watch later liked videos bookmarks likes all posts whole list every item scroll",
                     "post with comments, a profile's posts, or a whole list (one line per item: url, title/caption)",
                     {"target": "https://www.instagram.com/<user>/saved/", "num_results": 200},
                     "searching reddit by topic: knowledge_search sites=[reddit]"),
    "deep_research": ("Multi-source cited research report", "report in-depth thorough investigate multi source cited comprehensive survey landscape pros cons write up many sources long research question rounds",
                      "a cited report (slow, minutes)", {"question": "Is uv ready to replace poetry?"}, "a quick answer: web_search"),
    "media_search": ("Find books, films, anime, games, music, subtitles", "subtitle srt language books book novel novels ebook epub comics manga manhwa anime episodes season movies films tv series shows games apk android windows mac music albums audiobooks subtitles torrents magazines software apps libgen annas archive where to get download watch read pdf",
                     "per-source results with ids, magnets and md5s", {"query": "dune frank herbert", "category": "books"},
                     "ratings: reviews; facts about a film: web_search"),
    "release_watch": ("Notify me when a title releases", "notify alert notification when released release web-dl bluray quality watch list wait for movie episode tv anime",
                      "the updated watch list", {"action": "add", "query": "spider-man brand new day 2026"}, "changes to a web page: page_watch"),
    "page_watch": ("Alert me when a page changes", "monitor watch track page changes diff updated price change changelog job listings notify",
                   "what was added and removed since last check", {"action": "check", "url": "https://example.com/pricing"},
                   "past versions: page_history; movie releases: release_watch"),
    "book_download": ("Download a book by md5", "download book md5 libgen annas archive save pdf comic paper file",
                      "the saved file path", {"md5": "0123456789abcdef0123456789abcdef"}, "find the md5 first: media_search"),
    "media_download": ("Download video, audio, a torrent, any file link or a subtitle", "google drive onedrive mediafire dropbox share link photos post gallery subtitle srt file direct link download video audio mp3 mp4 youtube yt-dlp magnet torrent save playlist music clip rip offline",
                       "the saved file paths", {"url": "https://youtu.be/dQw4w9WgXcQ", "format": "mp3"}, "only the text of a video: youtube_transcript"),
})
META.update({
    "browser_open": ("Open a page you will click through", "browser open page interact click type fill form login sign in log in checkout buy book order submit navigate website account dashboard automate",
                     "the page's elements as [ref] role \"name\" lines", {"url": "https://example.com/login"}, "only reading a page: fetch_page"),
    "browser_state": ("List the open page's elements", "browser elements refs state list buttons links fields find on page what is on the page",
                      "[ref] role \"name\" lines", {"find": "search"}, ""),
    "browser_click": ("Click an element by ref", "browser click press button link tab checkbox menu element ref", "what changed on the page", {"ref": 12}, ""),
    "browser_type": ("Type text into a field", "browser type enter text write into field search box input email password textbox", "what changed on the page", {"ref": 5, "text": "hello", "enter": True}, ""),
    "browser_select": ("Choose a dropdown option", "browser select dropdown option choose pick tick untick checkbox radio", "what changed on the page", {"ref": 8, "value": "India"}, ""),
    "browser_press": ("Press a keyboard key", "browser press key keyboard enter tab escape arrow shortcut", "what changed on the page", {"key": "Enter"}, ""),
    "browser_scroll": ("Scroll the open page", "browser scroll down up page lazy load more content bottom top", "scroll position and new elements", {"amount": 800}, ""),
    "browser_wait": ("Wait for the page to change", "browser wait pause load finish loading selector text appears delay", "what changed on the page", {"what": "load"}, ""),
    "browser_form": ("Fill several form fields at once", "browser form fill several fields at once register signup sign up checkout shipping address details submit", "what changed on the page",
                     {"fields": [{"ref": 3, "value": "Ada"}]}, "one field: browser_type"),
    "browser_upload": ("Attach a local file to a form", "browser upload attach file resume cv document photo form field", "what changed on the page", {"ref": 9, "path": "~/Documents/cv.pdf"}, ""),
    "browser_downloads": ("Files the browser page downloaded", "browser downloads downloaded files saved by the page", "file paths and sizes", {}, "downloading a URL directly: download"),
    "browser_screenshot": ("Screenshot the open page", "browser screenshot png image capture page picture view", "the saved PNG path", {"full": True}, ""),
    "browser_close": ("Close the browser tab", "browser close tab done finished end session", "confirmation", {}, ""),
    "setup_status": ("What keys and logins are set up", "setup status logged in configured keys api key missing logins connected services chrome infra what is available which sources available",
                     "set-up and missing items per group", {"group": "keys"}, ""),
    "setup_connect": ("Start connecting one source", "setup connect login sign in add key enable source account link", "steps to finish", {"source": "chrome:amazon"}, ""),
    "setup_test": ("Re-check one source", "setup test recheck check again verify source login key valid", "ok or why not", {"source": "github"}, ""),
    "server_status": ("Usage, limits and failing sources", "usage quota limits remaining monthly providers calls status health failing sources mirrors disk download folders discover new sources",
                      "usage per provider, mirrors, failing sources", {}, ""),
    "find": ("Find which tool to use", "which tool what tool to use for tool search catalog catalogue list tools help how do i", "tool cards", {"need": "check ratings of a phone"}, ""),
    "call": ("Run any tool by name", "run call execute invoke tool with args", "that tool's own result", {"tool": "web_search", "args": {"query": "..."}}, ""),
})


def _type(prop: dict) -> str:
    if "enum" in prop:
        values = [str(v) for v in prop["enum"]]
        return "|".join(values) if len(values) <= 12 else "|".join(values[:5]) + f"|...{len(values)}"
    if "anyOf" in prop:
        return "|".join(dict.fromkeys(_type(v) for v in prop["anyOf"]))
    kind = prop.get("type", "obj" if "$ref" in prop else "any")
    short = {"string": "str", "integer": "int", "number": "num", "boolean": "bool", "object": "obj"}
    if kind == "array":
        return f"list[{_type(prop.get('items', {}))}]"
    return short.get(kind, kind)


def _arg(name: str, prop: dict, required: bool) -> str:
    text = f"{name}{'*' if required else ''}:{_type(prop)}"
    if "minimum" in prop and "maximum" in prop:
        text += f"({prop['minimum']}-{prop['maximum']})"
    if "default" in prop and prop["default"] not in ("", [], None):
        text += f"={str(prop['default']).lower()}"
    return text


def _purpose(description: str) -> str:
    """First sentence of the docstring, cut at 110 characters."""
    sentences = re.split(r"(?<=[.!?])\s", " ".join(description.split()))
    sentence = sentences[0] if len(sentences[0]) > 40 or len(sentences) == 1 else " ".join(sentences[:2])
    return sentence if len(sentence) <= 110 else sentence[:107].rsplit(" ", 1)[0] + "..."


def build_card(name: str, description: str, schema: dict, group: str) -> dict:
    """One tool's card: the text an agent reads, and the words BM25 matches on."""
    short, keywords, returns, example, instead = META.get(name, ("", "", "", None, ""))
    props, required = schema.get("properties", {}), set(schema.get("required", []))
    args = ", ".join(_arg(n, p, n in required) for n, p in props.items()) or "(none)"
    if example is None:  # a tool with no META line yet: placeholders for its required arguments
        example = {n: "..." for n in props if n in required}
    lines = [f"## {name} [{group}]", _purpose(description), f"args: {args}",
             f"returns: {returns}" if returns else "", f"e.g. {json.dumps(example, ensure_ascii=False)}",
             f"not for: {instead}" if instead else ""]
    enums = " ".join(str(v) for p in props.values() for v in (p.get("enum") or p.get("items", {}).get("enum") or [])[:40])
    words = (name.replace("_", " ") + " ") * 3 + f"{short} {short} {_purpose(description)} {' '.join(props)} {group} {keywords} {keywords} {enums}"
    embed_text = f"{short or _purpose(description)}. {keywords}. {_purpose(description)}"
    return {"name": name, "embed_text": embed_text, "short": short or " ".join(_purpose(description).split()[:6]), "group": group,
            "text": "\n".join(line for line in lines if line), "tokens": tokens(words)}


EMBED_WEIGHT = 1.5  # embeddings read paraphrases ("rupees") that keywords miss; BM25 keeps exact names exact
EMBED_MODEL = "BAAI/bge-small-en-v1.5"  # 67 MB, 384 dimensions; same fastembed that rerank.py uses
QUERY_PREFIX = "Represent this sentence for searching relevant passages: "
_embed_failed = os.environ.get("TOOLSEARCH_EMBED", "1") == "0"


def make_embedder():
    """The fastembed text embedder. Built inside rerank_worker.py's process, never in the server's."""
    from fastembed import TextEmbedding

    from store import STATE

    return TextEmbedding(model_name=EMBED_MODEL, cache_dir=str(STATE / "models"), threads=2,
                         enable_cpu_mem_arena=False)  # the ORT arena only grows (see rerank.py)


class _Embedder:
    """The model runs in the shared model worker (rerank.py), which ends after a few idle minutes and so gives
    all its memory back; card vectors stay cached here, only a new query needs the worker."""

    def embed(self, texts: list[str], batch_size: int = 2) -> list[list[float]]:
        import rerank

        return rerank.embed(texts)


def embedder(cache_dir: str = "state/models"):
    """The embedder, or None (remembered) when it is off or its first use failed."""
    return None if _embed_failed else _Embedder()


def _disable_embeddings() -> None:
    global _embed_failed
    _embed_failed = True


def _unit(v: list[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / norm for x in v]


class Index:
    """BM25 (k1 1.2, b 0.5: documents are short), fused with embedding similarity when the embedder loads."""

    def __init__(self, cards: list[dict], use_embeddings: bool = True, cache_dir: str = "state/models"):
        self.cards = cards
        self.counts = [Counter(c["tokens"]) for c in cards]
        self.lengths = [len(c["tokens"]) for c in cards]
        self.average = sum(self.lengths) / max(1, len(cards))
        frequency = Counter(word for count in self.counts for word in count)
        n = len(cards)
        self.idf = {w: math.log(1 + (n - f + 0.5) / (f + 0.5)) for w, f in frequency.items()}
        self.vectors = None
        self.cache_dir = cache_dir
        model = embedder(cache_dir) if use_embeddings else None
        if model:
            try:
                self.vectors = [_unit(v) for v in model.embed([c["embed_text"] for c in cards])]
            except Exception:  # noqa: BLE001 - no model: BM25 alone
                _disable_embeddings()

    def bm25(self, need: str) -> list[int]:
        """Card positions that match at least one word, best first."""
        words = set(tokens(need))
        scored = []
        for i in range(len(self.cards)):
            score = 0.0
            for word in words:
                tf = self.counts[i].get(word, 0)
                if tf:
                    score += self.idf[word] * tf * 2.2 / (tf + 1.2 * (0.5 + 0.5 * self.lengths[i] / self.average))
            if score:
                scored.append((-score, i))
        return [i for _, i in sorted(scored)]

    def dense(self, need: str) -> list[int]:
        model = embedder(self.cache_dir)
        if model is None:
            return []
        try:
            query = _unit(model.embed([QUERY_PREFIX + need])[0])
        except Exception:  # noqa: BLE001 - the worker failed: BM25 alone for this query
            return []
        sims = [sum(a * b for a, b in zip(v, query)) for v in self.vectors]
        return sorted(range(len(sims)), key=lambda i: -sims[i])

    def rank(self, need: str, limit: int = 4, embed_weight: float = EMBED_WEIGHT) -> list[dict]:
        """Best cards first. Reciprocal-rank fusion of BM25 and the embedding order (weights 1 : embed_weight)."""
        matched = self.bm25(need)
        orders = [(1.0, matched)]
        if self.vectors is not None and embed_weight:
            orders.append((embed_weight, self.dense(need)))
        fused: dict[int, float] = {}
        for weight, order in orders:
            for place, i in enumerate(order):
                fused[i] = fused.get(i, 0.0) + weight / (60 + place)
        found = [self.cards[i] for i in sorted(fused, key=lambda i: (-fused[i], i))]
        general = next((c for c in self.cards if c["name"] == "web_search"), None)
        if general and general not in found[:3]:  # the generic tool is the default: always within the first three
            if general in found:
                found.remove(general)
            found.insert(min(2, len(found)), general)
        return found[:limit]


def catalogue(cards: list[dict]) -> str:
    """One line per tool: name - short purpose."""
    return "\n".join(f"{c['name']} - {c['short']}" for c in cards)


# Merged tools (surface.py): keywords pooled from the tools each one replaces.
META.update({
    'download': ('Download a book, film, app, video, subtitle or any linked file', 'google drive onedrive sharepoint mediafire dropbox share link photos gallery post image subtitle subtitles srt direct link files inside torrent list save get grab fetch file download torrent magnet epub pdf mp3 mp4 video audio book comic manga apk md5 libgen annas archive paper youtube yt-dlp playlist music clip rip offline',
        'returns the saved file path', {'target': '0123456789abcdef0123456789abcdef'}, 'finding what to download: media_search'),
    'transcript': ('Text of a video or podcast episode', 'transcript captions subtitles what was said spoken words video youtube podcast episode comments watch lecture talk rss feed audio show listen',
        'the transcript with [m:ss] marks', {'url': 'https://youtu.be/dQw4w9WgXcQ'}, 'a written article: fetch_page'),
    'prices': ('Product prices across stores, or price history', 'price prices cost costs cheapest cheap deal deals buy buying compare store stores shop history drop comparison amazon flipkart croma reliance smartprix google shopping us uk india lowest lowest-ever all-time low ever been cheaper wait now good average highest mrp discount worth pricehistory tracking',
        'prices cheapest first, or a price-history verdict', {'query': 'boat airdopes 141', 'country': 'IN'}, 'ratings and reviews: reviews'),
    'watch': ('Alerts and watches: new posts, jobs, page changes, releases', 'watch alert alerts notify notification subscribe follow track monitor changes new release out notifications since last visit unread queue inbox updates subscribed subscription jobs posts releases feed downtime outage down recovered keyword hiring rss subreddit page saved search unsubscribe stop remove cancel diff updated price change changelog job listings when released web-dl bluray quality list wait for movie episode tv anime',
        'new items, or the watch list', {'action': 'add', 'kind': 'page', 'query': 'https://example.com/pricing price'}, 'a one-off look at a page: fetch_page'),
    'setup': ('Which sources work and how to connect the rest', 'setup status logged in configured keys api key missing logins connected services chrome infra what is available which sources connect login sign add enable source account link test recheck check again verify valid',
        'one line per source, problems first', {'action': 'status'}, 'server usage and limits: server_status'),
    'personal': ("The user's own mail, calendar, Drive, history, chats", 'my mine own personal inbox mail calendar drive history bookmarks whatsapp telegram chats browsing visited pages sites earlier yesterday last week that page I saw opened read before bookmarked saved links favourites favorites reading list email emails gmail message messages sent received from invoice receipt order confirmation booking ticket otp newsletter thread open body full text conversation reply schedule meetings meeting events appointments agenda busy free today tomorrow this next google docs doc sheets sheet slides spreadsheet document file files folder resume pdf stored contents groups contacts conversations recent unread wa said texted chat group find search what did latest in tg channels posted channel',
        "the user's own records (read-only)", {'source': 'gmail', 'query': 'from:bank statement'}, 'public web pages: web_search'),
    'browser': ('Use the logged-in browser fully: read, click, fill, tabs, network', 'browser open page interact click type fill form login sign in log checkout buy book order submit navigate website account dashboard automate elements refs state list buttons links fields find on what is the press button link tab checkbox menu element ref enter text write into field search box input email password textbox select dropdown option choose pick tick untick radio key keyboard escape arrow shortcut scroll down up lazy load more content bottom top wait pause finish loading selector appears delay several at once register signup shipping address details upload attach file resume cv document photo downloads downloaded files saved by screenshot png image capture picture view annotate refs drawn numbers pdf print save document device mobile viewport read page text article contents prices messages extract data query passages tabs new window popup switch back forward reload history network api requests json xhr responses console errors log javascript eval script hover menu tooltip drag drop slider sortable options choices dropdown list dialog confirm alert prompt popup accept dismiss solve captcha bot check challenge login password credentials sign-in vault saved username isolated incognito clean logged-out ads trackers block images faster timezone language location geolocation emulate handoff human captcha 2fa wheel zoom pdf viewer parallel agents close done finished end session',
        'the page as numbered elements', {'action': 'open', 'url': 'https://github.com/notifications'}, 'just reading a page: fetch_page'),
    'telegram_files': ('Books and files from Telegram bots and channels', 'telegram bot bots list discover channel channels book books ebook epub pdf file files tg zlibrary libgen bookbot message bot button get send',
        "your bots (action='bots'), or the bot's reply with numbered buttons and tg: file targets", {'action': 'bots'}, 'reading your chats: personal(source="telegram"); torrents and book sites: media_search'),
})
