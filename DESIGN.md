---
name: web-search
description: The local MCP server's search page: every source on its own channel, next to the merged answer.
colors:
  graphite-bg: "oklch(0.165 0.006 255)"
  graphite-panel: "oklch(0.2 0.008 255)"
  graphite-raise: "oklch(0.245 0.009 255)"
  graphite-line: "oklch(0.32 0.01 255)"
  graphite-line-soft: "oklch(0.26 0.008 255)"
  paper-ink: "oklch(0.94 0.01 85)"
  paper-ink-2: "oklch(0.81 0.01 85)"
  paper-ink-3: "oklch(0.69 0.012 85)"
  lamp-accent: "oklch(0.79 0.15 62)"
  lamp-accent-ink: "oklch(0.21 0.03 60)"
  led-ok: "oklch(0.79 0.15 150)"
  led-warn: "oklch(0.84 0.14 85)"
  led-bad: "oklch(0.73 0.16 25)"
  light-bg: "oklch(0.975 0.004 85)"
  light-panel: "oklch(0.995 0.002 85)"
  light-ink: "oklch(0.22 0.012 255)"
  light-raise: "oklch(0.945 0.005 85)"
  light-line: "oklch(0.86 0.006 85)"
  light-line-soft: "oklch(0.915 0.005 85)"
  light-ink-2: "oklch(0.37 0.012 255)"
  light-ink-3: "oklch(0.49 0.012 255)"
  light-ok: "oklch(0.5 0.13 150)"
  light-warn: "oklch(0.53 0.12 70)"
  light-bad: "oklch(0.53 0.18 27)"
  light-accent-ink: "oklch(0.995 0 0)"
  shadow-tint: "oklch(0 0 0 / .25)"
  light-accent: "oklch(0.56 0.15 50)"
typography:
  body:
    fontFamily: "-apple-system, BlinkMacSystemFont, SF Pro Text, Segoe UI, system-ui, sans-serif"
    fontSize: "0.875rem"
    lineHeight: 1.5
  result-title:
    fontFamily: "{typography.body.fontFamily}"
    fontSize: "1.125rem"
    fontWeight: 560
    lineHeight: 1.35
    letterSpacing: "-0.006em"
  heading:
    fontFamily: "{typography.body.fontFamily}"
    fontSize: "1.375rem"
    fontWeight: 620
    letterSpacing: "-0.015em"
  readout:
    fontFamily: "ui-monospace, SF Mono, Menlo, Consolas, monospace"
    fontSize: "0.75rem"
  reader:
    fontFamily: "ui-serif, New York, Iowan Old Style, Georgia, serif"
    fontSize: "1.0625rem"
    lineHeight: 1.65
rounded:
  bar: "2px"
  xs: "4px"
  sm: "6px"
  md: "10px"
  lg: "14px"
  pill: "999px"
spacing:
  s1: "4px"
  s2: "8px"
  s3: "12px"
  s4: "16px"
  s5: "24px"
  s6: "32px"
  s7: "48px"
components:
  button-primary:
    backgroundColor: "{colors.lamp-accent}"
    textColor: "{colors.lamp-accent-ink}"
    rounded: "{rounded.md}"
    height: "48px"
    padding: "0 24px"
  control:
    backgroundColor: "{colors.graphite-panel}"
    textColor: "{colors.paper-ink-2}"
    rounded: "{rounded.sm}"
    height: "32px"
  row-action:
    textColor: "{colors.paper-ink-3}"
    rounded: "{rounded.sm}"
    height: "28px"
  channel:
    textColor: "{colors.paper-ink-2}"
    rounded: "{rounded.sm}"
    height: "30px"
---

# Design System: web-search

## Overview

A mixing desk for sources. Every source is a channel: a status LED, a name, a result count, its time
and a thin meter scaled to the busiest channel. The merged list is the master bus and owns the
screen. Operate mode: standard web controls, system fonts, one restrained world that lends type,
palette, density and one signature move (the channel strip). Dark by default, light through
`prefers-color-scheme`.

## Colors

Restrained: tinted neutrals plus one accent. All tokens live in `:root` of `ui.html`, with a light
override block.

- **Graphite** (`--bg`, `--panel`, `--raise`, `--line`, `--line-soft`): the shell. Panel and raise are
  the second neutral layer for cards, popovers, hover and pressed states.
- **Paper ink** (`--ink`, `--ink-2`, `--ink-3`): warm off-white text in three steps; all three pass
  4.5:1 on bg, panel and raise in both themes (measured: dark min 5.8, light min 4.5).
- **Desk-lamp accent** (`--accent`): the Search button, the keyboard cursor dot, a solo'd channel's
  meter, focus rings, text selection, checkboxes. Nothing decorative.
- **LED states** (`--ok`, `--warn`, `--bad` and their `-soft` tints): small. LED dots, quality badges,
  seeders, warnings, failed sources. Never a full-width banner.

Named rule, **Failures stay quiet**: a failed source is one red dot and its reason, grouped behind
"N failed"; it never outweighs a result. It expands on its own only when nothing came back.

## Typography

One family (the platform sans) for UI; tabular figures for every count, size and time. Mono only for
measurements (channel times, download progress, paths). The reader switches to the platform serif
(New York on macOS) at 17/28 with a 66ch measure. Scale: 12, 13, 14 (body), 16, 18 (result title),
22 (heading); weights 400/500/560/600/620.

## Layout

Centered 1160px shell; sticky header (tabs, query, options) on desktop, static on mobile. Text
results sit in a 720px measure; media releases and by-source panels in 980px. On 1200px and wider,
the reader docks right (620px) and the page reflows beside it; narrower, it covers the page. 4px
spacing grid; at 760px and below option rows scroll horizontally, release rows stack.

## Elevation & Depth

Flat by default: hairline borders, no card shadows. Elevation is reserved for overlays that sit
above the task: reader, downloads tray, popovers, toast (`--shadow`). Nothing else gets a shadow.

## Shapes

Radii 2 (meters, bars), 4 (segmented buttons, inline code), 6 (controls, actions, badges), 10 (query field, Search, notices), 14 (cards, popovers, tray). Pills (999px) only
for small chips, the download count badge and skeleton bars. LEDs are 7px circles.

## Components

- **Channel strip**: one button per source (toggles solo), sorted by count; pending channels pulse
  amber, empty ones show a hollow LED, failures collapse into the "N failed" disclosure.
- **Result rows**: site line (monogram tile from the domain, domain, path) · title link · snippet ·
  foot (meta left, quiet actions right). The cursor row gets a panel background, an accent dot in the
  gutter and inline key hints (r, d, c) on its actions.
- **Release rows** (media): quality badge (green tier ≥ WEBRip, amber ≤ screener, red for cinema
  recordings), release title, source and info, warnings in amber with an icon, size, seeders/leechers;
  Copy magnet is the outlined primary action.
- **Reader**: side panel, serif body, front matter turned into a byline, tables and code styled.
- **Downloads tray**: per job icon state, label, Cancel/Dismiss, progress bar (determinate when the
  tool reports a fraction), folder path with Copy path.
- **Notices**: one shape for empty, error, partial and filtered states; each names the problem and the
  next step.
- Icons: an inline SVG sprite, 24px grid, 1.6 stroke, round caps.

## Do's and Don'ts

### Do:
- Discover tabs, categories and sources from `/ui/api/sources`; never list them in the page.
- Keep every count, time and size in tabular figures.
- Give every new state a notice with a next step.

### Don't:
- Use the accent for decoration or inactive states.
- Let a failure render louder than a result.
- Add shadows to in-flow content, or glyphs/emoji as icons.
