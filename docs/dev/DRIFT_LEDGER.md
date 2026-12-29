# Drift Ledger

**One index for the guards that keep the layers honest — and the seams that have none.**

Status: live operational index. If this file and runtime code disagree, trust [CANONICAL_SOURCES.md](CANONICAL_SOURCES.md) and the referenced runtime files. For the end-to-end architecture prose, see [UNIFIED_ARCHITECTURE.md](../UNIFIED_ARCHITECTURE.md).

The system has many components but few channels. This page exists so the
anti-drift guards — which are real but scattered across `scripts/dev/`,
`agents/`, and CI — have a single place to be looked up, and so unguarded
seams stay visible instead of being rediscovered each incident.

## Topology: hub-and-spoke, not a mesh

```
  Clients (Claude / Codex / SDK agents)
         │  MCP Streamable HTTP (:8767)
         ▼
  ┌──────────────────────┐      asyncpg (ExecutorPool)   ┌─────────────────┐
  │   MCP server (hub)    │ ───────────────────────────▶ │ PostgreSQL+AGE  │  ← source of truth
  │  dispatch_tool →      │ ◀─────────────────────────── │ (ID, audit, KG, │
  │  middleware → handler │                              │  durable state) │
  └──────────────────────┘                              └─────────────────┘
     ▲   │  /ws/eisv            Redis (optional opt-in acceleration cache;
     │   │                        off by default — PostgreSQL holds durable
     │   │                        sessions, pins, anchors, OAuth, cooldowns)
     │   ▼
  Optional resident agents (observers; any configured in UNITARES_RESIDENTS,
     e.g. the reference Watcher · Sentinel · Vigil · Chronicler in agents/)
     read state via /ws/eisv + REST /v1/tools/call,
     write findings back as KG notes + audit events + local JSONL
```

Key property: agents never talk to each other directly. Everything rendezvous
through the hub and the DB. Every tool auto-registers through one `@mcp_tool`
decorator and one dispatch path, so there is one registration truth, not one
per handler.

## Communication channels

| Channel | Between | Carries |
|---|---|---|
| MCP Streamable HTTP (`:8767`) | clients ↔ hub | tool calls / results |
| asyncpg via `ExecutorPool` | hub ↔ PostgreSQL+AGE | identity, audit trail, KG |
| Redis (optional) | hub ↔ opt-in cache | optional metadata acceleration cache (`agent_meta:*`) and rolling-cutover read-through / mirror (`session:*`); off by default (PostgreSQL is authoritative for live bindings) |
| WebSocket `/ws/eisv` | hub → Sentinel | real-time EISV event stream |
| REST `/v1/tools/call` | agents → hub | check-ins, KG writes |
| local files (gitignored) | agent ↔ itself | `data/watcher/`, `data/*_state`, `~/.unitares/anchors/` |

## Drift ledger

Each row is a place two things must stay in agreement. "Gate" is what fails
when they don't.

