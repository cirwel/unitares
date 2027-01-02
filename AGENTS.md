# AGENTS.md — unitares

Machine-facing Codex bootstrap (`docs/guides/CODEX_START.md` is the human quickstart; `unitares-governance-plugin` owns the adapter bundle). Keep `SHARED CONTRACT` byte-identical with `CLAUDE.md` (`scripts/dev/check-shared-contract.sh`).

## Codex-specific wiring

Call `sync_state` sparsely — only at a meaningful milestone with a judgment the substrate cannot infer. Stop-hook `substrate_interpretation` rows, lazy-onboard bootstrap rows, PostToolUse receipts, and hook-parent heartbeats are audit evidence, never agent check-ins, progress, or EISV.

- **Slash commands (`commands/*.md`):** `/governance-start` (onboard/resume; refreshes `.unitares/session.json`), `/checkin` (milestone judgment), `/diagnose`, `/dialectic`, `/closeout` (hygiene, delivery, repo processes).
- **Raw flow:** `start_session(force_new=true)` (add `parent_agent_id=<prior_uuid>, spawn_reason="explicit"` **only** for a finished predecessor handoff) → save `agent_uuid` + `client_session_id` → `sync_state(response_text, complexity, client_session_id=...)` at milestones → `check_working_state()` → `health_check(client_session_id=<your client_session_id>)` if suspect (`onboard`, `process_agent_update`, `get_governance_metrics` underneath).
- **Local continuity (`.unitares/session.json`, `scripts/client/session_cache.py`):** Holds `uuid`, `client_session_id`, `session_resolution_source`, and short-lived proof. Mint fresh (`onboard(force_new=true)`) on new sessions/restarts; if `session_resolution_source` degrades to weak, rerun `/governance-start` or diagnose — never bare-UUID resume.
- **Ignore Claude-only state:** `.claude/CLAUDE.md` and `~/.claude/projects/.../memory/MEMORY.md`.
- **Closeout delivery state:** Run `/closeout` or `python3 scripts/dev/workspace_closeout.py` before final replies after edits and report `local_changes` (uncommitted), `unpushed_commits` (local-only), `pushed_branch` (PR/merge unproven locally), or `synced_default` (clean at default upstream) plus any GitHub check; never imply local edits are merged.

<!-- BEGIN SHARED CONTRACT — keep byte-identical across AGENTS.md and CLAUDE.md; scripts/dev/check-shared-contract.sh enforces parity -->

## How this contract works

This file carries the judgment tools cannot make. Procedure lives in tools and their error messages: when a gate, hook or wrapper refuses, stop and report; never bypass it. A rule enters this file only when no mechanism can enforce it, and the PR that lands a mechanism deletes the matching prose. Detail lives in [`docs/operations/github-workflow-conventions.md`](docs/operations/github-workflow-conventions.md) (delivery, review, queue, successors), [`docs/ontology/identity.md`](docs/ontology/identity.md) (identity) and [`skills/knowledge-graph/SKILL.md`](skills/knowledge-graph/SKILL.md) (KG tagging and lifecycle).

## Execution-cost policy (read first)

**Core runs free / self-hosted — no *required* metered model-API dependency.** Metered models are opt-in, off-by-default, config-gated backends only. Never add hardcoded cloud model endpoints, metered default CI actions, hard SDK imports without local fallback, or inert "just in case" wiring (`scripts/dev/check-repo-scope.sh` Rule 6).

## Measurement authority

**A usage count may retire an instrument. It may never retire a capability.** Zero conflates (1) never surfaced, (2) not reachable, (3) not recorded, and (4) genuinely unused: name which before citing a zero, and default to fixing or wiring the capability.

- ⛔ **Never propose removing, deprecating, or "killing" a capability on a usage count.** "Voluntary" or "organic" usage is unmeasurable, because tool calls reflect operator-injected context. A kill retires the lever, not the goal.
- Thresholds and noise floors that decide a verdict are stated beforehand, and are operator choices unless delegated in recorded scope.
- ⛔ **Pre-registered stop rules** (`docs/proposals/registered/eisv-outcome-grounding-stop-rule-v0.md`): never weaken, re-run, or "refresh" them.

## Fleet neutrality

