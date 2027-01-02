# Compatibility and Naming

Looking for a client? [Find your agent and how to connect it](integration/MCP_CLIENTS.md#routes).
For models that can answer `consult`, see [Ask another model](guides/CONSULT.md).

UNITARES components are versioned independently. Compare versions within each component.

## Component versions and publication

| Artifact | Current version | Role and compatibility |
|---|---:|---|
| UNITARES server | `v6.0.0` | Source version string. Master may carry further unreleased changes, collected as fragments in `docs/changelog.d/` until the next release. Source delivery alone does not establish artifact availability. |
| Published server/container | `v6.0.0` | Verified release. The tag, its published release page, the server and lease-plane images for linux/amd64 and linux/arm64, their SPDX SBOMs, and provenance bound to the tag's source commit were verified before GHCR `latest` moved to this release in [Promote Release run 52933835417](https://github.com/cirwel/unitares/actions/runs/52933835417). What changed and how to upgrade: [release notes](https://github.com/cirwel/unitares/releases/tag/v6.0.0). |
| `unitares-governance` plugin | `v0.4.114` | Carries the skills bundle for server `v6.0.0`, whose changelog entry names it as the bundle carrier (`plugin-bundle-recut: v0.4.114`). The plugin's [release notes](https://github.com/cirwel/unitares-governance-plugin/releases/tag/v0.4.114) record the mirrored commit and the file-by-file comparison. This is bundle parity, not a new end-to-end host test. The previously recorded host baseline is Claude Code 2.1.220+ and Codex CLI 0.146.0+. |
| `unitares-sdk` | `0.7.3` | Published Python client for resident and custom integrations. `sdk-v0.7.3` is the newest SDK tag in server `v6.0.0`, and PyPI serves it. Install it with `pip install unitares-sdk==0.7.3`; use a server Git tag only when deliberately testing an unreleased SDK build. What changed: [changelog](CHANGELOG.md). |
| `unitares-host-adapter` | `0.3` alpha | Separately released host bindings; capabilities vary by host and remain pre-stable. |
| Paper / reproducibility kit | paper `v6.9.3`, kit `v6.8.1-repro` | Research and evaluation artifacts, not runtime dependencies or server compatibility numbers. |

The plugin row above was corrected after `v2.18.0` because the release-time
table claimed stronger alignment than the tagged bundle carried; see
[docs/releases/2.18.0-errata.md](releases/2.18.0-errata.md) for what was stated,
what is true, and what future release notes must verify.

## Names you will encounter

| Name | Meaning |
|---|---|
| UNITARES | Project and server product name. |
| `unitares` | PyPI distribution of the server and its command (`uvx unitares`). Command-only, not a library API: only `unitares` is importable, and its internals are not public. |
| `unitares-trial` | Minimal standalone SQLite stdio helper bundled in the `unitares` distribution for isolated 6-tool exercises; not a separate product edition (regular local installs run `uvx unitares`). |
| `governance-mcp` | Pre-PyPI distribution name (never published to PyPI). |
| `unitares-sdk` / `unitares_sdk` | PyPI distribution and import package for client and resident integrations. |
| `unitares-governance` | Installable Claude Code/Codex plugin name, and legacy MCP server key in client settings. |
| `unitares` (MCP server entry) | Current MCP server key in client settings; plugin hooks also accept `unitares-governance`. |

An existing editable install under `governance-mcp` keeps working. To switch to
`unitares`, run `pip uninstall governance-mcp` *first* and reinstall
afterwards: both distributions install the `unitares` and `unitares-trial`
commands, so uninstalling the old distribution second removes those commands.

## Compatibility policy

**Standing rules**

- **Supported lines:** The latest server release and `master` ([SECURITY.md](../.github/SECURITY.md)). Python support: server `3.14+`, SDK `3.12+`.
- **Client contract:** Server aliases and the documented response envelope ([`INTERFACE_CONTRACT.md`](INTERFACE_CONTRACT.md)) are the supported client contract; experimental or operator-internal fields may change in documented releases.
- **Database migrations:** The server never applies migrations on startup. Apply them before starting upgraded code via `scripts/unitares update` (Docker Compose) or `python3 scripts/dev/apply_migrations.py --apply` (operator install). Mixed-version writers and downgrades are not validated.
- **Clients & CI:** The in-tree SDK is tested in server CI, and tagged SDK releases must pass standalone package tests before PyPI publication. The governance plugin and host adapter remain thin clients; server policy, scoring, identity semantics, and storage live in this repository.
- **Bug reports & release verification:** Include all component versions in integration problem reports, not only the server version. See [`operations/RELEASE_PROCESS.md`](operations/RELEASE_PROCESS.md) for the checks keeping this table aligned with published artifacts.

**Release compatibility notes** — full change logs live in
[CHANGELOG.md](CHANGELOG.md) (`6.x`),
[the `v5.2.0` tag changelog](https://github.com/cirwel/unitares/blob/v5.2.0/docs/CHANGELOG.md)
(`3.0.0`–`5.2.0`), and
[`releases/archive/CHANGELOG-pre-3.0.md`](releases/archive/CHANGELOG-pre-3.0.md)
(`2.22.1` and earlier).

- v6.0.0 moves interface contract `3.3.0` → `3.13.0` in additive minors
  (3.7.0 is the diagnostic-read security exception below), adds DB migrations
  087–090 and 092 (apply them before starting the upgraded server), and keeps
  Python support (`3.14+` / SDK `3.12+`). On upgrade:
  - Apache AGE is retired; the server needs only `pgcrypto` and `pg_trgm`.
    On an existing AGE install, `unitares update` backs up and migrates, then
    stops before the image switch until the operator drops the `age`
    extension and its preload as `db/postgres/README.md` shows.
    `UNITARES_KNOWLEDGE_BACKEND=age` is accepted as an alias for `postgres`
    for this release only (#3759).
  - Governed `file_write` accepts only directories listed in
    `UNITARES_GOVERNED_EFFECT_FILE_WRITE_ROOTS`, empty by default (#3642).
  - OAuth state and provider cooldowns move from Redis to PostgreSQL
    (migration 090), and remote connectors holding older refresh tokens sign
    in again once (#3755, #3792).
  - Install snippets name the MCP server entry `unitares`; the governance
    plugin keeps `unitares-governance`, and governance plugin `v0.4.114`
    ships this release's skills bundle.
  - Python SDK `0.7.3`, tagged with this release, checks the pull requests a
    Workspace brief lists; a brief that lists them is unreadable by `0.7.2`
    (#3841).
- Python SDK `0.7.2` ([source](https://github.com/cirwel/unitares/tree/sdk-v0.7.2/agents/sdk))
  adds the [Workspace API](https://github.com/cirwel/unitares/blob/sdk-v0.7.2/agents/sdk/WORKSPACE.md)
  for saving a local project brief and checking linked files on resume. Compared
  with 0.7.1, `GovernanceAgent` can also resume with a saved keyed session ID
  when its continuity token expires, and `consult` accepts `project_dir` for
  projects the operator has listed.
- Interface contract 3.7.0 makes a minor-release security exception for
  diagnostic reads while preserving negotiation (`unitares-resident` accepts
  contract majors through 3). Without proof, callers receive summaries from
  `health_check` and `admin(action="server_info")`, no caller identity from
  `admin(action="connections")`, and a refusal from `detect_stuck_agents`; pass
  a valid `client_session_id` for full details.
- v5.2.0 keeps interface contract 3.3.0 with no DB migrations and unchanged
  Python support. New `uvx unitares` installs now start with check-in scores
  on, returning policy actions and risk fields instead of plain receipts
  (inferred pauses stay advisory under default `observe`). Existing
  `settings.toml` values still count; files omitting `check_in_scores` inherit
  the new default (#3614). Docker setups are unchanged. The published Hermes
  plugin (`0.3.3`) works on scored installs and stops reporting after three
  turns on unscored servers (including the core Docker setup).
- v5.1.1 keeps interface contract 3.3.0 with no DB migrations and unchanged
  Python support. Filtered and `compact` check-in replies gain `held_axes`
  while any EISV axis is held (#3598). Unvouched `record_result` /
  `outcome_event` calls cap at `self_report_with_refs` (0.35), below
  calibration admission — still graded, but no longer training calibration;
  vouched ingestion keeps its ceiling (#3596). The health watchdog now emits
  `FAIL governance db pool` (previously `WARN`) on pool saturation or
  non-`connected` status (#3591). `Promote Release` moves `latest`
  automatically once checks pass (#3600), and the `master`-only Homebrew tap
  workflow opens tap PRs without manual approval (#3605).
- v5.1.0 moves interface contract `3.1.0` → `3.3.0` (`calibration_admission` in
  3.2.0; `assessor: "none"` receipt with no verdict in 3.3.0) with no server DB
  migrations and unchanged Python support (`3.14+` / SDK `3.12+`):
  - `docker-compose.core.yml` runs with no check-in assessor; `unitares-sdk`
    ≤0.7.0 reads those receipts as `proceed`, while `0.7.1` (tagged with this
    release) returns `CheckinRecorded`.
  - Bare `unitares-trial` now starts `unitares` and migrates trial findings;
    naming a trial file keeps the trial and upgrades its database in place to
    schema v3 (unreadable by older `unitares-trial`).
  - Server distribution renamed from `governance-mcp` to `unitares`; its
    `unitares` server command is distinct from Homebrew/operator
    `scripts/unitares` (use `uvx unitares` to avoid PATH shadowing).
  - Neither `unitares` nor `unitares-trial` installs on Alpine Linux (bundled
    Postgres has no musl build; use Docker). Native Windows directs users to
    WSL or Docker.
- v5.0.0 moves interface contract `2.5.0` → `3.1.0`. Breaking default:
  `sync_state` without `response_mode` (or verbosity /
  `UNITARES_PROCESS_UPDATE_RESPONSE_MODE` override) returns receipt
  `sync_state.receipt.v1` (which may omit `next_action`); pass
  `response_mode="compact"` for the prior reply (`process_agent_update` and
  `unitares-sdk` unchanged). Consumers gating on contract major must accept 3
  (`unitares-resident` from `d52d4129`). Apply additive migrations `084` (lease
  principal issuer/subject), `085` (knowledge notice actor/index), and `086`
  (`SUPERSEDES` backfill; non-default `DB_AGE_GRAPH` also runs
  `scripts/diagnostics/reconcile_supersedes_edges.py --apply`) via
  `scripts/unitares update` or `apply_migrations.py --apply` before starting.
  Vigil and Chronicler residents removed from this repo; `unitares-sdk` `0.7.0`
  is on PyPI.
- v4.1.0 moves interface contract `2.4.1` → `2.5.0` with additive migrations
  `082_oauth_connectors.sql` and `083_external_event_fingerprints.sql`; MCP
  tool names remain unchanged. Tightened rules: `UNITARES_HTTP_AGENT_TOKENS`
  accepts optional `:scope` (`checkin`/`outcome`/`knowledge_store`) and
  requires flat top-level arguments plus explicit body `client_session_id`
  (refusing `kwargs`/`arguments`/`params` wrappers, `X-Agent-Id`, and
  `X-Session-ID`-only calls); EISV eras `HU1`/`SD1`/`SH1` default enabled (`0`
  restores legacy behavior), unread post-cold-start returns
  `insufficient_reading`, and `trajectory_risk_adjustment` becomes advisory;
  startup refuses missing continuity secrets unless
  `UNITARES_ALLOW_NO_CONTINUITY_SECRET=1`; lease-plane identity binding defaults
  to `log` and both lease plane and `unitares-sdk` `0.7.0` add opt-in UDS
  transport while keeping loopback TCP enabled; `UNITARES_HARNESS_ONBOARDING`
  controls harness onboarding (`welcome` on loopback, `agent_only` beyond it);
  Watcher resident removed.
- v4.0.0 moves interface contract `2.3.0` → `2.4.1` and makes inferred policy
  actuation opt-in: set `UNITARES_POLICY_ACTUATION=enforce` before upgrading if
  inferred pauses must create lifecycle holds. Existing durable pauses,
  authorization failures, and archive state stay enforced in both postures
  ([`STOP_PATHS.md`](STOP_PATHS.md) documents loop-cooldown posture rules).
  `SN1` sensor self-loop neutralization and per-agent `I` calibration default
  on; opt-outs and upgrade steps live in [`releases/4.0.0.md`](releases/4.0.0.md).
  Apply migrations `080`–`081` before starting (`079` for optional hub).
  Container/dev defaults move to Python 3.15 (server `3.14+`, SDK `3.12+`).
- v3.6.0 moves interface contract `1.56.0` → `2.3.0` with no migrations and
  unchanged callable names. Upgrade-relevant changes: secrets files require
  explicit `UNITARES_SECRETS_ENV`; HTTP route packs require an explicit
  deployment manifest; omitted inference hosts follow policy or one unambiguous
  host rather than a vendor default; workspace-health clients must accept `null`
  with `not_assessed`/`not_requested`; non-loopback servers refuse default
  secrets; OAuth, HTTP session writes, and lease-plane mutations require bounded
  state or principal proof. (`v3.6.0` briefly defaulted Docker quickstart to AGE
  before PostgreSQL replaced it as sole canonical backend.) `unitares-sdk`
  `0.6.1` is a compatible patch.
- v3.5.0 moves interface contract `1.50.0` → `1.56.0` with no migrations or
  callable/parameter removals. `UNITARES_MODEL_ID` drops its built-in default
  (local `consult` checks explicit model → `UNITARES_MODEL_ID` → sole served
  model, else `MODEL_NOT_CONFIGURED`; dialectic reviewers/enrichments require
  `UNITARES_MODEL_ID`). Under strict identity, unproven `agent_id` knowledge
  writes return `identity_required`, and `supersede`/`cleanup`/`synthesize`/
  `promote`/`audit` refuse unbound calls
  ([GHSA-4m7p-grgw-vgmh](https://github.com/cirwel/unitares/security/advisories/GHSA-4m7p-grgw-vgmh)).
  `UNITARES_ENABLE_GRAPH_EXPANSION` is renamed to
  `UNITARES_ENABLE_RELATED_EXPANSION` (old name deprecated). Bound REST
  knowledge search drops caller-only filtering (#2980) and appends archived/cold
  rows when fewer than 3 active match. `unitares-sdk` `0.6.0` is an additive
  minor.
- v3.4.0 removes or renames no callable or parameter (`delegate_inference`
  `host_id` widens to bounded string; `consult` gains optional `host_id`).
  Non-configurable behavior changes: `observe(action="agent")` masks UUIDs from
  third parties and returns `AMBIGUOUS_TARGET` on multi-match (#2736);
  `parent_agent_id` without `spawn_reason` records `new_session` and rejects
  live-parent lineage (#2777); imported memory uses `source-<provider>-memory`
  tags (#2866); paused agents cannot self-resume via `agent(action="resume")`
  (#2813), and expired applied pauses hold writes until token-fenced resume
  commits (#2836); `POST /v1/effect-veto` vetoes archived/disabled/deleted/paused
  proposers (#2840). Apply migrations `074`–`078` before startup; `077`/`078`
  are forward-only, and Compose installs on `v3.0.0`–`v3.3.0` must pull
  `v3.4.0` before running `update` ([`releases/3.4.0.md`](releases/3.4.0.md)).
  `unitares-sdk` `0.5.0` is a behavioral minor.
- v3.3.0 moves interface contract `1.27.0` → `1.31.0` with no callable or
  parameter removals. Strict identity becomes default (clients minting with
  `start_session(force_new=true)` + `client_session_id` need no change;
  opt-outs: `STRICT_IDENTITY_REQUIRED=false` + `UNITARES_IDENTITY_STRICT=log`,
  `UNITARES_CREDENTIAL_ISSUANCE=log`, `UNITARES_LEGACY_SESSION_IDS=log|accept`;
  #2666, #2681, #2702). Unset/default `UNITARES_CONTINUITY_TOKEN_SECRET`
  rotates continuity keys once (re-provision resident anchors via
  `scripts/ops/provision_resident_anchor.py --apply`; #2674). Cross-agent
  archive/delete/resume requires `X-Unitares-Operator` (#2667); LaunchAgent and
  `scripts/ops/start_unitares.sh` bind loopback unless
  `UNITARES_BIND_ALL_INTERFACES=1` (#2659). Migration
  `073_retention_keep_record.sql` preserves check-ins, outcomes, and audit
  partitions (#2711). Removed retired env aliases `UNITARES_OLLAMA_BASE`,
  `UNITARES_OLLAMA_BASE_URL`, and `UNITARES_LLM_MODEL` without warning (rename
  to `UNITARES_MODEL_BASE_URL` / `UNITARES_MODEL_ID` or run
  `./scripts/unitares model`).
- v3.2.0 moves interface contract `1.25.0` → `1.27.0` with no migrations.
  Retires 37 pre-consolidation router aliases (`tool_not_found_error`; full
  mapping in [v3.2.0 changelog](https://github.com/cirwel/unitares/blob/v5.2.0/docs/CHANGELOG.md#320---2026-10-04);
  #2593), keeping the 8 advertised workflow aliases and `get_server_info`.
  Introduces `UNITARES_MODEL_BASE_URL`/`UNITARES_MODEL_ID`; `privacy='local'`
  refuses external endpoints with `MODEL_ENDPOINT_NOT_LOCAL` (#2571). Raises
  dependency floors to `numpy>=2.3.2`, `starlette>=1.0.0`, `pydantic>=2.12.0`
  (#2641). Local-posture dotted-hostname access requires
  `UNITARES_MCP_ALLOWED_HOSTS` or bearer/passkey auth; cross-origin browser
  bypass removed (#2658).
- v3.1.0 adds no migrations, retires 24 unadvertised redirect aliases
  (`tool_not_found_error`; list in [v3.1.0 changelog](https://github.com/cirwel/unitares/blob/v5.2.0/docs/CHANGELOG.md#310---2026-09-28);
  #2576), and removes opt-in HTTP Sentinel adjudication routes in favor of
  Sentinel CLI `--resolve`/`--dismiss` (#2546). Local-posture bypass drops
  `100.64.0.0/10` (set `UNITARES_TRUSTED_NETWORKS` for tailnets; #2560);
  Compose hardens containers and stops publishing Postgres/Redis ports by
  default (use `docker-compose.admin.yml`; #2580).
- v3.0.0 (breaking) removes `direct_resume_if_safe` (use
  `self_recovery(action="quick")` below risk 0.40 with no void, or
  `self_recovery(action="review")` with a reflection; #2093), drops unused
  `vote` from `dialectic` wire schema (#2103), adds schema declarations to
  `cirs_protocol`, `observe`, `describe_tool`, and `list_tools` (tightening
  REST/in-process validation), and switches `tools/list` to progressive
  discovery (`UNITARES_TOOL_ADVERTISEMENT=full` advertises all schemas;
  `GOVERNANCE_TOOL_MODE` and REST `mode` are ignored;
  [`INTERFACE_CONTRACT.md`](INTERFACE_CONTRACT.md); #2137, #2328). Apply
  migrations `070_outcome_prediction_bindings.sql` and
  `071_knowledge_closure_class_survives_tiering.sql` before startup
  (`scripts/ops/deploy-mcp.sh` refuses to restart across either gap); rolling
  back across `071` requires no findings carrying `closure_class`
  (`SELECT count(*) FROM knowledge.discoveries WHERE closure_class IS NOT NULL`
  must be zero; details in
  [v3.0.0 changelog](https://github.com/cirwel/unitares/blob/v5.2.0/docs/CHANGELOG.md#300---2026-09-27)).
- v2.22.0 preserved callables, schemas, and `lite` contract with no migrations;
  changed the historical default discovery profile from 29 tools to 5
  (`GOVERNANCE_TOOL_MODE=lite`, superseded by progressive discovery in v3.0.0).