| Seam | What can drift | Guard | Gated? |
|---|---|---|---|
| `db/postgres/migrations/` | slot/name drift; schema ↔ applied DB | slot/name: `tests/test_migration_registry_versions.py`; schema ↔ DB: `scripts/dev/unitares_doctor.py` (`check_schema_migrations`, `check_migration_checksum_drift`, `check_column_drift`, `check_constraint_drift`) | ⚠️ partial — slot/name is CI-gated by that test (it runs in the `test_shard` matrix). The doctor's four schema ↔ DB checks need a live database and **CI never calls them**: `tests.yml` imports `unitares_doctor` for `check_dockerfile_pinned_tags` only, and the `doctor` collector in `surface-findings.yml` is advisory and dispatch-only. That half is operator-run. |
| AGENTS.md ↔ CLAUDE.md | the SHARED CONTRACT block | `scripts/dev/check-shared-contract.sh` | ✅ CI (`repo-scope.yml`) |
| code ↔ tests | regressions | `scripts/dev/test-cache.sh` (tree-hash) locally; the `test_shard` matrix in `.github/workflows/tests.yml` in CI | ✅ CI — but via the shards, which run pytest directly; `test-cache.sh` itself is invoked by no workflow, and the pre-push hook that runs it is machine-local (this repo ships no installer for it) |
| docs ↔ runtime | stale architecture phrasing, tool count, version | `scripts/diagnostics/check_doc_drift.py`, `documentation-validation.yml` | ✅ CI |
| tool schema ↔ tool modes | served surface vs config | `scripts/diagnostics/validate_tool_modes.py` | ✅ CI |
| `unitares/skills/` ↔ plugin `skills/` mirror | content divergence across repos | `sync-plugin-skills.sh` writes the fingerprint (`scripts/dev/skills_manifest.py`) into the mirror; the plugin CI recomputes it from the mirrored tree; full diff is `sync-plugin-skills.sh --check` | ⚠️ plugin CI catches a mirror edited without a re-sync. A mirror that is merely BEHIND canonical is now caught and fixed by `.github/workflows/plugin-skill-sync.yml`: on every master push touching `skills/`, it opens or updates the one sync PR in the plugin repo through `scripts/dev/open-plugin-skill-sync-pr.sh`. Its credential is a short-lived App token minted from the master-only `plugin-sync` environment and scoped to the plugin repo; a missing credential or a failed sync fails the run rather than warning. The fingerprint is not committed in unitares (2026-09-24): it is derived data and its aggregate line made unrelated skill PRs conflict |
| `src/skill_attestations.py` THE RULE ↔ the plugin freshness checker's copy (`_check_freshness.py` in unitares-governance-plugin) | which attestations vouch for a skill, so which `verified_date` counts (the plugin cannot import unitares and carries its own port) | `scripts/dev/check_plugin_attestation_rule.py`, run by `sync-plugin-skills.sh` in `--check`, in-sync apply and post-write apply; compares both over a fixed case matrix plus the real synced skills | ⚠️ advisory only — disagreement exits 5, which `ship.sh` turns into a warning and continues (a re-sync cannot fix it); a checker that cannot be loaded, raises, or is missing prints "not checked" and does not block. Runs locally where a plugin checkout exists (`ship.sh` runs it only when `skills/` is staged), and in unitares CI through `plugin-skill-sync.yml` against a fresh plugin checkout, where exit 5 is a warning that does not fail the run: it is noted in the sync PR when one is opened or updated, and otherwise appears only in the run's log and step summary. Neither runs automatically on a commit that edits `src/skill_attestations.py` alone (the likeliest cause of drift; the workflow's push filter is `skills/**`, and it can also be dispatched by hand), so the drift surfaces on a later skills ship, sync run, or manual dispatch |
| plugin hook chain liveness | hooks silently going dark | a deployment's Vigil resident (`plugin_hook_liveness`) | ⚠️ external canary, not a CI gate |
| identity/onboarding docs ↔ code (cross-repo) | coupled changes diverging | single-writer-surface rules in the SHARED CONTRACT | ❌ human discipline |
| vocabulary homonyms ("substrate", "fingerprint", "surface") | same word, different meaning | `docs/ontology/archive/glossary-drift-audit-2026-06-20.md` | ❌ audit doc, no gate |
| parallel sessions on a single-writer surface | colliding branches | `gh pr list` check before starting (SHARED CONTRACT) | ❌ human discipline |

The "Gated?" column was last verified row-by-row against `.github/workflows/`
on 2026-09-09. A ✅ here means a workflow step actually invokes the named
guard — check that before trusting it, because two rows were over-claiming: the
shared-contract script was invoked by nothing outside prose (now wired into
`repo-scope.yml`), and the migrations row credited CI with doctor checks CI has
never run.

## How to extend this

- New guard? Add a row with its gate, and prefer wiring it into CI's DB-free
  `smoke` job (`.github/workflows/tests.yml`) next to the other validators.
- New seam with no guard yet? Add a row marked **UNGUARDED** so it is visible
  rather than tribal knowledge. Closing the most live one is usually higher
  leverage than new architecture.