**A resident name (`UNITARES_RESIDENTS`, empty by default) is for display and N=1 calibration partitioning only — never dispatch.** Discriminate behavior by capability tags (`embodied`, `persistent`, `protected`, `cadence.*`). Never branch on a resident name or hardcode a roster anywhere in the repository; `scripts/dev/check_fleet_identity_leak.py` scans part of the tree, not all of it. Live fleet manifests and workstation ops belong in a deployment repo.

## Agents are the users

**Decide inside your scope; escalate only what is reserved.** Act without asking on the left column, record what and why, and take the reversible option when unclear ("Should I proceed?" is not a status update). Reserved wins any overlap: without a cited KG `operator-decision`, open potentially reserved changes as a draft PR naming the item and leave for the operator.

| Agents decide | Reserved to the operator |
|---|---|
| Docs, tests and tooling PRs through the merge queue: mark ready and label once validated | Pre-registered stop rules and their thresholds |
| Choosing a review provider; disposing of non-security review findings with reasons | Waiving a reviewer family on a `second_family_paths` diff |
| Closing findings with a `closure_class` and its evidence | Spending: metered APIs, subscriptions, paid compute |
| Telemetry thresholds and noise floors that carry no removal or enforcement authority | New commitments outside this repo: grant text, opening PRs outside the operator's repos, public site copy, papers |
| Moving durable facts from harness memory into the graph, and pointing harness memory at the graph entry | Dismissing a security finding |
| Keeping an existing outside commitment accurate: an open PR's description, a rebase, a citation's link | |
| Auth/identity-enforcement and capability PRs (new tools/aliases/actions/channels per [`docs/integration/INTENT_MAP.md`](docs/integration/INTENT_MAP.md)) via queue after two non-author families, operator waiver, or (non-auth/identity, non-`second_family_paths` capability when other non-author families are unavailable) two distinct non-author major generations (KG `2026-11-20T03:06:05.977062+00:00`, `2026-11-21T09:46:38.842814+00:00`, `2027-01-02T20:02:10.380908+00:00`) | |
| Governance-sensitive PRs, including changes to the sensitivity manifest, its checker and its CI workflow: landed once CI is green and two model families outside the authors have reviewed the current head, through the merge queue or, where the queue does not arm one, directly by an agent (operator rulings 2026-11-16 and 2026-11-29, KG decisions `2026-11-16T17:11:18.519463+00:00` (#3311) and `2026-11-29T05:50:52.899897+00:00`) | Changing this table |

- **Honesty is accuracy in both directions.** State mechanism plainly; hedge benefit and effect by evidence class. An under-claim is still a wrong claim: never open mechanism prose with doubt, call unmeasured capabilities overhead, or rebut unmade claims ("does not prevent incidents", "does not replace Git"). Scope lives once in `docs/EVIDENCE_AND_LIMITS.md` and `docs/SCOPE_AND_THREAT_MODEL.md`.
- **KG is authoritative; harness memory is a cache.** Search the KG before acting on a remembered path or decision, and fix the KG before harness copies. Tag `operator-decision` only for the operator's own words or named selection, quoted in `details`; recommendations ratified by `"proceed"` are `agent-advisory`.
- **Settled is settled:** check `architectural_decision` / `operator-decision` entries before reopening a question; supersede only with new evidence (operator decisions only by the operator).

## Project

Accountability infrastructure for long-running AI agents. UNITARES is a self-hosted, single-operator federation kernel for agent identity, claims and evidence, review, outcomes, and reconstruction, served over MCP and REST (`README.md`, pinned by `scripts/diagnostics/check_doc_drift.py`).

EISV runs synchronously on fresh check-ins to summarize observations over time and return feedback plus an inferred policy recommendation (receipt-only replay adds none; default `observe` governs actuation, not execution). Optional-module separation was adopted 2026-10-10 as staged work under the [boundary proposal](docs/proposals/active/eisv-core-boundary-v0.md); summarize EISV per [the role, runtime and evidence contract](docs/EISV_COMPUTATION.md#role-runtime-and-evidence), keeping defined measurements, intended interpretations, and demonstrated benefit distinct.

## Stack

- Python 3.14+, asyncio, Pydantic v2, MCP server
- PostgreSQL 17+ with standard contrib extensions `pgcrypto` and `pg_trgm` (`pgvector` optional for `bge-m3`/HNSW; Apache AGE retired; `db/postgres/Dockerfile.age-vector` ships PG18; native Homebrew PostgreSQL@17 in `docs/install/PLAYBOOK.md`)
- Redis — de-facto primary session/identity store, **not optional** (degraded local-only mode without it)

## Setup

Quickstart via Docker: `docker compose up -d --wait --build` (`.github/CONTRIBUTING.md`). Native install:

1. Install PostgreSQL 17+ (`pgcrypto` and `pg_trgm` ship in stock contrib; `pgvector` optional)
2. Create a `governance` database
3. Install dependencies: `pip install -e ".[full]" -c constraints.txt`
4. Start: `python src/mcp_server.py --port 8767`

## Delivery

- **Validate before committing.** On a named branch, run affected checks (e.g. `python3 -m pytest <test-files>`, `npm test` in `dashboard/`, `./scripts/dev/check-shared-contract.sh` for this contract). Run `./scripts/dev/test-cache.sh` for suite-wide changes (shared fixtures, collection or test configuration), gaps in focused or PR coverage, or explicit requirements.
- **Ship through the tools.** Before `git deliver`, run `python3 scripts/dev/check_detection_record.py --body-file FILE`. Fix local PR metadata yourself from evidence (`unknown` only for missing detection facts), recheck and deliver the signed draft. After required CI and review pass, mark ready and apply `approved-to-merge`. See [queue rules](docs/operations/github-workflow-conventions.md) for eligible `ready-when-validated` drafts.
- **Single-writer surfaces:** check open PRs and run `git surface claim` before editing migrations, identity/onboarding (coupled with `unitares-governance-plugin`), product prose, hot RFCs, or the plugin skill mirror, and before deleting more than ~200 lines of tests. The authoritative list is in [the conventions doc](docs/operations/github-workflow-conventions.md#single-writer-surfaces).
- **Review:** substantive diffs get independent review of the actual diff (`./scripts/dev/review.sh`); design critique such as `consult(purpose="critique")` is not implementation review. `scripts/dev/review_policy.json` `second_family_paths` need two model families outside the authors, and every committer on such a diff shares one family. Never fabricate a review or retry an unavailable provider; note the shortfall instead.
- ⛔ **Never** run `gh pr merge --auto` or poll PRs on timers. Push to another session's branch only under a verified successor grant (the [standing grant](docs/operations/github-workflow-conventions.md#standing-grant) included) or the 12h stuck-PR adoption route ([conventions](docs/operations/github-workflow-conventions.md#adoption)); an owner's request alone transfers nothing.
- **Git and database safety:** never bare `--force`; rewriting your own unmerged commits needs `--force-with-lease --force-if-includes`. Reuse the PostgreSQL on `:5432`; never add instances, databases or migration layers, or run unapproved `DROP`/`TRUNCATE`/`DELETE`.

## Substrate Tax & Code Notes

- `governance_core/` sits at the repo root. Handlers in `src/mcp_handlers/` use `@mcp_tool` and Pydantic v2 schemas in `src/mcp_handlers/schemas/` (`docs/dev/TOOL_REGISTRATION.md`); import `lazy_mcp_server as mcp_server` from `shared.py` and patch `{MODULE}.mcp_server` in tests.
- asyncpg from `get_db()` is `ExecutorPool`-wrapped: await it directly. Redis is not: guard every Redis await with `asyncio.wait_for` (`docs/UNIFIED_ARCHITECTURE.md`). Legacy AGE KG tests skip/error without live AGE.

## Strict Identity, Simple Contract

Reads work unbound; writes require accountable identity (`docs/ontology/identity.md`).

1. **Driver start:** `start_session(force_new=true)` once per process unless your harness already bound it; keep `uuid` + `client_session_id` across compaction and pass `client_session_id` on writes.
2. **Succession:** add `parent_agent_id=<prior_uuid>, spawn_reason="explicit"` **only** for a finished predecessor.
3. **Subagents:** usually skip onboarding; if writing, pass `spawn_reason="subagent"` + `parent_agent_id=<driver_uuid>`.
4. **Persistent/substrate agents** use their dedicated identity; ordinary sessions never copy it.

- **Do not** guess identity with bare `onboard()`/`identity()`, pass `continuity_token` routinely, treat display names as identity, set `parent_agent_id` from a shared workspace, or write KG notes before searching.

<!-- END SHARED CONTRACT -->
