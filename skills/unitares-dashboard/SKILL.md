---
name: unitares-dashboard
description: >
  Use when adding, editing, or reviewing sections on the unitares dashboard
  (dashboard/redesign/). Captures the redesign's conventions: the section-module
  pattern (window.X = { load }), the live-or-snapshot data seam, theme-aware
  charts via design tokens, the app.html wiring (nav / pane / lazyLoad /
  RELOAD / retheme), and the core-vs-extension boundary (deployment-specific
  tabs live outside the repo, served from UNITARES_DASHBOARD_EXT_DIR). A
  repo-specific reference — not general dashboard advice.
last_verified: "2026-12-21"
freshness_days: 30
source_files:
  - unitares/dashboard/redesign/app.html
  - unitares/dashboard/redesign/data.js
  - unitares/dashboard/redesign/ws.js
  - unitares/dashboard/redesign/snapshot.js
  - unitares/dashboard/redesign/tokens.css
  - unitares/dashboard/redesign/sections/eisv.js
  - unitares/dashboard/redesign/sections/knowledge-flow.js
  - unitares/dashboard/redesign/sections/risk.js
  - unitares/dashboard/redesign/sections/connectors.js
  - unitares/src/http_routes/connectors.py
  - unitares/dashboard/EXTENSIONS.md
  - unitares/src/http_routes/dashboard.py
  - unitares/src/http_routes/telemetry.py
  - unitares/src/dashboard_auth.py
---

# Adding a Section to the UNITARES Dashboard

The live dashboard is `dashboard/redesign/`: plain HTML, CSS and JS with no build
step. Files are read per request, so static edits need no restart. A **section** is
one nav tab. A **panel** is the same kind of module mounted inside an existing tab
and loaded from that tab's `lazyLoad` entry (example: `sections/knowledge-flow.js`).

## Core or extension? Decide first

A tab belongs in core only if **any install** can read it: it renders on an empty
roster, names no resident, and shows product state rather than one deployment's
instruments. Apply the same test to a new Overview card. Anything else is an
extension, served from `UNITARES_DASHBOARD_EXT_DIR`; follow
`dashboard/EXTENSIONS.md`. Its manifest replaces the `app.html` steps below.

## The section module

A section is an IIFE that sets `window.NAME = { load }`. `load()` renders on the
first call and updates **in place** after that, keeping any selection or input. Copy
`sections/risk.js` (charts and a picker) or `sections/eisv.js` (charts and live
events). Do not copy `sections/landing.js`: the Overview has its own interface.

| Step | File in `dashboard/redesign/` |
|---|---|
| Create `window.NAME = { load[, retheme] }` | `sections/NAME.js` |
| Add an accessor using `withFallback(liveFn, snapFn)` | `data.js` |
| Add synthetic example data, never a real capture | `snapshot.js` |
| Add the nav link, pane with `NAME-mount`, script tag and `lazyLoad` entry | `app.html` |
| Add to `RELOAD` only if a refetch can show new data and is cheap | `app.html` |
| If it draws charts, call `retheme()` from the theme handler | `app.html` |
| If it takes live events, register `APPLY.NAME`, and `NOTIFY.<event>` for a badge | `app.html` |
| Add the section to the table in `sections-unavailable.test.js` | `../tests/` |

## Data

Views never call `fetch`. They await a `DATA` accessor that returns
`{ source: "live" | "snapshot" | "unavailable", data }`, and show the source in a
`src-badge`.

- **Empty is not failed.** A producer that ran and found nothing is live data.
  Return `null` from `liveFn` only for a failed or malformed response. Name a missing
  backend separately from a broken one.
- **Every `snapFn` must work with no snapshot.** On a served page the `S` accessor
  returns `{}`, so `S().x.y` throws and the pane never renders. Return the empty
  shape: `() => (S().x || {}).y || []`.
- **Never show example data as this server's.** A failed read on a served page
  renders "unavailable". On headline cards show a dash for a missing field.
- **Do not imply full coverage.** Views over in-memory rings carry `coverage_start`;
  the risk trend carries `risk_coverage`. Leave gaps where nothing was scored.

## Charts

Read colors from the tokens in `tokens.css`, and rebuild in `retheme()` from cached
data. Follow `baseOptions` in `sections/eisv.js`. No date adapter is loaded, so
`type: "time"` gives a blank axis: use category labels, as in
`sections/risk.js::fmtDay`. Do not create a new chart on refresh.

## Refresh and live events

`RELOAD` runs while the section is active, the tab is visible and no input has
focus: by polling when the WebSocket is closed, and after an event when it is open.
Activity and Timeline (1h and 6h windows) also refetch every 30 seconds while it is
open, because some of their rows are audit-only and send no event.
Expensive views stay out of it and offer a manual refresh.

For each event, `NOTIFY` runs first for any section. Then `APPLY` runs for the
active one, and only if that section is in `RELOAD`. A truthy return from
`applyEvent` means "handled in place" and skips the refetch. Never invent state the
event does not carry.

## Credentials and writes

- Never put a credential in a URL, including the WebSocket URL. `ws.js` handles
  socket authentication.
- Core sections are read-only except Security and Connectors. Treat any new write as
  a capability: design its authentication, CSRF and failure behavior explicitly, and
  copy how those two do it. Server gates are in `src/dashboard_auth.py` and
  `src/http_routes/connectors.py`.
- Those two are live-only and never fall back to a snapshot. Keep Connectors out of
  `RELOAD`: a refresh could discard a one-time secret. Its secrets are cleared on
  navigation and never stored.
- `snapshot.js` is served only to an authenticated caller. Keep that gate.

## Verify

1. `cd dashboard && npm run lint && npm test`. Add a jsdom case modelled on
   `tests/risk-history.test.js`.
2. Open `/#NAME` on a running server and check that the badge reads `live`.
3. Toggle both themes.

This skill does not cover the standalone `/phase` page or server-only changes.
