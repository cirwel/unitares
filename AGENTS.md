# AGENTS.md — unitares

Bootstrap for Codex (and other non-Claude) sessions in this repo. This file is the **machine-facing Codex bootstrap**. Content below the `SHARED CONTRACT` markers is kept byte-identical with `CLAUDE.md` — CI (`scripts/dev/check-shared-contract.sh`) enforces parity. Edit shared rules in **both** files; edit the Codex preamble here only.

For the human-facing Codex quickstart, see `docs/guides/CODEX_START.md`.

The installable Codex/Claude adapter bundle is canonical in the companion `unitares-governance-plugin` repo. This file only governs how Codex should behave while working directly inside the `unitares` server repo.

## Codex-specific wiring

Codex exposes synchronous lifecycle hooks, but they do not imply a continuously
running agent. Agent-authored state writing is sparse and has no fixed turn
cadence: call `sync_state` only at a meaningful milestone when you also hold a
judgment the substrate cannot infer. The plugin's Stop hook may add one
automatic `substrate_interpretation` after the turn; that is not an
agent-authored check-in. Lazy onboarding can also write a
synthetic bootstrap row; initialization is not a real check-in. PostToolUse
receipts and optional hook-parent heartbeats are audit evidence only — never
agent runtime, progress, or EISV. Do not manufacture per-tool or per-edit
check-ins.

### Slash commands (`commands/*.md`)

- `/governance-start` — onboard or resume; refreshes local continuity state
- `/checkin` — an agent-authored judgment at a meaningful milestone
- `/diagnose` — identity, state, and operator diagnostics
- `/dialectic` — structured review
- `/closeout` — final workspace hygiene check; reports dirty files, Git delivery state (local vs pushed/merged), and repo-rooted processes; can stash/stop when cleanup is requested

Raw tool flow when slash commands are unavailable: `start_session(force_new=true, parent_agent_id=<prior uuid ONLY when handing off from an exited predecessor>, spawn_reason="explicit")` → save `agent_uuid` + `client_session_id` → `sync_state(response_text, complexity, client_session_id=...)` only at a meaningful milestone when you also hold a judgment the substrate cannot infer → `check_working_state()` for read-only checks → `health_check()` only if system health is suspect. Canonical/raw equivalents are `onboard(...)`, `process_agent_update(...)`, and `get_governance_metrics(...)`.

### Local continuity cache

`.unitares/session.json` is Codex's authoritative local workspace state (not Claude's memory system). It holds `uuid`, `client_session_id`, `session_resolution_source`, and optional short-lived proof material for in-process calls. Helper: `scripts/client/session_cache.py`. On every new session or after a restart, call `onboard(force_new=true)`. Add `parent_agent_id=<saved uuid>, spawn_reason="explicit"` only when this is a real handoff from a finished predecessor, not merely because the cache exists.

If `session_resolution_source` falls back to a weak source, rerun `/governance-start` or diagnose explicitly; do not repair it with bare UUID resume.

### Watcher visibility

The governance plugin can surface Watcher findings when its explicit Watcher
opt-in is configured. SessionStart is read-only; UserPromptSubmit records a
stable host+worktree delivery receipt so one federated client cannot consume
another client's notification. Without that plugin wiring, visibility remains
manual.

This repository ships no Watcher. A deployment that runs one keeps it in its
own deployment repository and names its agent script in
`UNITARES_WATCHER_AGENT`. To see and close findings directly on such a host:

```bash
python3 "$UNITARES_WATCHER_AGENT" --list-findings --only-open   # list open/surfaced findings
python3 "$UNITARES_WATCHER_AGENT" --print-unresolved            # print unresolved block without mutating
python3 "$UNITARES_WATCHER_AGENT" --surface-pending             # print + transition open→surfaced
python3 "$UNITARES_WATCHER_AGENT" --resolve <fingerprint> --agent-id <your-uuid>
python3 "$UNITARES_WATCHER_AGENT" --dismiss <fingerprint> --agent-id <your-uuid>
```

Use `--agent-id` when resolving or dismissing so the audit trail stays attributed. Watcher state lives outside any checkout (`~/.unitares/watcher/`), so commit messages are still useful context when you close a finding.

### What Codex should NOT reference

- `.claude/CLAUDE.md` — Claude-only machine-local overlay.
- `~/.claude/projects/.../memory/MEMORY.md` — Claude's memory system; Codex uses `.unitares/session.json` instead.

### Delivery state is part of closeout

Codex must not leave the operator to infer GitHub state from "tests passed".
Before a final response after edits, run `/closeout` or
`python3 scripts/dev/workspace_closeout.py` and report the delivery line:

- `local_changes` means not committed, not pushed, not merged.
- `unpushed_commits` means committed locally but not pushed.
- `pushed_branch` means pushed, but PR/merge state is not proven by local git.
- `synced_default` means the current checkout is clean and synced with the
  default upstream.

If the operator asks whether something is merged, answer from this delivery
state plus any explicit GitHub check you performed. Do not imply local edits
are merged.

<!-- BEGIN SHARED CONTRACT — keep byte-identical across AGENTS.md and CLAUDE.md; scripts/dev/check-shared-contract.sh enforces parity -->

## Execution-cost policy (read first)

- **The core must run free / self-hosted — no *required* metered model-API dependency.** unitares is user/agent-agnostic, so a metered API (Anthropic / OpenAI / …) must never sit on the *required* default path: the server, CI, and residents must run with no paid key (local Ollama for Watcher, `GITHUB_TOKEN`-only CI, deterministic CLI tools — ruff, the doctor, the surfacing collectors). The guarantee is for *every* installer, not just a funded one: someone with no model budget can always run it. Metered models are **welcome as an opt-in, off-by-default backend** — config-gated (e.g. a `base_url` / key from env) so an operator with credits enables them and an operator without stays free. What's forbidden is *forcing* a paid API on everyone: a hardcoded metered endpoint, a metered CI action (`anthropics/claude-code-action`), or a hard SDK import with no local fallback. Add a metered path only as deferred / opt-in, and never build it inert "just in case." (`scripts/dev/check-repo-scope.sh` Rule 6 enforces this.)

