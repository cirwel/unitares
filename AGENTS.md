# AGENTS.md — unitares

Machine-facing Codex bootstrap (`docs/guides/CODEX_START.md` is the human quickstart; `unitares-governance-plugin` owns the adapter bundle). Keep `SHARED CONTRACT` byte-identical with `CLAUDE.md` (`scripts/dev/check-shared-contract.sh`).

## Codex-specific wiring

Call `sync_state` sparsely — only at a meaningful milestone with a judgment the substrate cannot infer. Stop-hook `substrate_interpretation` rows, lazy-onboard bootstrap rows, PostToolUse receipts, and hook-parent heartbeats are audit evidence, never agent check-ins, progress, or EISV.

- **Slash commands (`commands/*.md`):** `/governance-start` (onboard/resume; refreshes `.unitares/session.json`), `/checkin` (milestone judgment), `/diagnose`, `/dialectic`, `/closeout` (hygiene, delivery, repo processes).
- **Raw flow:** `start_session(force_new=true)` (add `parent_agent_id=<prior_uuid>, spawn_reason="explicit"` **only** for a finished predecessor handoff) → save `agent_uuid` + `client_session_id` → `sync_state(response_text, complexity, client_session_id=...)` at milestones → `check_working_state()` → `health_check()` if suspect (`onboard`, `process_agent_update`, `get_governance_metrics` underneath).
- **Local continuity (`.unitares/session.json`, `scripts/client/session_cache.py`):** Holds `uuid`, `client_session_id`, `session_resolution_source`, and short-lived proof. Mint fresh (`onboard(force_new=true)`) on new sessions/restarts; if `session_resolution_source` degrades to weak, rerun `/governance-start` or diagnose — never bare-UUID resume.
- **Watcher (`UNITARES_WATCHER_AGENT`, `~/.unitares/watcher/`):** External to this repo. Plugin `SessionStart` (read-only) and `UserPromptSubmit` (host+worktree receipt) surface findings when its explicit Watcher opt-in is configured; without that plugin wiring, visibility remains manual (`python3 "$UNITARES_WATCHER_AGENT" --list-findings --only-open`, `--print-unresolved`, `--surface-pending`, `--resolve|--dismiss <fingerprint> --agent-id <your-uuid>`). Cite fingerprints in commits.
- **Ignore Claude-only state:** `.claude/CLAUDE.md` and `~/.claude/projects/.../memory/MEMORY.md`.
- **Closeout delivery state:** Run `/closeout` or `python3 scripts/dev/workspace_closeout.py` before final replies after edits and report `local_changes` (uncommitted), `unpushed_commits` (local-only), `pushed_branch` (PR/merge unproven locally), or `synced_default` (clean at default upstream) plus any GitHub check; never imply local edits are merged.

<!-- BEGIN SHARED CONTRACT — keep byte-identical across AGENTS.md and CLAUDE.md; scripts/dev/check-shared-contract.sh enforces parity -->

## Execution-cost policy (read first)

- **Core runs free / self-hosted — no *required* metered model-API dependency.** Server, CI, and residents run with zero paid API keys (local Ollama, `GITHUB_TOKEN`-only CI, deterministic CLI tools). Metered models are **opt-in, off-by-default config-gated backends only** (env `base_url` / key). Never add hardcoded cloud model endpoints, metered default CI actions (`anthropics/claude-code-action`), hard SDK imports without local fallback, or inert "just in case" wiring (`scripts/dev/check-repo-scope.sh` Rule 6).

## Measurement authority

**A usage count may retire an instrument. It may never retire a capability.** Zero conflates (1) **never surfaced**, (2) **not reachable** (unwired/errored), (3) **not recorded** (transport-blind), and (4) **genuinely unused** — default to fixing/wiring capabilities.

