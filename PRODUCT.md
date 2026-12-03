# Product

<!-- impeccable:product-schema 1 -->
<!-- Inferred from .ui-brief.md and README.md by a design subagent with no way to ask the owner; every line below is (inferred) unless the brief states it. -->

## Platform

web

## Users

One technical owner on a Mac, dark mode by default, running searches and downloads by hand beside
coding agents that use the same server (brief). Often checks what an agent saw, or why a source failed.

## Product Purpose

A local MCP server that gives agents web, paper, knowledge, media, news, social and live-data
search. Its search page (HTTP mode, http://127.0.0.1:8765/) lets a person run the same sources by hand
and see each source's own answer as it lands, next to the merged answer the tools would give.
Success: the person finds the thing (page, paper, release, book) and acts on it (read, copy magnet,
download) in seconds, and can tell at a glance which sources worked.

## Positioning

The page is a window onto the agents' own toolset: same source functions, same merge, same fetch
stack, so a fix to a source shows in both. Per-source honesty (counts, timing, failures) is the point.

## Operating Context

Localhost only. Used in short bursts during coding sessions; queries are repeated, URL-synced and
bookmarked. Some torrent sites are DNS-blocked for the browser but reachable by the server via Tor,
so Read-through-server matters.

## Capabilities and Constraints

- Tabs: Web (SearXNG categories), Papers, Knowledge, Media; News, Social, Live where the server
  exposes them. Sources are discovered from the server, never hard-coded.
- Actions: Read (clean text), copy magnet with trackers, download torrent/book/video/audio with progress.
- Security: localhost Host check, required X-Requested-With header on API calls. Not to be weakened.
- Vanilla HTML/CSS/JS, no build step, no runtime network fetches for fonts or scripts.

## Product Principles

1. Results first; machinery second but always one click away.
2. Honest status: failures are visible and explained, never louder than results.
3. Same truth as the tools: no UI-only ranking or merge logic that would disagree with an agent.
4. Keyboard-fast for a repeat user.

## Accessibility & Inclusion

WCAG AA contrast, full keyboard use, reduced motion respected, usable at 390 px (brief).