## Measurement authority — what a number may decide

**A usage count may retire an instrument. It may never retire a capability.**

A zero cannot distinguish four states, and only the last is "no value":

1. **Never surfaced** — nothing put it in a caller's context.
2. **Not reachable** — it errored, or was built and never wired.
3. **Not recorded** — the instrument was blind to the transport.
4. Surfaced, reachable, recorded, and genuinely unused.

On 2026-08-01 the operator ruled the #1387 adoption gate's kill criterion too
aggressive: features are often unwired or buggy, so the default is to improve a
capability rather than remove it. That gate's
zero was produced three times in one month by surface defects — #1414 (auth
rejected the caller while reporting `tier: strong`), #1424 (`audit.tool_usage`
never recorded `/mcp` or `/sse` at all), #1442 (timeout) — and never once by
real disinterest.

**Rules:**

- ⛔ **Never propose removing, deprecating, or "killing" a capability on a usage
  count.** Report the count as telemetry and say what it does not establish.
- ⛔ **"Voluntary" / "unprompted" / "organic" usage is not a measurable
  quantity.** Every tool call is conditioned on context the operator controls,
  so a zero measures what was injected, not what was valued. A metric whose
  name presupposes agent volition is measuring a state the system cannot have.
  See `scripts/dev/adoption_kpi.py` and the *What the word does NOT claim*
  section of `docs/ontology/eisv-proprioception-contract.md`.
- **Before citing any zero as evidence, name which of the four states above you
  ruled out, and how.** "The producer ran and found nothing" and "the producer
  never ran" are different findings; do not report them with the same sentence.
- **A measurement whose only purpose is to authorize a kill should be deleted.**
  A measurement that informs — volume, trend, bounce, concentration — stays, as
  telemetry, with no removal authority attached to it.
- **A kill retires the LEVER, not the goal.** A fair zero banks the datum and
  moves to the next lever; it does not close the track.
- **State a deciding standard as a choice before applying it, not afterwards as
  "the method."** If a threshold, control, or noise floor is what turns the data
  into a verdict, it is a judgement call and is decided by the operator unless
  explicitly delegated within a recorded scope. Choosing it silently and reporting
  only the conclusion imports an evaluative frame that was never agreed.
  Applying an agreed standard needs no renewed approval; authorship, identity,
  or persistence alone does not authorize changing it.

**Exempt: pre-registered scientific stop rules.** These constrain the *analyst*
against selective re-runs, not the feature, and are the opposite of the failure
above. Do not weaken, re-run, or "refresh" them — see
`docs/proposals/registered/eisv-outcome-grounding-stop-rule-v0.md` and the individuality-v2
criterion honoured 2026-07-30.

## Fleet neutrality — what a resident name may decide

**A resident name may be read from config and displayed. It may never be branched on.**

Which residents exist is deployment configuration (`UNITARES_RESIDENTS`, empty by
default). Shipped source reads that roster; it never names anybody. A name has two
legitimate jobs: **display** (labels, and presentation order as the roster declares
it) and **N=1 calibration partitioning** (each named resident is its own class, so
the name selects a scale constant). The second is a statistical key, never a
dispatch key. Behavior is discriminated by capability — `embodied`, `persistent`,
`protected`, `cadence.*`, physical-vs-behavioral sensor — never by who the agent is.

**Rules:**

- ⛔ **Never branch on a resident name.** No `if label == ...`, no dict keyed by
  label, no name list filtering a roster. Use the tag that expresses the property
  you need, and add one if it does not exist.
- ⛔ **Never hardcode a roster.** `scripts/dev/check_fleet_identity_leak.py`
  (pre-commit + the `Repo Scope Guard` workflow) fails on a resident name as a
  string literal anywhere in the shipped artifact — `src/`, `governance_core/`,
  `config/`, `agents/sdk/src/`. Its scope must track
  `[tool.setuptools.packages.find]` in `pyproject.toml`.
- **Provenance in a comment is fine and is deliberately not flagged.** A note that
  a threshold has its value because of what a resident did on a date is the reason
  the constant is what it is.
- **Lead with the definition, keep the origin as a footnote.** Explain the general
  mechanism first, then say where it came from.
- **The residentless install is the default, so it is the case to test.**
  `tests/conftest.py` declares a roster for the suite, so nearly every test runs
  fleet-present. Roster-dependent behavior needs a companion assertion in
  `tests/test_residentless_install.py` for the empty roster — the path every
  adopter runs and the one nothing else exercises.

**Neutrality applies to the whole repository**, including `agents/`,
`scripts/ops/`, documentation, examples, and configuration templates. The guard's
current scan roots are enforcement coverage, not exemptions. Optional reference
implementations and supported vendor integrations may remain, but must not
silently select an operator's residents, hosts, workspace, or personal workflow.
Keep actual fleet manifests, schedules, and workstation procedures in the
operator's separate deployment repository (fleet-ops for the maintainer).
Synthetic test fixtures, dated empirical evidence, project attribution, and
repository contributor policy retain their provenance; neutrality is not a
reason to rewrite history or remove supported integrations.

## Agents are the users: who decides, how to describe, where memory lives

UNITARES is built for agents, and agents are its primary users. Four defaults follow.

**Decide inside your scope; escalate only what is reserved.** This table is the
"recorded scope" that *Measurement authority* refers to. For anything in the
left column, act without asking: record what you did and why (PR body or
finding), and the operator vetoes after the fact if needed.

