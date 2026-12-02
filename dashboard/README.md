# UNITARES dashboard

**Last updated:** September 2026

The operator dashboard is **`dashboard/redesign/`**, served buildless at `/` and
`/dashboard`. Its conventions (design system, section modules, data layer) are
in `skills/unitares-dashboard/SKILL.md`; extensions in [`EXTENSIONS.md`](EXTENSIONS.md).

## Layout

- `redesign/` — the live dashboard (buildless: tokens + small JS primitives, no
  framework). Served by `http_dashboard_redesign` in `src/http_api.py`.
- `phase.html` / `phase.js` — the standalone phase-space view (D3), served at
  `/phase`. Independent of the rest of the dashboard.
- `package.json` / `eslint.config.mjs` — ESLint over the redesign + `phase.js`
  (the dashboard CI job). The dashboard is buildless; there is no bundle step.

## Core tabs and extensions

The shipped tabs are the ones any install can read: Overview, Agents,
Discoveries, Reviews (`#dialectic`), Activity, Timeline, State (`#eisv`), Risk, Connectors and Security. A deployment adds
its own tabs as extensions, kept outside this repo and served from
`UNITARES_DASHBOARD_EXT_DIR`; see [`EXTENSIONS.md`](EXTENSIONS.md). The
Residents, Automations, Adjudication, Telemetry, Metrics and Enforcement tabs
left the core on 2026-09-26 for this reason: each described one deployment's
instruments. Their server endpoints are unchanged.

## The classic dashboard was retired

The original dashboard — a ~17k-line static `index.html` + `dashboard.js` +
per-panel modules + `styles.css` — was the operator UI until the redesign cut
over on **2026-06-19**. It was removed once the redesign reached parity
(resident panels consolidated into a **Residents** section and Chronicler's
time-series into a **Metrics** section; both became extensions on 2026-09-26).

**Recovering a classic file.** It lives in git history. The last commit that
contains the classic dashboard is `7c6037b` (master, pre-retirement):

```bash
git show 7c6037b:dashboard/dashboard.js        # view a file
git checkout 7c6037b -- dashboard/agents.js    # restore one into the worktree
```

**Known non-parity (intentional).** The redesign's governance views are
read-only — the classic operator write actions (archive/resume agent, request
dialectic review, update discovery status) were **not** ported; do those via
the MCP tools / CLI. The Security tab writes only dashboard-auth state: sign
out, revoke sessions or passkeys, and mint enrollment codes. The classic Resident-Progress panel and the richer EISV views
(heatmap, ODE overlay, per-agent mode) were also not carried over.