- ⛔ **Never propose removing, deprecating, or "killing" a capability on a usage count;** report telemetry and what it does not establish.
- ⛔ **"Voluntary" / "unprompted" / "organic" usage is unmeasurable** — tool calls reflect operator-injected context (`scripts/dev/adoption_kpi.py`; `docs/ontology/eisv-proprioception-contract.md`).
- **Rule out zero-states explicitly** before citing a zero ("producer ran and found nothing" ≠ "producer never ran"). Delete kill-only metrics; **a kill retires the LEVER, not the goal.**
- **State deciding standards beforehand:** thresholds/noise floors deciding verdicts are operator choices unless delegated in recorded scope (re-applying an agreed standard needs no re-approval; authorship/persistence never authorizes changing it).
- **Exempt — pre-registered stop rules** (`docs/proposals/registered/eisv-outcome-grounding-stop-rule-v0.md`): never weaken, re-run, or "refresh" them.

## Fleet neutrality

**A resident name (`UNITARES_RESIDENTS`, empty by default) is for display and N=1 calibration partitioning only — never dispatch.** Discriminate behavior by capability tags (`embodied`, `persistent`, `protected`, `cadence.*`, physical-vs-behavioral sensor).

- ⛔ **Never branch on a resident name** (`if label == ...`, label-keyed dicts, roster filters) or **hardcode a roster** (`scripts/dev/check_fleet_identity_leak.py` scans `pyproject.toml` packages plus served dashboard, skill, and schema prose).
- **Comments may cite dated provenance;** lead prose with the mechanism. Add empty-roster assertions in `tests/test_residentless_install.py` (`tests/conftest.py` sets a test roster).
- **Repo-wide scope:** Neutrality applies to the whole repository (including `agents/`, `scripts/ops/`, docs, examples, and config templates); `check_fleet_identity_leak.py`'s scan roots are enforcement coverage, not exemptions. Keep live fleet manifests, schedules, and workstation ops in a separate deployment repo; preserve dated evidence, synthetic fixtures, and attribution.

## Agents are the users

**Decide inside your scope; escalate only what is reserved.** Act without asking on the left column, record what and why, and take the reversible option when unclear ("Should I proceed?" is not a status update). Reserved wins any overlap: without a cited KG `operator-decision`, open potentially reserved changes as a draft PR naming the item and leave for the operator.