| Agents decide | Reserved to the operator |
|---|---|
| Docs, tests and tooling PRs through the merge queue: mark ready and label once validated | Pre-registered stop rules and their thresholds |
| Choosing a review provider; disposing of non-security review findings with reasons | The governance-sensitivity manifest, its checker and its CI workflow (KG decision `2026-11-16T17:11:18.519463+00:00`, #3311); waiving a reviewer family on a `second_family_paths` diff |
| Closing findings with a `closure_class` and its evidence | Spending: metered APIs, subscriptions, paid compute |
| Telemetry thresholds and noise floors that carry no removal or enforcement authority | New commitments outside this repo: grant text, opening PRs on other projects, public site copy, papers |
| Moving durable facts out of harness memory into the graph, and pointing harness memory at the graph entry | Dismissing a security finding |
| Keeping an existing outside commitment accurate: an open PR's description, a rebase, a citation's link | |
| Auth, identity-enforcement and capability PRs (including new tools, aliases, actions or model channels against [`docs/integration/INTENT_MAP.md`](docs/integration/INTENT_MAP.md)) through the merge queue, once two reviewer families outside the authors have passed (or one, with the operator's recorded waiver; KG decisions `2026-11-20T03:06:05.977062+00:00` #3310, `2026-11-21T09:46:38.842814+00:00`) | |
| Governance-sensitive PRs through the merge queue, after two-family review, an `Expected effect:` line on pause and verdict rates, and the 24-hour operator veto window (KG decision `2026-11-16T17:11:18.519463+00:00`, #3311) | Changing this table |

The reserved column wins any overlap. Unless the operator has explicitly ruled
on it (recorded as a KG `operator-decision` and cited in the PR), open a change
that might touch a reserved item as a draft PR, say which item, and leave it for
the operator. If a case is unclear but sits wholly inside the left column, take
the reversible option and say so in the PR or finding. "Should I proceed?" is
not a status update.

**Describe what it does plainly; hedge what it achieves.** Evidence classes
govern claims of benefit, effect or generality. They do not govern descriptions
of mechanism. "`start_session` binds later writes to a process identity" is
stated flat. "Binding reduces misattribution" carries its evidence class. Do not
open a description of a working mechanism with doubt. Do not call a capability
overhead or ceremony until you have measured it against the alternative route.
Do not disclaim claims the project does not make: lines such as "UNITARES does
not prevent incidents" or "it does not replace Git or handoff notes" rebut
positions nobody took, read as apology, and repel adoption. Lead with what was
shown or built; state scope once, in `docs/EVIDENCE_AND_LIMITS.md` and
`docs/SCOPE_AND_THREAT_MODEL.md`, and keep process discipline in the repository
rather than in reader-facing prose (operator direction 2026-11-01; site copy
follows `cirwel-site` `EDITORIAL.md` §4).

**Shared memory is the source; harness memory is a cache.** Durable facts about
this project live in the knowledge graph, where every harness can read them:
decisions, paths, outside commitments, closed mysteries. Harness-private memory
(Claude memory, Codex continuity files) may point into the graph but must not
outlive it. A row imported from harness memory (tagged `source-claude-memory`)
is that harness's claim, not the source. When the two disagree, check the
artifact itself (the file, path, PR or record). Fix the graph entry first if it
is wrong, then update or remove the harness copy. From then on the graph is
authoritative. Search the graph before acting on a remembered path or decision.

**Settled is settled.** Before reopening a design or value question ("is review
worth it", "is X better than Y"), search for an `architectural_decision` on it.
If one exists, work within it. Reopen it only with new evidence, by superseding
that entry with the evidence attached. Agents may supersede decisions inside the
left column; an operator decision is superseded only by the operator. Record
each new operator decision the same way, so the next session finds the answer
instead of asking again.

## Project

Accountability infrastructure for long-running AI agents. UNITARES is a self-hosted, single-operator federation kernel for agent identity, claims and evidence, review, outcomes, and reconstruction, served over MCP and REST. Describe it that way: the wording is owned by `README.md` and pinned by `scripts/diagnostics/check_doc_drift.py`.

EISV is the integrated check-in instrument: successful fresh check-ins run it synchronously to summarize observations over time and supply feedback and an inferred policy recommendation. Receipt-only replay supplies no new assessment. The default `observe` posture controls actuation, not whether EISV runs. The operator adopted optional-module separation on 2026-10-10 as staged architecture work; the [boundary proposal](docs/proposals/active/eisv-core-boundary-v0.md) and its standing review conditions still govern implementation. Use [the role, runtime and evidence contract](docs/EISV_COMPUTATION.md#role-runtime-and-evidence) when summarizing it. Preserve the distinction between defined measurements, intended interpretations and demonstrated benefit; neither integration nor an inconclusive evaluation settles usefulness. The information-theoretic / free-energy formulation remains a research target.

## Stack

- Python 3.14+, asyncio
- PostgreSQL 17+ with AGE 1.7.0 (Apache Graph Extension) and pgvector: the Docker image `db/postgres/Dockerfile.age-vector` ships PG18, and a native install (for example Homebrew PostgreSQL@17, `docs/install/PLAYBOOK.md`) is also supported
- Redis — de-facto primary session/identity store, **not optional** (boots in degraded local-only mode without it, but most live sessions exist only in Redis; see `docs/proposals/archive/redis-retirement-v0.md`)
- Pydantic v2 for parameter validation
- MCP (Model Context Protocol) server

## Setup

On a fresh machine the quickest path is Docker: `docker compose up -d --wait --build` starts Postgres + AGE + pgvector, Redis, the lease plane and the server (`.github/CONTRIBUTING.md`). For a native install:

1. Install PostgreSQL 17+ with the AGE and pgvector extensions
2. Create a `governance` database
3. Install dependencies: `pip install -e ".[full]" -c constraints.txt`
4. Start: `python src/mcp_server.py --port 8767`
5. Optional, to run it as a service: on macOS, copy `scripts/ops/com.unitares.governance-mcp.plist` to `~/Library/LaunchAgents/` and fill in paths/tokens (see template comments); elsewhere, use the host's service manager

## Before Starting Work on a Single-Writer Surface

A single-writer surface is one where only one branch can land at a time without conflict — slot collisions, semantic merge conflicts, or strategy-divergent fixes that obsolete each other. Parallel sessions converging on one produce collisions; the 2026-04-29 migration-drift incident (#236 + #237) is the canonical example.

Before touching one, run `gh pr list -R CIRWEL/unitares --search "in:title,body <surface-keyword>" --state open`, and the same against `CIRWEL/unitares-governance-plugin` for cross-repo surfaces. If an in-flight PR exists, comment there or branch from its head — do not start a parallel attempt.

Surfaces:

- **Migration slots and migration-drift fixes** — `db/postgres/migrations/`. CI-gated by `tests/test_migration_registry_versions.py`, which fails when a file registers a slot other than its own; session-level coordination still avoids wasted parallel work.
- **Identity / onboarding — docs AND implementing code are one coupled surface** — docs (`docs/ontology/identity.md`, `commands/governance-start.md`, `skills/governance-lifecycle/SKILL.md`, the `AGENTS.md`/`CLAUDE.md` shared contract including the `Strict Identity, Simple Contract` block below, the `force_new=true` / `parent_agent_id` posture) AND code (`src/mcp_handlers/identity/`, `src/mcp_handlers/middleware/identity_step.py`, `src/mcp_handlers/support/agent_auth.py`, `src/mcp_handlers/schemas/identity.py`). Treat as a single writer-locked region, not as separate doc/code workstreams. These also flow across two repos (unitares + gov-plugin); check both.
- **`docs/ontology/plan.md`** — chronological state ledger; two sessions appending rows in the same window collide trivially. If a session is already editing it, branch from its head rather than starting parallel.
- **Active proposal/RFC docs in hot phase** — the Plexus / lease-plane / BEAM thread (`docs/proposals/active/plexus-scope.md`, `surface-lease-plane-v0.md`, `surface-lease-plane-phase-a-plan.md`, `beam-footprint-roadmap-v0.md`, `beam-coordination-kernel.md`). Restructure-during-flight is normal here; same rule as plan.md.
- **Large test-layout consolidation** — `tests/`. Before deleting more than ~200 lines of tests, surface intent in a draft PR or issue first; a stale −3496 diff (`feat/agentskills-compat`) was lost to drift this way.
- **Reader-facing product prose** — `README.md`, `docs/PRODUCT_DEFINITION.md`, `docs/ROADMAP.md`. Not slot-based: the collision is semantic, two sessions rewriting neighbouring paragraphs from the same brief. Four PRs touched `README.md` over 2026-09-16/17, and two sessions worked the *same* recommended-rewrites table from `docs/ontology/competitive-analysis-2026-09.md` without either knowing: #2277 landed the A2A boundary and the record exports, then #2280 rebased onto them and discarded its own versions of both. A shared source document is the tell — if a table or audit lists the edits, assume someone else has the same list. The positioning lints (`PUBLIC_POSITIONING_CHECKS` in `scripts/diagnostics/check_doc_drift.py`, `_CONTESTED_CLAIMS` in `check_doc_health.py`) pin the product *sentence* and the retired wordings; they will not notice a duplicated paragraph or a competing phrasing of the same idea, so coordination is the only control that applies here.
- **The plugin skill mirror** — `unitares-governance-plugin/skills/`. Do not sync it by hand. `.github/workflows/plugin-skill-sync.yml` (every master push that touches `skills/`) and an operator's local deploy wrapper both run `scripts/dev/open-plugin-skill-sync-pr.sh`, which keeps exactly one sync PR open on `auto/plugin-skill-sync` and closes it once it is no longer needed. A hand-made sync PR races that one and conflicts on `SKILLS_MANIFEST.sha256`; two landed within twenty minutes on 2026-09-26. If one is truly unavoidable, title it `chore(skills): sync mirror …`: the automation steps aside for that title and no other.

This section protects against wasted parallel work across agents, not just mistakes within one session. The deeper fix is upstream of any single agent: do not run multiple agents on the same single-writer surface in the same window.

## Before Committing

- **Run `./scripts/dev/test-cache.sh` before the first commit in a local change sequence** (tree-hash cache — skips if tests already passed against this exact test input tree; use `--fresh` to force a re-run)
- Use `./scripts/dev/test-cache.sh --staged` when validating a staged subset; it hashes the staged commit candidate and refuses to run if unstaged/untracked files would affect pytest
- After a branch is pushed and GitHub CI is running the full gate, do not restart local full `test-cache` runs for every fixup; run focused local tests for the touched behavior, push, and let CI be the final full gate
- **If you edit `AGENTS.md` or `CLAUDE.md`**, also run `./scripts/dev/check-shared-contract.sh` to confirm the shared block stayed in sync
- Fix any test failures your changes introduce — do not commit broken tests
- If you change a function's behavior or signature, update its tests in the same commit
- If you do a mechanical refactor (renames, import changes), update affected test mocks before committing
- The pre-push hook will block pushes with test failures
- **Review is collaboration, proportional to the change (operator direction, 2026-10-14).** Substantive work gets a useful independent perspective when available: a fresh-context reviewer, a human, or a council that examined the actual diff and relevant context. These are alternative ways to do the review. Record a completed council or subagent review with `review.sh record FILE --reviewer-name <actual reviewer> --independent`; do not run a second review merely because the first used a different workflow. Design advice alone is not implementation review. Sensitive paths in `review_policy.json` still require coverage from two actual model families; a council name or synthesis does not invent family coverage.
- **Review is advisory and best-effort; it does not gate merging, except on auth paths (operator decision, 2026-10-08).** Local and cloud authors can request the same shared runner by adding `review-requested` to their PR (drafts stay draft). The opted-in host posts diff-bound results on the PR and supplies required model families one attempt per tick, within existing budgets. `no-auto-review` holds the request. A label is a request, not proof that a host is running. Direct local review with `./scripts/dev/review.sh` remains available. Read completed findings and fix or `dispose` them. When none can run (a cloud session, a disabled provider in `scripts/dev/review_providers.json`, exit 2), say so in the PR body and continue; exit 3 (a sensitive diff with one passing family of two) is different, since that check stays `action_required` and the PR stays parked until a second eligible family passes or the operator grants a waiver; never retry an unavailable provider repeatedly, and never record a review you did not get. A neutral `review` check means "unreviewed", not "failed", and the merge queue no longer waits on it (`PR_QUEUE_REQUIRED_CHECKS=review` restores that), except when the diff touches a `review_policy.json` `second_family_paths` file: there the queue arms only once `review` passes. A `review` of `action_required` still parks the PR in the queue: undisposed findings, or a `review_policy.json` path with one passing model family of two. Findings on a diff you know about are yours to fix or `dispose` before marking ready. Preserve completed full reviews: bounded corrections and clarifications receive independent review of the complete follow-up delta, which retains the original model-family coverage. Material scope changes, invalidated prior reasoning, serious findings or uncertainty require a full pass. Follow-ups do not consume full cycles. Budget three full review cycles, each allowing up to two distinct model families on the same revision; a cycle that found a P0/P1 (or unlabelled) finding does not count toward the three, and ten cycles in all triggers a convergence warning and scope reassessment, not an automatic stop (operator refinement, 2026-10-21). The three-cycle redundancy budget, provider limits and mandatory model-family coverage still apply. Repeating a family or changing the revision starts another cycle. After cycle three, an additional full cycle requires an explicit `--authorize-full-review REASON` (usable under App credentials; operator direction, 2026-10-24) or a revision-bound, expiring PR comment (`--review-cycle-grant COMMENT_ID`). Operator waivers remain separate. Neither budget nor approval is a reason to repeat unchanged review work. Details: [Review workflow](docs/operations/github-workflow-conventions.md#review-workflow).

## Architecture Patterns

- **governance_core lives in this repo** at top-level `governance_core/` (pure Python). Code in `src/` imports it as `from governance_core import X`.
- **LazyMCPServer**: All handler modules import `lazy_mcp_server as mcp_server` from `shared.py` (single definition, no per-file copies). Tests patch `{MODULE}.mcp_server` not `get_mcp_server`.
- **Pydantic validation**: Parameter validation uses Pydantic schemas in `src/mcp_handlers/schemas/`. Legacy `validate_and_coerce_params` is removed.
- **Handler modules**: Each in `src/mcp_handlers/`, decorated with `@mcp_tool`.

## Database

- PostgreSQL 17+ on port 5432 with AGE graph extension
- Use the instance already running on the host (check below). Start one only on a fresh install: the compose `postgres-age` service, or a native service such as `brew services start postgresql@17`
- Check connectivity: `pg_isready -h localhost -p 5432`
- Do NOT create additional PostgreSQL instances, databases, or migration layers

## Git Rules

- **Do not force-push in a way that can lose work.** The rule is about work loss, not about rewriting history as such: amending your own un-merged commit — a message fix, a squash of your own commits — is fine. Push it with **both** `--force-with-lease --force-if-includes`. Both are required, and `--force-with-lease` alone is not the safeguard it is widely assumed to be: it only checks that the remote ref still matches your *remote-tracking* ref, so any `git fetch` since your last integration silently refreshes the lease and the next force-push destroys a colleague's commit without warning. Agent sessions fetch constantly, so this is the normal case, not a corner case. `--force-if-includes` closes it by additionally requiring that what you are about to overwrite is already reachable from your local history. Never force-push a shared or already-merged branch, never force-push over a commit you did not author, and never use bare `--force`.
- Do not run destructive git commands without explicit user approval
- Do not run DROP/TRUNCATE/DELETE on the governance database without explicit user approval

## GitHub Workflow Conventions

Codex and Claude share one delivery contract so concurrent sessions stay predictable. Full reference: `docs/operations/github-workflow-conventions.md`.

- **Branch naming — one pattern, author-prefixed:** `<author>/<topic>-<short-id>` where `<author>` identifies who is making the change — an agent (`claude`, `codex`) or a contributor handle — for parallel attribution. Both `ship.sh`'s `<author>/auto/<timestamp>-<slug>` and the web harness's `claude/<topic>-<id>` satisfy this shape. Never push to `main`/`master`.
- **Delivery — draft PR for everything:** every session lands its work as a draft PR, regardless of agent and regardless of whether the change is runtime code or docs/tests. The merge queue is the merge gate (next bullet), and the maintainer can veto. Do NOT direct-push to a shared branch. `ship.sh` enforces this: its default `auto` route opens a draft PR for every change (`--direct` opts out for docs/tests-only pushes; `--auto-merge` only when a maintainer explicitly asks).
- **Landing goes through the merge queue, entered by the delivery owner's label:** once validation passes, an authorized delivery owner applies the `approved-to-merge` label when marking the PR ready. A readiness-only successor leaves an unlabeled draft PR ready and unlabeled until a later verified queue-entry grant and fresh validation; an existing queue label requires operator clarification. The operator's `scripts/ops/pr-babysitter.sh` arms one labelled PR at a time in label order, and waits on any "merge after #N"; GitHub merges it when the required checks pass. The label covers the PR's content as it stood: after a further push, once validation passes again, renew it by removing and re-adding it (`gh pr edit <n> --remove-label approved-to-merge`, then `--add-label approved-to-merge`); adding a label that is already there records nothing. Never label another agent's PR unless you have completed the adoption below or are its specifically named operator-assigned successor with explicit queue-entry authority. Ownership here means delivery responsibility, not authorship; see the successor handoff below. Never arm with `gh pr merge --auto` yourself: the queue disarms any arm it did not make (the operator's own arm needs the `operator-armed` label first), and two armed PRs are the parallel CI re-run the queue exists to prevent. The maintainer vetoes by removing the label, and a governance-sensitive PR (CI labels PRs touching enforcement constants, and the queue checks the diff against the same manifest itself) gets a veto window first: the queue arms it only after its `review` check has passed with two model families, its body states the effect on pause and verdict rates on a line starting `Expected effect:`, and 24 hours have passed since the current `approved-to-merge` label went on, which re-labelling restarts (operator ruling, 2026-11-16). A diff touching the sensitivity manifest, its checker or its CI workflow is still never armed by the queue: the operator merges it by hand (`docs/dev/GOVERNANCE_SENSITIVITY.md`). This queue engine also runs across the `cirwel` repositories enrolled in the fleet-ops queue registry (`unitares-local/config/pr-queues.json`); `unitares-governance-plugin` disallows auto-merge and uses manual delivery. The gate exists for coordination, which the queue does more reliably than hand-merging (operator decision, 2026-09-27). Once labelled, a PR lands without anyone touching it, so an unmerged green PR is never a reason to watch. End an agent PR body with the global `Model:` / `UNITARES agent:` signature; the queue copies a compact valid model identifier into the squash subject as `[model:<identifier>]`, and both signature lines into the squash body, because PR labels are not part of the landed Git object. The token is self-reported attribution, not verified provenance.
- **Never babysit the queue.** Do not poll a PR on a timer, and do not hand-merge the base into your own branch merely to clear `behind` — that burns a full CI cycle without advancing readiness. `docs/operations/github-workflow-conventions.md` §4 is explicit: *do not write or run an update-branch babysitter for this repo.* Ready PRs are updated one at a time by the operator's queue. Drafts stay pinned to their reviewed head; `.github/workflows/draft-base-refresh.yml` is a manual, one-PR recovery action, never a schedule or all-draft sweep. Use `no-base-refresh` when a deliberately pinned draft must also reject that manual action. If a draft is green and behind, say so once and stop. Sync once only for an actual conflict repair or when the PR becomes ready and the queue requests it; a moving base does not invalidate unchanged evidence.
- **A PR branch belongs to its delivery owner:** the opening session is the initial delivery owner; a completed handover or adoption can transfer that responsibility within its recorded scope. Keep the opening author's `Model:` / `UNITARES agent:` signature last in the PR body as stable authorship attribution. Put each committing successor's paired signature above it; delivery-only actors identify themselves in the grant/adoption comment, without claiming authorship. Before exercising any handover, successor grant or adoption, add the standalone line `Delivery mode: manual` above the signatures. That marker stays for the life of the PR, even for a partial or later-ended grant. Delivery authority comes from the recorded, verified scopes, never the terminal signature; all delivery after a handover uses the manual PR path. `ship.sh --resume` refuses a marked PR (or one carrying multiple agent signatures) for every session, including the opening author. Do not push commits to another session's PR branch — a shared `claude/` prefix or commit author does not make it yours. On a PR whose diff touches a `review_policy.json` `second_family_paths` file, every committer must come from one model family (operator ruling, 2026-11-20): there are three families and the gate needs two outside the authors, so a second author family leaves one reviewer and the PR then needs an operator waiver (#3222 waited 13 days on exactly that). A successor from another family takes delivery only (readiness, label, dispositions, PR text) and commits nothing; if a commit from another family is unavoidable, say on the PR first that it costs a reviewer family. Comment on the PR, or branch from its head and open your own draft PR with "merge after #N"; an owner-requested handover transfers no authority by itself. The operator must confirm it through the verified instruction route below, naming the successor by UNITARES agent UUID and stating separately whether branch writing (commits and pushes), readiness, and queue-entry are authorized. Record the owner's request, the operator grant's source and scope, and the successor's acceptance on the PR, and add `Delivery mode: manual` above the PR body signatures. A shared GitHub login, PR comment or UUID footer alone does not verify the request or transfer authority. If your push is rejected because the remote has commits you did not author, keep a local `backup/*` branch, build on the remote head, and never force-push over it. A queued PR stuck for 12 hours with no word from its owner may be adopted (next bullet). Full rule: `docs/operations/github-workflow-conventions.md` (*Branch ownership*).
- **A stuck queued PR may be adopted:** when a PR carrying `approved-to-merge` has been stuck for 12 hours (conflicting, a required check failing or unreviewed, or its approval stale) with no activity on the PR at all in that time (no commit, comment, review or label change from anyone, since sessions share one GitHub account and cannot be told apart), any agent may take it over. First post a handover comment on the PR saying so and add the standalone line `Delivery mode: manual` above the PR body signatures; completing this adoption makes you the delivery owner, including authority to renew the queue label after validation. Preserve the original author's provenance. Then fix it on the same branch with fast-forward pushes only (merge the base in, never rebase or force-push), run the review, and renew the label (remove, then add) once validation passes. If the owner replies on the PR, stop and hand it back. Sessions rarely leave a trace that identifies them, so waiting for an owner nobody can find is what this replaces (operator decision, 2026-09-27).
- **Delivery requests authorize delivery:** when a maintainer asks to ship, finish, deliver, open a PR, or otherwise complete a delivery workflow, the working agent may assume branch -> commit -> push -> draft PR is in scope and should not ask for a second confirmation just to push or open the draft PR.
- **Classify before readiness:** the owning agent puts `fix` or `capability` in the PR body. Fixes, friction reduction, tooling, tests and docs proceed after validation. The 2026-10-09 feature freeze was lifted by the operator on 2026-10-15 (KG decision `2026-10-15T06:03:44.876094+00:00`). Disagreement belongs in a review comment. Scientific and governance-sensitive gates remain. Neither an auth or identity-enforcement diff (operator ruling, 2026-11-20, KG decision `2026-11-20T03:06:05.977062+00:00`, #3310) nor a `capability` PR (including one that adds a tool, alias, action, instrument or model channel against `docs/integration/INTENT_MAP.md`; operator ruling, 2026-11-21, KG decision `2026-11-21T09:46:38.842814+00:00`) is held as a draft for the operator: its gate is two reviewer families outside the authors, and its owner marks it ready and labels it once both have passed. On a `review_policy.json` `second_family_paths` file the `review` check enforces that. A `capability` or an auth/identity-enforcement change in a file that list leaves out (`_boundary` names the unlisted access-decision files) passes `review` on one family, so there the owner gets the second family's review before marking ready, and before applying `ready-when-validated` (the queue would otherwise promote the PR on the one family `review` saw), and names both families in the PR body; with no second family available, the PR waits for one or for the operator's word, as on a listed path. A `fix` PR also records who noticed the defect it fixes, in the `Defect-in:` / `Detected-by:` / `Detection-trigger:` / `Detected-at:` / `Detection-record:` block directly above its signature; `unknown` is accepted in every field, and the `detection-record` check fails a fix PR without it (operator ruling 2026-11-18; full rule: `docs/operations/github-workflow-conventions.md`, *Detection record*).
- **Mark-ready and merge are separate deliberate acts:** a draft PR means "visible, not claiming merged." Marking ready and applying `approved-to-merge` are the delivery owner's acts within its recorded authority (next bullet); merging is the queue's. Each happens only after CI is green and no collision with an in-flight branch (see the single-writer-surface rules above).
- **Readiness is agent-declared, never operator-inferred:** the delivery owner marks a PR ready once validation passed (CI green; review run where available, see Review above). Until then, draft means "still working — hands off." Ask a silent owner through the project channel when available. When the session will end before CI and review return, the delivery owner may declare readiness in advance by labelling its own draft `ready-when-validated` (`gh pr edit <n> --add-label ready-when-validated`): the queue marks that PR ready and applies `approved-to-merge` once the declared content has passed CI and its `review` check, which is always required on this route. The label carries the same authority as `approved-to-merge`, takes a PR whose body states a single classification (`Classification: fix`, or `Classification: capability` when the diff touches a `second_family_paths` file so `review` enforces two model families without a waiver; on an unlisted `capability` or auth change `review` passes on one family, so the owner gets two reviewer families first and marks ready with `approved-to-merge` directly), and lapses on a later push until it is removed and re-added; removing it withdraws the declaration. This is the owner's declaration carried out later, not an inference from green checks: an undeclared draft is still never touched. If the owner cannot return, the operator may override readiness or assign a named successor by UNITARES agent UUID through a verified operator instruction, either on the PR or directly to that successor. A direct readiness override must be recorded in a PR comment with its source and scope; it does not authorize queue entry. The grant must separately state branch-writing, readiness, and queue-entry authority; one scope does not imply another. One form states all three at once (operator ruling, 2026-11-20): a direct operator instruction to a session to handle, land, finish or take over a named PR grants branch-writing, readiness and queue entry for that PR. It grants no operator waiver and no deployment, which are asked and recorded separately, and a narrower instruction ("mark #N ready", "fix CI on #N") grants only what it names. Verify the operator origin from a direct instruction in the successor's operator session or an independently established operator-only channel; a GitHub login, author association, UUID footer, or an agent's acceptance comment alone is not proof, since agents may share credentials. If origin or scope is ambiguous, leave the PR unchanged until the operator confirms it directly. Before acting, record the grant's relevant wording, source and scope on the PR, then acceptance and the successor's own attribution, and add `Delivery mode: manual` above the PR body signatures; preserve the original author's provenance. Acceptance transfers delivery ownership only for the granted operations: readiness-only authority never permits `approved-to-merge` or merging. A direct grant and a verified PR-comment grant use this same recording rule. Verify the current head, CI, review coverage, unresolved findings, collisions and ordering before exercising the grant. Silence, age and green checks do not transfer ownership; the separate stuck-queue adoption rule above remains available with its existing conditions. Put ordering such as "merge after #N" in the PR body. A stacked PR's approval loses coverage when the parent lands, so its authorized delivery owner renews the label after validation. A readiness-only successor may mark an unlabeled draft PR ready but leaves it unlabeled; if a queue label is already present, seek operator clarification before acting. After a later verified queue-entry grant is recorded and accepted, the authorized successor revalidates the current head and applies `approved-to-merge`. The 12-hour adoption route applies only to a PR that already carries that label; the queue merges it.

## Substrate Tax: anyio-asyncio Coupling

The MCP SDK runs handlers inside an anyio task group; asyncpg and Redis run on asyncio. Awaiting either from a handler on the shared loop can hold connections across unrelated awaits, and a ~60× in-handler amplification on the governance-MCP request path (2026-05-04) was first read as that coupling. The attribution did not survive the experiment it was registered against: PR #350 took the 3221-await `load_metadata_async` loop off the request path, the floor closed to sub-200ms, and `docs/proposals/active/beam-footprint-roadmap-v0.md` (V0.2 RESOLUTION) records that floor as the await loop rather than the scheduler. Every floor raised since resolved Python-side as well (#354, #360, #361, #533), so diagnose a slow handler as sequential awaits in our own loops first. The mechanism now has no measured instance, which is not the same as absence: its signature is one of six wired coordination-failure sub-types, five have never fired, and the window behind the zero ran well below reference write load — a coverage state, so the four-state rule above applies before citing it in either direction. Whether to keep or retire the framing is an operator call the roadmap has deliberately left open; the rules below stand either way, because they are cheap and independent of it. The full account — measurements, the re-attribution, and the retired workaround patterns — lives in `docs/UNIFIED_ARCHITECTURE.md` under *asyncpg, Redis and the anyio scheduler*.

Rules for new code:

- **asyncpg:** `get_db()` returns an `ExecutorPool`-wrapped backend (PR #218, `src/db/executor_pool.py`) whose operations run on a dedicated thread with its own event loop, so the anyio task group never sees an asyncpg await. Use `async with db.acquire() as conn: await conn.fetchval(...)` directly. Do not add `run_in_executor` or `asyncio.wait_for` wrappers for asyncpg work.
- **Redis:** async Redis clients are **not** ExecutorPool-wrapped. Keep the existing `asyncio.wait_for` guards in `identity_step.py`, `persistence.py`, and `session.py`, and guard new Redis awaits the same way.
- **Long-running loops that touch DB/Redis** (the Sentinel loop, PR #290, is the precedent): mitigate at the call site and record it. Each such fix is one workaround at one site, not closure of the class.

## Known Test Notes

- Knowledge graph AGE tests require a live AGE connection (errors, not failures, when unavailable)

## Strict Identity, Simple Contract

Strict identity is a write gate. Reads may work without a bound caller; writes
must be accountable. Agents should not need the full identity ontology for the
normal path.

Operational rules:

1. Start each driver with `start_session(force_new=true)` (`onboard` is the
   canonical tool underneath). Save the returned `uuid` and `client_session_id`.
2. For later check-ins and writes in the same running process, pass
   `client_session_id`. Adapters should do this automatically. If your adapter
   does not thread it, the server falls back to the weak transport-fingerprint
   pin, which can fragment under co-residency; under `STRICT_IDENTITY_REQUIRED`
   a `sync_state` resolved that way is refused. When the minting call carries
   no session or client signal of its own (bearer-token `/mcp/` or plain REST
   with no `X-Session-ID`, `Mcp-Session-Id`, `X-Client-Id` or OAuth client
   id), the `start_session` response reports `tier` weak and `caller_proven`
   false, with `baseline` `fresh_identity` and a `session_source` naming how
   the server inferred that call (`ip_ua_fingerprint`, for example): that
   describes the minting call, not whether later calls are threaded. Confirm
   threading on the next call:
   `check_working_state(client_session_id=...)` returning your `uuid` as
   `agent_uuid`, or `identity(client_session_id=...)` reporting
   `caller_proven` true. A context compaction is the same running process:
   keep the `uuid` and its `client_session_id` rather than minting
   (`docs/ontology/identity.md`, *Compaction*).
3. To continue prior work in a fresh process, mint fresh and declare the cause:
   `start_session(force_new=true, parent_agent_id=<prior_uuid>, spawn_reason="explicit")`.
   Use this only for a real handoff from a finished predecessor. `explicit` is
   the reason that records intentional succession; `new_session` is the legacy
   descriptive reason and does not, by itself, establish that the inheritance
   was deliberate.
4. Short dispatched subagents usually should not onboard. If one needs its own
   identity, use `spawn_reason="subagent"`, set `parent_agent_id=<driver_uuid>`,
   and reuse its binding for later writes. Having an identity creates no
   check-in quota: use `sync_state()` only at a meaningful milestone when you
   also hold a judgment the substrate cannot infer, never merely because the
   subagent is exiting.
5. Persistent/substrate agents use their dedicated substrate identity pattern.
   Ordinary sessions should not copy that pattern.

Do not do these in normal agent code:

- Bare `onboard()` or `identity()` as a way to guess identity.
- Passing `continuity_token` on every call.
- Treating a display name as identity.
- Declaring `parent_agent_id` just because another session shares the workspace.
- Writing KG notes before searching for an existing entry.

Minimal glossary:

- `uuid`: the server record for this process identity.
- `client_session_id`: the proof string for this running process. Use it on
  writes; do not treat it as cross-process selfhood.
- `parent_agent_id`: a causal pointer to the process whose work this process is
  inheriting.
- `lineage`: "this process inherited work from that one," not "this process is
  that one."
- `continuity_token`: advanced same-live-process rebind proof. Not part of the
  normal workflow.

Friendly workflow aliases: `start_session` -> `onboard`, `sync_state` ->
`process_agent_update`, `check_working_state` -> `get_governance_metrics`,
`search_shared_memory` -> `knowledge(action="search")`, `store_finding` ->
`knowledge(action="store")`, `update_finding` -> `knowledge(action="update")`,
`record_result` -> `outcome_event`, and `request_review` ->
`dialectic(action="request")`.

Shared-memory (KG) write discipline: search before writing. If a related entry
exists, prefer a linked correction or `supersede` over a fresh note. Store when
a future agent would search for this and not already find it: a correction to a
prior conclusion, a non-obvious failure mode plus its fingerprint, or a closed
mystery. Tag `operator-decision` only when the operator stated the constraint in
their own words or selected a named option (quote it in `details`); agent or
council recommendations ratified only by `"proceed"` / `"proceed best"` are
`agent-advisory` (with concrete revisit triggers, never operator-owned bans).
Operational runbooks and step lists belong in `docs/`, not KG notes.

Tag recurring point-in-time snapshots `ephemeral`. This is a claim about the
content's shelf life, never about the writer's. A session that ends in an hour
can still record something permanent, and must not tag it `ephemeral` on the
grounds that the session was short-lived. The test is what the entry *is*: a
reading taken at a moment (weekly triage run, scheduled audit, per-cycle status
note) gets the tag; a claim meant to stay true (a diagnosis, a closed mystery, a
correction to a prior conclusion) never does. Vigil's groundskeeper tags its own
notes this way.

Without the tag, snapshots land as ordinary open entries and never close: a
snapshot has no resolution condition, only a timestamp, so every later sweep
re-reads it as unfinished work. With it, `KnowledgeGraphLifecycle` archives
after seven days — archived, still retrievable via `include_archived=true`,
never deleted (`src/knowledge_graph_lifecycle.py`, `_archive_ephemeral`).

Two traps. `EPHEMERAL_TAGS` also contains `test` and `demo`, so a durable
finding *about* the test suite must not carry the `test` tag. And permanence
wins on tie: an `architectural_decision` / `learning` / `pattern` type, or a
`permanent` / `foundational` / `architecture` / `decision` tag, overrides an
ephemeral tag rather than losing to it — `get_lifecycle_policy` checks
permanence first.

This paragraph named `architecture_decision` (no `al`) until 2026-09-08,
matching a misspelling in `PERMANENT_TYPES` that made type-based permanence
inert for every architectural decision in the graph. It also carried line
numbers, which went stale the first time the file moved; symbol names are used
now. Permanence governs RETENTION only — whether an entry may be deliberately
superseded is gated on the TAGS alone (`is_permanent_by_tag`), because
revision is an architectural decision's normal lifecycle.

<!-- END SHARED CONTRACT -->
