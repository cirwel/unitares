# Public site (GitHub Pages)

This folder holds the sources for the public UNITARES GitHub Pages directory.
The overview, read-only demo, case study, ontology glossary, interactive glossary
viewer, and latest glossary drift audit are published to GitHub Pages. Each page
is **generated from repository markdown**; the built HTML is never hand-edited.

| File | Role |
| --- | --- |
| [`page.template.html`](page.template.html) | Shared page shell: nav, theme, type and footer for every page |
| [`index.md`](index.md) | Overview page source |
| [`decision-retrieval.md`](decision-retrieval.md) | Internal case study of decision retrieval in T3 Code and UNITARES |
| [`demo.md`](demo.md) | Read-only demo source; the build fills its facts, record ids and link names from `tests/accountability_journey/incident-v0.json` and fails on anything it cannot fill |
| [`demo-interactive.template.html`](demo-interactive.template.html) | Interactive 5-step incident walkthrough embedded into `demo.html`; step headings, prose, and quotes come from `demo.md` (`## 1.`–`## 5.`), records/edges/questions are validated against `tests/accountability_journey/incident-v0.json`, and the build fails on missing sections, mismatched ids/relations, or missing `<h2>` placement |
| [`glossary-viewer.template.html`](glossary-viewer.template.html) | Glossary search, embedded into the shared shell; the build injects the glossary data and links each entry to its place in `glossary.html` |
| [`favicon.svg`](favicon.svg) | Site icon |
| `README.md` (this file) | Maintainer notes; the build does not render it, so it is not published |

Because the publish workflow watches `docs/public-site/**`, merging an edit to
this README also redeploys the (unchanged) site.

## How it builds

- `scripts/dev/build_public_site.py` renders `docs/public-site/index.md`,
  `docs/public-site/decision-retrieval.md`,
  `docs/public-site/demo.md` (filled from the accountability-journey fixture),
  `docs/ontology/glossary.md`, and the latest `glossary-drift-audit-*.md` into a
  small static site (`build/public-site/`), each page set in `page.template.html`. Only the
  `markdown` pip package is needed — no model API, no paid service.
- The **interactive viewer** (`glossary-viewer.html`, linkable as
  `glossary-viewer.html?q=<term>`) is generated from a structured
  parse of the same `glossary.md` (`scripts/dev/glossary_data.py` injected into
  `docs/public-site/glossary-viewer.template.html`), so it holds no data copy
  of its own. The old hand-maintained viewer prototype (a standalone
  `glossary-viewer.html` under `docs/ontology/`) carried its own `TERMS` array
  and drifted; it is retired, and
  `scripts/dev/check_glossary_drift.py` (run in CI by `tests.yml`) fails if it
  comes back, if `glossary.md` stops parsing, or if the glossary's
  `path.py::symbol` code references or its cross-references with the runtime
  glossary (`src/governance_glossary.py`) go stale.
- `.github/workflows/public-pages.yml` runs the build and deploys to Pages on
  every push to `master` that touches the site sources, glossary, drift audit,
  build script, parser, viewer template, published images, workflow, or the
  accountability-journey fixture the demo is filled from (so editing that
  fixture republishes the site, and a fixture the demo cannot fill fails the
  build). Also runnable via
  **Actions → public-pages → Run workflow**.

Build locally to preview:

```bash
pip install markdown
python3 scripts/dev/build_public_site.py --out build/public-site
# open build/public-site/index.html (landing page)
# open build/public-site/glossary.html (canonical glossary)
# open build/public-site/glossary-viewer.html (interactive viewer)
```

## How publishing works (Actions source)

The workflow builds the site and deploys it to GitHub Pages via
`actions/upload-pages-artifact` + `actions/deploy-pages` (Pages **Source =
"GitHub Actions"**). On every relevant push to `master`, the site re-publishes
to **https://cirwel.github.io/unitares/**.

### Enablement history (why it took a few tries)

The workflow `GITHUB_TOKEN` cannot *create* a Pages site — only deploy to one that
exists. So enabling Pages was a one-time human step:

- #985 (Actions deploy) and #986 (`configure-pages enablement: true`) both failed
  with `Resource not accessible by integration` / a deploy 404, because Pages was
  not yet enabled and the token may not enable it.
- #987 published to a `gh-pages` branch as a token-only fallback (that branch now
  exists but is unused under Actions source — safe to delete).
- Once Pages was enabled by hand (**Settings → Pages → Source = "GitHub
  Actions"**), this Actions-deploy path works and is the maintained one.

If you ever see the deploy job 404 again, confirm **Settings → Pages → Source**
is still "GitHub Actions".

## Custom domain (optional, branded URL)

Recommended alias: **`unitares.cirwel.org`**. To switch:

1. In `.github/workflows/public-pages.yml`, change the build step to:
   `python3 scripts/dev/build_public_site.py --out build/public-site --cname unitares.cirwel.org`
   (the script writes the `CNAME` file Pages needs).
2. At your DNS provider, add a **CNAME** record:
   `unitares.cirwel.org  →  cirwel.github.io`.
3. Repo **Settings → Pages → Custom domain** = `unitares.cirwel.org`, then enable
   **Enforce HTTPS** once the cert provisions.

That's the whole switch — one flag + one DNS record. The site content and source
of truth are unchanged; only the served hostname moves.

## Copy discipline: each sentence has one owner

The landing page copies its shared wording verbatim:

- The heading (the tagline, "Accountability infrastructure for long-running AI
  agents") and the one-line summary under it come from the root `README.md`.
- The paragraph beginning "UNITARES is self-hosted" comes from
  [`docs/PRODUCT_DEFINITION.md`](../PRODUCT_DEFINITION.md#how-it-fits-together)
  and sits below the fold under **In precise terms** (matching `cirwel.org`).

The above-the-fold overview paragraph ("UNITARES is an open-source, self-hosted
MCP server...") is a plain-language paraphrase owned by `index.md` itself, not a
verbatim copy from `README.md`.

To change one, change its owner first, then this landing page, then cirwel.org,
which pins the same strings through its claims register
(`cirwel-site/src/data/claims.json`) and states the rule in its `EDITORIAL.md`.
The tagline constant in `scripts/dev/brand/render_social_preview.py` follows the
README too. `tests/test_build_public_site.py` checks that the landing page
carries the tagline and that the definition appears in both files.

The page is set in the CIRWEL house register (cream and oxblood, bistre and
verdigris at night) with system serifs, so it reads as the same publication as
cirwel.org without shipping webfonts.

## What it publishes (and what it doesn't)

Deliberately scoped to the landing page, demo, case study, glossary, and drift audit rather than
the whole `docs/` tree. Internal proposals and runbooks are not published as
polished pages by this workflow; evaluator links point to their canonical files
in the public repository.