| Agents decide | Reserved to the operator |
|---|---|
| Docs, tests and tooling PRs through the merge queue: mark ready and label once validated | Pre-registered stop rules and their thresholds |
| Choosing a review provider; disposing of non-security review findings with reasons | Waiving a reviewer family on a `second_family_paths` diff |
| Closing findings with a `closure_class` and its evidence | Spending: metered APIs, subscriptions, paid compute |
| Telemetry thresholds and noise floors that carry no removal or enforcement authority | New commitments outside this repo: grant text, opening PRs on other projects, public site copy, papers |
| Moving durable facts out of harness memory into the graph, and pointing harness memory at the graph entry | Dismissing a security finding |
| Keeping an existing outside commitment accurate: an open PR's description, a rebase, a citation's link | |
| Auth, identity-enforcement and capability PRs (including new tools, aliases, actions or model channels against [`docs/integration/INTENT_MAP.md`](docs/integration/INTENT_MAP.md)) through the merge queue, once two reviewer families outside the authors have passed (or one, with the operator's recorded waiver; KG decisions `2026-11-20T03:06:05.977062+00:00` #3310, `2026-11-21T09:46:38.842814+00:00`) | |
| Governance-sensitive PRs, including changes to the sensitivity manifest, its checker and its CI workflow: landed once CI is green and two model families outside the authors have reviewed the current head, through the merge queue or, where the queue does not arm one, directly by an agent (operator rulings 2026-11-16 and 2026-11-29, KG decisions `2026-11-16T17:11:18.519463+00:00` (#3311) and `2026-11-29T05:50:52.899897+00:00`) | Changing this table |

- **State mechanism plainly; hedge benefit/effect by evidence class.** Never open mechanism prose with doubt, call unmeasured capabilities overhead, or rebut unmade claims ("does not prevent incidents", "does not replace Git"). Scope lives once in `docs/EVIDENCE_AND_LIMITS.md` and `docs/SCOPE_AND_THREAT_MODEL.md`.
- **KG is authoritative; harness memory is a cache.** Search the KG before acting on remembered paths/decisions. Verify `source-claude-memory` claims against repo artifacts; fix the KG first, then update/drop harness copies.
- **Settled is settled:** check `architectural_decision` / `operator-decision` entries before reopening settled questions; supersede only with new evidence (operator decisions only by the operator).

## Project

Accountability infrastructure for long-running AI agents. UNITARES is a self-hosted, single-operator federation kernel for agent identity, claims and evidence, review, outcomes, and reconstruction, served over MCP and REST (`README.md`, pinned by `scripts/diagnostics/check_doc_drift.py`).

EISV runs synchronously on fresh check-ins to summarize observations over time and return feedback plus an inferred policy recommendation (receipt-only replay adds none; default `observe` governs actuation, not execution). Optional-module separation was adopted 2026-10-10 as staged work under the [boundary proposal](docs/proposals/active/eisv-core-boundary-v0.md); summarize EISV per [the role, runtime and evidence contract](docs/EISV_COMPUTATION.md#role-runtime-and-evidence), keeping defined measurements, intended interpretations, and demonstrated benefit distinct (information-theoretic / free-energy framing remains a research target).

## Stack

- Python 3.14+, asyncio, Pydantic v2, MCP server
- PostgreSQL 17+ with AGE 1.7.0 and pgvector (`db/postgres/Dockerfile.age-vector` ships PG18; native Homebrew PostgreSQL@17 in `docs/install/PLAYBOOK.md`)
- Redis — de-facto primary session/identity store, **not optional** (degraded local-only mode without it; `docs/proposals/archive/redis-retirement-v0.md`)

## Setup

Quickstart via Docker: `docker compose up -d --wait --build` (`.github/CONTRIBUTING.md`). Native install:

1. Install PostgreSQL 17+ with the AGE and pgvector extensions
2. Create a `governance` database
3. Install dependencies: `pip install -e ".[full]" -c constraints.txt`
4. Start: `python src/mcp_server.py --port 8767`
5. Optional service: copy `scripts/ops/com.unitares.governance-mcp.plist` to `~/Library/LaunchAgents/` on macOS (or use host service manager)

## Single-Writer Surfaces

Check `gh pr list -R CIRWEL/unitares --search "in:title,body <surface-keyword>" --state open` (and `CIRWEL/unitares-governance-plugin` when cross-repo) before editing; branch from or comment on any open PR rather than starting parallel work:

- **Migrations:** `db/postgres/migrations/` (`tests/test_migration_registry_versions.py`).
- **Identity / onboarding (coupled across `unitares` + `unitares-governance-plugin`):** docs (`docs/ontology/identity.md`, `commands/governance-start.md`, `skills/governance-lifecycle/SKILL.md`, and this shared contract including `Strict Identity, Simple Contract` / `force_new=true` / `parent_agent_id`) + code (`src/mcp_handlers/identity/`, `src/mcp_handlers/middleware/identity_step.py`, `src/mcp_handlers/support/agent_auth.py`, `src/mcp_handlers/schemas/identity.py`).
- **`docs/ontology/plan.md`:** historical ledger locator (`plan-2026-06-14.md`) — do not append new rows; use `docs/ROADMAP.md` and issues.
- **Hot RFCs:** `docs/proposals/active/plexus-scope.md`, `docs/proposals/active/surface-lease-plane-v0.md`, `docs/proposals/active/surface-lease-plane-phase-a-plan.md`, `docs/proposals/active/beam-footprint-roadmap-v0.md`, `docs/ontology/beam-coordination-kernel.md`.
- **Large test consolidations (`tests/`):** open a draft PR or issue before deleting >~200 lines of tests.
- **Product prose:** `README.md`, `docs/PRODUCT_DEFINITION.md`, `docs/ROADMAP.md` (`scripts/diagnostics/check_doc_drift.py` and `scripts/diagnostics/check_doc_health.py` pin phrasing, not competing rewrites from shared audits).
- **Plugin skill mirror (`unitares-governance-plugin/skills/`):** never hand-sync; `.github/workflows/plugin-skill-sync.yml` and `scripts/dev/open-plugin-skill-sync-pr.sh` own `auto/plugin-skill-sync` (`SKILLS_MANIFEST.sha256`). If unavoidable, title `chore(skills): sync mirror …` so automation yields.

## Before Committing & Review

- **Tests & parity:** Run `./scripts/dev/test-cache.sh` before first commit (`--fresh` forces re-run; `--staged` hashes staged tree and refuses dirty pytest inputs); once pushed, run focused local tests on fixups and let CI gate the full suite. Update tests/mocks in the same commit (pre-push blocks failures). Run `./scripts/dev/check-shared-contract.sh` after editing `AGENTS.md` or `CLAUDE.md`.
- **Implementation review** ([Review workflow](docs/operations/github-workflow-conventions.md#review-workflow)): Substantive diffs seek independent review (`./scripts/dev/review.sh`, `review-requested` label, `no-auto-review` to hold, or subagent/council via `./scripts/dev/review.sh record FILE --reviewer-name <actual reviewer> --independent`; design critique is not implementation review). Fix or `dispose` findings before marking ready.
  - **Gates & shortfalls:** Neutral `review` ("unreviewed", or exit 2 when unavailable — note in body; never retry unavailable providers or fabricate reviews) does not block queueing (`PR_QUEUE_REQUIRED_CHECKS=review` restores gating), **except** `review_policy.json` `second_family_paths`, requiring two passing model families. A `review` of `action_required` (exit 3) still parks the PR (undisposed findings, or one passing model family of two on `second_family_paths`) until resolved or waived by the operator.
  - **Advisory cycle count:** Bounded follow-ups review only the follow-up delta (preserving family coverage, zero full cycles spent); material scope/reasoning shifts need a full pass. A full cycle allows up to 2 families per revision; repeating a family or changing the revision starts another. The count is advisory (operator, 2026-11-29: "i shouldnt have to authorize, can you unrestrict?"): no full review waits for `--authorize-full-review` or a cycle grant, and 10 cycles in all warn for a scope check. Keep reviewing while rounds find real issues; dispose a round of only rebutted or repeated points instead of reviewing again.

## Architecture, Database, and Git Rules

- **Architecture:** `governance_core/` at repo root (`from governance_core import X`). Handlers in `src/mcp_handlers/` use `@mcp_tool`, Pydantic v2 schemas in `src/mcp_handlers/schemas/` (`validate_and_coerce_params` retired), and `lazy_mcp_server as mcp_server` from `shared.py` (patch `{MODULE}.mcp_server`, not `get_mcp_server`).
- **Database:** Reuse running PostgreSQL 17+ + AGE on `:5432` (`pg_isready -h localhost -p 5432`; start `postgres-age` or `brew services start postgresql@17` only on fresh install). Never add extra PG instances, DBs, or migration layers, or run unapproved `DROP`/`TRUNCATE`/`DELETE`.
- **Git safety:** Never use bare `--force`, force-push shared/merged branches or unauthored commits, or run unapproved destructive git commands. Rewriting your own unmerged commits requires **both** `--force-with-lease --force-if-includes` (`git fetch` refreshes remote-tracking refs, defeating `--force-with-lease` alone).

## GitHub Workflow Conventions

Full contract: `docs/operations/github-workflow-conventions.md`.

- **Branches & draft PRs:** `<author>/<topic>-<short-id>` (`ship.sh` `<author>/auto/<timestamp>-<slug>` or `claude/<topic>-<id>`); never push to `main`/`master` or shared branches. Open a **draft PR** for every change (`ship.sh` default; `--direct` docs/tests opt-out; `--auto-merge` only on maintainer request). Ship/deliver/finish/open-PR requests authorize `branch -> commit -> push -> draft PR`.
- **Classification & detection record:** Set `Classification: fix` or `Classification: capability` before readiness. Every `fix` PR carries `Defect-in:` / `Detected-by:` / `Detection-trigger:` / `Detected-at:` / `Detection-record:` (`unknown` / `none` accepted) directly above its signature ([Detection record](docs/operations/github-workflow-conventions.md#detection-record)). Auth/identity-enforcement and `capability` PRs (including `docs/integration/INTENT_MAP.md` additions) are **not** held for the operator: once two non-author reviewer families pass (enforced on `second_family_paths`; obtained and named in the body before ready or `ready-when-validated` on unlisted `_boundary`/capability paths), the owner marks ready and queues.
- **Merge queue & labels (`scripts/ops/pr-babysitter.sh`, `unitares-local/config/pr-queues.json`):** Readiness is agent-declared, never inferred. When CI + required reviews pass collision-free, the owner marks ready + adds `approved-to-merge` — or pre-declares on a draft via `ready-when-validated` (`review` + single `Classification:` required; unlisted capability/auth PRs get two families first and use `approved-to-merge`). Never label another agent's PR unless you completed the 12h adoption route or are its named operator-assigned successor with explicit queue-entry authority. Renew labels after any push or parent merge + revalidation (`--remove-label` then `--add-label`). Put `merge after #N` in the body. **Never run `gh pr merge --auto`** (disarmed unless `operator-armed`; `unitares-governance-plugin` uses manual delivery). End PR bodies with `Model:` + `UNITARES agent:` (copied into squash `[model:<id>]` + body).
- **Governance-sensitive gates (`docs/dev/GOVERNANCE_SENSITIVITY.md`):** Queue arms once two-family `review` passes on the current head (rulings 2026-11-16, 2026-11-29: no `Expected effect:` or 24h veto window). The queue never arms sensitivity manifest/checker/workflow diffs; agents land those directly once CI is green and two non-author families pass.
- **No babysitting:** Never poll PRs on timers or merge base just to clear `behind` (`.github/workflows/draft-base-refresh.yml` is one-PR manual recovery; `no-base-refresh` opts out). Sync only for real conflicts or queue requests.
- **Ownership, single-author-family rule, & successor grants:** Never push to another session's branch (if rejected by unauthored commits, save `backup/*` and build on remote head). On `review_policy.json` `second_family_paths` diffs, **all committers must share one model family** so two of three families stay independent; cross-family successors take delivery only without committing. An owner-requested handover transfers no authority by itself; handovers require a **verified operator instruction** (direct in the successor's session or operator-only channel, never inferred from shared GitHub login/UUID footers) naming the successor's UNITARES UUID and separate scopes (`branch-writing`, `readiness`, `queue-entry`; "handle/land/finish/take over #N" grants all three, excluding waivers/deploys; readiness-only leaves unlabeled drafts ready and unlabeled, clarifying if already labeled). If a grant's origin or scope is ambiguous, leave the PR unchanged. Record grant wording/source/scope + acceptance on the PR, add standalone `Delivery mode: manual` above signatures (`ship.sh --resume` refuses marked/multi-sig PRs permanently), keep opening author's signature last, and place committing successors' signatures above it.
- **12h stuck adoption:** Any `approved-to-merge` PR stuck >=12h (conflict, failing/unreviewed check, stale approval) with **zero PR activity** may be adopted: post handover comment, add `Delivery mode: manual` above signatures (preserving provenance), fix via fast-forward base merges only (no rebase/force-push), review, and remove+re-add `approved-to-merge` once green; yield if owner replies.

## Substrate Tax & Test Notes

MCP handlers run in an anyio task group while asyncpg/Redis use asyncio; inspect sequential handler awaits first on slow paths (`docs/UNIFIED_ARCHITECTURE.md`, *asyncpg, Redis and the anyio scheduler*).

- **asyncpg (`get_db()`):** `ExecutorPool`-wrapped (`src/db/executor_pool.py`) on a dedicated loop thread — call `async with db.acquire() as conn: await conn.fetchval(...)` directly without `run_in_executor` or `asyncio.wait_for`.
- **Redis:** **not** `ExecutorPool`-wrapped — keep `asyncio.wait_for` guards in `identity_step.py`, `persistence.py`, and `session.py`, and guard all new Redis awaits.
- **Loops & AGE tests:** mitigate long-running DB/Redis loops per call site; AGE KG tests error (not fail) without live AGE.

## Strict Identity, Simple Contract

Reads work unbound; writes require accountable identity (`docs/ontology/identity.md`).

1. **Driver start:** `start_session(force_new=true)` (`onboard` underneath); save `uuid` + `client_session_id`.
2. **Same-process writes:** Pass `client_session_id`. Adapters should thread `client_session_id` automatically; without it, calls fall back to the weak transport-fingerprint pin, which can fragment under co-residency and is refused on `sync_state` under `STRICT_IDENTITY_REQUIRED`. Minting with no session or client signal (e.g. bearer-token `/mcp/` or plain REST without `X-Session-ID`, `Mcp-Session-Id`, `X-Client-Id`, or OAuth client id) reports `tier` weak and `caller_proven` false (`baseline` `fresh_identity`) for the minting call itself; confirm threading on the next call via `check_working_state(client_session_id=...)` (`agent_uuid == uuid`) or `identity(client_session_id=...)` (`caller_proven` true). Keep `uuid` + `client_session_id` across context compaction.
3. **Succession:** Mint fresh with `start_session(force_new=true, parent_agent_id=<prior_uuid>, spawn_reason="explicit")` **only** for a finished predecessor (`explicit` records deliberate succession; legacy `new_session` does not).
4. **Subagents:** Usually skip onboarding; if writing, pass `spawn_reason="subagent"` + `parent_agent_id=<driver_uuid>`, reuse that binding, and call `sync_state()` only at meaningful milestones (never just on exit).
5. **Persistent/substrate agents:** Use dedicated substrate identity; ordinary sessions never copy it.

- **Do not:** call bare `onboard()`/`identity()` to guess identity; pass `continuity_token` routinely; treat display names as identity; set `parent_agent_id` from shared workspace alone; or write KG notes before searching.
- **Glossary:** `uuid` (process identity) · `client_session_id` (live-process write proof) · `parent_agent_id` (causal predecessor) · `lineage` (inherited work, not same process) · `continuity_token` (advanced same-process rebind proof).
- **Aliases & discovery:** `start_session` → `onboard`, `sync_state` → `process_agent_update`, `check_working_state` → `get_governance_metrics`, `search_shared_memory` → `knowledge(action="search")`, `store_finding` → `knowledge(action="store")`, `update_finding` → `knowledge(action="update")`, `record_result` → `outcome_event`, `request_review` → `dialectic(action="request")`. `UNITARES_TOOL_ADVERTISEMENT=progressive` (the default) advertises core workflow + `list_tools`/`describe_tool`/`use_tool`; set `UNITARES_TOOL_ADVERTISEMENT=full` (or `GET /v1/tools?mode=full`) when a client or on-disk schema cache needs every schema up front.
- **KG discipline & `ephemeral` shelf life:** Search first; prefer linked corrections or `supersede` over duplicates; store durable corrections, failure modes + fingerprints, and closed mysteries (runbooks go in `docs/`). Tag `operator-decision` only when the operator stated the constraint in their own words or selected a named option (quote it in `details`); agent or council recommendations ratified only by `"proceed"` / `"proceed best"` are `agent-advisory` (with concrete revisit triggers, never operator-owned bans). Tag point-in-time snapshots `ephemeral` (entry shelf life, never session duration) so `KnowledgeGraphLifecycle` (`src/knowledge_graph_lifecycle.py`, `_archive_ephemeral`) archives after 7 days (`include_archived=true` retrieves). Traps: `EPHEMERAL_TAGS` includes `test`/`demo` (never tag durable test findings `test`); permanence (`architectural_decision`/`learning`/`pattern` types or `permanent`/`foundational`/`architecture`/`decision` tags) beats `ephemeral` for retention (`get_lifecycle_policy`), while superseding checks tags alone (`is_permanent_by_tag`).

<!-- END SHARED CONTRACT -->
