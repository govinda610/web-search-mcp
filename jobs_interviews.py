"""Interview questions and experiences for a company (and role), from the data the sites embed in their pages.

AmbitionBox: the page's __NEXT_DATA__ (companyInterviewsDataSSR: each candidate's rounds, questions, difficulty,
verdict and date; hrInterviewQuestionsDataSSR; designationInterviewsDataSSR: the role's questions at many companies).
Glassdoor: read in the agent Chrome; each interview is a JSON object in the page's script stream (difficulty,
outcome, process description, questions, date). Its bot check blocks datacenter addresses, which is then said.
"""
import json
import re

import fetch
from net import http


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def _words(text: str) -> set:
    return set(re.findall(r"[a-z0-9]+", text.lower())) - {"senior", "sr", "junior", "jr", "lead", "ii", "iii", "i"}


def _next_data(html: str) -> dict:
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.S)
    return json.loads(m.group(1)).get("props", {}).get("pageProps", {}) if m else {}


async def _ambitionbox_page(url: str) -> dict:
    props = _next_data((await http(url, timeout=30)).text)
    if not props:  # a bot check on some networks: the fetch pipeline escalates to a browser
        props = _next_data((await fetch.fetch(url, 30, interactive=False, deadline=60)).body.decode("utf-8", "ignore"))
    return props


def _plain(html: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html or "")).strip()


async def ambitionbox(company: str, role: str = "", limit: int = 8) -> dict:
    """{"source", "url", "total", "experiences": [...], "hr": [...], "role_bank": [...]} from AmbitionBox."""
    base = f"https://www.ambitionbox.com/interviews/{_slug(company)}-interview-questions"
    url = f"{base}/{_slug(role)}" if role else base
    props = await _ambitionbox_page(url)
    data = props.get("companyInterviewsDataSSR") or {}
    if role and not any(x.get("type") == "rounds" for x in data.get("interviews") or []):
        url, props = base, await _ambitionbox_page(base)  # no write-ups for this role: the company's, all roles
        data = props.get("companyInterviewsDataSSR") or {}
    if not props.get("companyInterviewsDataSSR") and not props.get("companyMetaData"):
        raise ValueError(f"AmbitionBox has no interview page for {company!r} (tried {url})")
    experiences = []
    for x in data.get("interviews") or []:
        if x.get("type") != "rounds":  # the other kind carries no questions
            continue
        meta = x.get("meta") or {}
        rounds = []
        for r in x.get("rounds") or []:
            qs = [_plain(q.get("question", "")) for q in r.get("questions") or [] if q.get("question")]
            rounds.append({"round": r.get("name", ""), "details": _plain(r.get("details", ""))[:300], "questions": qs[:6]})
        experiences.append({"role": (x.get("jobProfileDetails") or {}).get("name", ""), "when": meta.get("interviewDate", ""),
                            "posted": (meta.get("createdAt") or "")[:10], "difficulty": meta.get("difficulty", ""),
                            "result": meta.get("verdict", ""), "duration": meta.get("duration", ""), "rounds": rounds})
    hr = [_plain(q.get("question", "")) for q in (props.get("hrInterviewQuestionsDataSSR") or {}).get("data") or []]
    bank = [(_plain(q.get("question", "")), q.get("companyName", ""))
            for q in (props.get("designationInterviewsDataSSR") or {}).get("questions") or []]
    return {"source": "AmbitionBox", "url": url, "total": (data.get("pagination") or {}).get("totalResults"),
            "experiences": experiences[:limit], "hr": hr[:5], "role_bank": bank[:8] if role else []}


def _glassdoor_items(page: str) -> list:
    """Each interview object in Glassdoor's script stream (escaped JSON inside a JS string)."""
    out = []
    for m in re.finditer(r'\{\\"countHelpful\\"', page):
        depth, i = 0, m.start()
        for j in range(i, min(len(page), i + 40000)):
            depth += {"{": 1, "}": -1}.get(page[j], 0)
            if depth == 0:
                break
        try:
            item = json.loads(json.loads('"' + page[i:j + 1] + '"'))
        except (ValueError, json.JSONDecodeError):
            continue
        if "processDescription" in item:
            out.append(item)
    return out


async def glassdoor(company: str, role: str = "", limit: int = 8) -> dict:
    """Interview write-ups from Glassdoor in the agent Chrome; those for the role first when it is named."""
    import reviews
    found = reviews.glassdoor_employer(company, await reviews.glassdoor_search(company))
    if not found:
        raise ValueError(f"Glassdoor has no company matching {company!r}")
    name, eid = found
    url = f"https://www.glassdoor.co.in/Interview/{name.replace(' ', '-')}-Interview-Questions-E{eid}.htm"
    _, page, text = await reviews._render(url)
    if "Humans only" in text[:300]:
        raise ValueError("Glassdoor's bot check didn't clear on the interview page; try again later")
    total = re.search(r"([\d.,]+K?) interviews", text)
    want = _words(role)
    items = sorted(_glassdoor_items(page), key=lambda x: -len(want & _words((x.get("jobTitle") or {}).get("text", ""))))
    experiences = []
    for x in items:
        if any(e["text"][:80] == (x.get("processDescription") or "")[:80] for e in experiences):
            continue  # the stream repeats some
        qs = [_plain(q.get("question", "")) for q in x.get("userQuestions") or [] if q.get("question")]
        experiences.append({"role": (x.get("jobTitle") or {}).get("text", ""), "when": (x.get("interviewDateTime") or "")[:7],
                            "posted": (x.get("reviewDateTime") or "")[:10], "difficulty": (x.get("difficulty") or "").title(),
                            "result": (x.get("outcome") or "").replace("_", " ").title(),
                            "duration": f"{x['durationDays']} days" if x.get("durationDays") else "",
                            "text": (x.get("processDescription") or "")[:700], "questions": qs[:6]})
    return {"source": "Glassdoor", "url": url, "total": total.group(1) if total else None,
            "experiences": experiences[:limit], "hr": [], "role_bank": []}
