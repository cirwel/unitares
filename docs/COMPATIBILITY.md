# Compatibility and Naming

UNITARES components use independent version series because they are separate
artifacts. A higher number in one series does not imply a newer or stronger
artifact in another.

## Component versions and publication

| Artifact | Current version | Role and compatibility |
|---|---:|---|
| UNITARES server | `v5.2.0` | Source version string. Master may carry further unreleased changes, collected as fragments in `docs/changelog.d/` until the next release. Source delivery alone does not establish artifact availability. |
| Published server/container | `v5.2.0` | Verified release. The tag, its published release page, the server and lease-plane images for linux/amd64 and linux/arm64, their SPDX SBOMs, and provenance bound to the tag's source commit were verified before GHCR `latest` moved to this release in [Promote Release run 51235607839](https://github.com/cirwel/unitares/actions/runs/51235607839). What changed and how to upgrade: [release notes](https://github.com/cirwel/unitares/releases/tag/v5.2.0). |
| `unitares-governance` plugin | `v0.4.76` | Carries the skills bundle for server `v5.1.1`, whose changelog entry names it as the bundle carrier (`plugin-bundle-recut: v0.4.76`). The plugin's [release notes](https://github.com/cirwel/unitares-governance-plugin/releases/tag/v0.4.76) record the mirrored commit and the file-by-file comparison. This is bundle parity, not a new end-to-end host test. The previously recorded host baseline is Claude Code 2.1.220+ and Codex CLI 0.146.0+. |
| `unitares-sdk` | `0.7.1` | Published Python client for resident and custom integrations. `sdk-v0.7.1` is the newest SDK tag in server `v5.2.0`, and PyPI serves it. Install it with `pip install unitares-sdk==0.7.1`; use a server Git tag only when deliberately testing an unreleased SDK build. What changed: [changelog](CHANGELOG.md). |
| `unitares-host-adapter` | `0.3` alpha | Separately released host bindings; capabilities vary by host and remain pre-stable. |
| Paper / reproducibility kit | paper `v6.9.3`, kit `v6.8.1-repro` | Research and evaluation artifacts, not runtime dependencies or server compatibility numbers. |

The plugin row above was corrected after the 2.18.0 release; the release-time
table claimed a stronger alignment than the tagged bundle carried. See
[docs/releases/2.18.0-errata.md](releases/2.18.0-errata.md) for what was
stated, what is actually true, and the evidence a future release note needs.

## Names you will encounter

| Name | Meaning |
|---|---|
| UNITARES | Project and server product name. |
| `unitares` | Python distribution of the server and its command (`uvx unitares`). It is a command, not a library: only `unitares` is importable, and its contents are not an API. |
| `governance-mcp` | The same distribution's name before it was published. It was never on PyPI. |
| `unitares-sdk` / `unitares_sdk` | Python distribution and import package for client and resident integrations. |
| `unitares-governance` | Installable Claude Code/Codex plugin name. Also the older name of the MCP server entry in client settings. |
| `unitares` (MCP server entry) | Name of the server entry in client settings. The plugin's hooks also accept `unitares-governance`. |

The server distribution was renamed when it became installable from PyPI. An
existing editable install keeps working. To move it to the new name, run
`pip uninstall governance-mcp` first and reinstall afterwards: both names install
the `unitares` and `unitares-trial` commands, so uninstalling the old one second
would remove them.

## Compatibility policy

- Next release (after v5.2.0): a fresh `uvx unitares` install starts with
  `check_in_scores = false` (`UNITARES_CHECKIN_ASSESSOR=none`) so check-ins
  record durable checkpoints (`assessor: "none"`, no policy verdict or EISV
  fields) and EISV scoring is opt-in. Existing `settings.toml` files are never
  rewritten (a saved `check_in_scores = true` stays scored; a legacy file that
  omits the key inherits the `false` default). The full Docker Compose stack is
  unchanged (`eisv` on, `observe` posture). Minimum client versions for a
  no-assessor server:
  - `unitares-host-adapter >= 0.4.0` (tagged `v0.4.0` at `7f04dcca944f`; direct
    install `hermes plugins install cirwel/unitares-host-adapter` tracks
    `master`). The Hermes catalog pin (`0.3.3`) stops reporting after three
    turns while `check_in_scores = false` until upstream catalog bump PR
    `NousResearch/hermes-agent#178573` merges (and existing `0.3.3` installs
    must still run `hermes plugins update unitares` or switch to the direct
    install, or set `check_in_scores = true` in `settings.toml` and restart).
    `uvx unitares` / `uvx unitares status` warns when it detects an installed
    Hermes plugin `< 0.4.0` alongside `check_in_scores = false`.
  - `unitares-governance-plugin >= 0.4.104` (Claude Code, Codex, and
    Antigravity hooks accept `assessor: "none"` receipts and replays).
  - `unitares-sdk` parses `assessor: "none"` as `CheckinRecorded` and accepted
    replays as `CheckinReplay` without fabricating `proceed`.
- Interface contract 3.7.0 makes a security exception for diagnostic reads.
  As with the REST credential changes shipped with 2.5.0, a minor release
  tightens access while preserving negotiation for existing clients.
  `unitares-resident` accepts interface majors through 3. Without proof,
  callers now get summaries from `health_check` and `admin(action="server_info")`,
  no caller identity from `admin(action="connections")` and a refusal from
  `detect_stuck_agents`. Pass a valid `client_session_id` for details.
- v5.2.0 keeps interface contract 3.3.0, adds no server database migrations
  and keeps Python support. A new `uvx unitares` install now starts with
  check-in scores on, so a check-in returns a policy action and risk fields
  instead of a plain receipt; inferred pauses stay advisory by default. A value
  in an existing `settings.toml` still counts; a file without
  `check_in_scores` gets the new default (#3614). The Docker setups are
  unchanged. The published Hermes plugin (0.3.3) works with a new install as it
  comes. On a server without scores, which includes the core Docker setup, it
  stops reporting after three turns.
- v5.1.1 keeps interface contract 3.3.0, adds no server database migrations
  and keeps Python support. Check-in responses in filtered modes and the
  `compact` envelope gain `held_axes` while an E/I/S/V axis is held (#3598).
  An outcome an unvouched caller reports through `record_result` or
  `outcome_event` now caps at `self_report_with_refs` (0.35), below the
  calibration gate, so it is still graded but no longer trains calibration;
  vouched ingestion keeps its ceiling (#3596).
  For operators: the health watchdog's database check now writes
  `FAIL governance db pool` for a saturated pool or a status other than
  `connected` (that was a `WARN`), so a sustained saturation now raises the
  job (#3591). Releases no longer wait for a person: Promote Release moves
  `latest` once its checks pass (#3600), and the Homebrew tap PR is opened from
  `master`'s workflow (#3605), whose environment must admit only `master`.
- v5.1.0 moves the negotiated interface contract from 3.1.0 to 3.3.0. Both
  steps add fields: `record_result` reports `calibration_admission` (3.2.0),
  and a server with no check-in assessor returns a receipt with
  `assessor: "none"` and no verdict (3.3.0). No server database migrations.
  What changes on upgrade:
  - An install whose `.env` pins `docker-compose.core.yml` stops scoring
    check-ins (the core profile now runs with no assessor). Clients on
    `unitares-sdk` 0.7.0 or older read those receipts as `proceed`; 0.7.1,
    tagged with this release, returns `CheckinRecorded`.
  - The bare `unitares-trial` command now starts the whole server (the
    `unitares` command), which brings the trial's findings across. Naming a
    trial file keeps the trial. A trial database the trial opens is upgraded in
    place to schema version 3, and an older `unitares-trial` cannot open it.
  - The server distribution is now named `unitares` (it was `governance-mcp`,
    never published). Its `unitares` command runs the server; the operator
    command `scripts/unitares`, which Homebrew also installs as `unitares`, is
    a different program. `uvx unitares` keeps them apart; installing both onto
    one PATH lets one hide the other.
  - Neither `unitares` nor `unitares-trial` installs on Alpine Linux, because
    the bundled PostgreSQL has no musl build; Docker still works there. On
    native Windows, `unitares` says to use WSL or Docker.
  Python support is unchanged (server 3.14+, SDK 3.12+).
- v5.0.0 moves the negotiated interface contract from 2.5.0 to 3.1.0. The
  major step is one changed default: a `sync_state` call that names no
  `response_mode` (and has no agent verbosity preference or
  `UNITARES_PROCESS_UPDATE_RESPONSE_MODE` override) now gets the receipt
  (`sync_state.receipt.v1`), which may omit `next_action`. Pass
  `response_mode="compact"` to keep the previous reply; `process_agent_update`
  is unchanged, and `unitares-sdk` always names a mode. Consumers that gate on
  the contract major must accept 3 (`unitares-resident` does from
  `d52d4129`). Three additive migrations: `084` (lease principal issuer and
  subject), `085` (knowledge notice actor and response-chain index) and `086`
  (backfill AGE `SUPERSEDES` edges into SQL; a deployment with a non-default
  `DB_AGE_GRAPH` also runs
  `scripts/diagnostics/reconcile_supersedes_edges.py --apply`). The server does
  not apply them when it starts: apply them before starting v5.0.0 against an
  existing database, with `scripts/unitares update` on Docker Compose or
  `python3 scripts/dev/apply_migrations.py --apply` on an operator install.
  The Vigil and Chronicler residents no longer ship in this repository.
  `unitares-sdk` 0.7.0 is on PyPI; Python support is unchanged (server 3.14+,
  SDK 3.12+).
- v4.1.0 moves the negotiated interface contract from 2.4.1 to 2.5.0 and adds
  two additive startup migrations: `082_oauth_connectors.sql` (dynamic OAuth
  connector registry) and `083_external_event_fingerprints.sql` (durable
  external outcome event deduplication). MCP tool names remain unchanged, while
  several runtime defaults and REST credential rules tighten:
  `UNITARES_HTTP_AGENT_TOKENS` now accepts optional `:scope` suffixes
  (`checkin`, `outcome`, `knowledge_store`; omitted defaults to `checkin`),
  requires flat top-level arguments with explicit body `client_session_id` on
  every scoped or default `checkin` token, and refuses `kwargs`/`arguments`/`params`
  wrappers, `X-Agent-Id`, and `X-Session-ID`-only calls. Behavioral EISV
  signal-hygiene eras `HU1`, `SD1`, and `SH1` now default to enabled (`0`
  restores legacy axis fills, shared drift terms, or blends), insufficient
  post-cold-start readings proceed with `insufficient_reading` rather than the
  cold-start prior, `trajectory_risk_adjustment` becomes advisory only rather
  than rewriting `metrics.risk_score`, and the server refuses to start without
  a usable continuity-token secret unless `UNITARES_ALLOW_NO_CONTINUITY_SECRET=1`
  is set. Lease-plane identity binding defaults to `log` and both the lease
  plane and `unitares-sdk` `0.7.0` add opt-in owner-only Unix domain socket
  transport while keeping loopback TCP enabled by default. A server's operator
  now decides whether a harness may ask for an identity
  (`UNITARES_HARNESS_ONBOARDING`; unset, `welcome` on loopback and
  `agent_only` beyond it), and the Watcher resident no longer ships in this
  repository. Published install
  pins stay on `v3.6.0` / `0.6.1` until release promotion verifies the
  published artifacts.

- v4.0.0 makes inferred policy actuation opt-in: set
  `UNITARES_POLICY_ACTUATION=enforce` before upgrading if the deployment relies
  on inferred pause recommendations creating lifecycle holds. Existing durable
  pauses, authorization failures, archive state, and loop cooldowns remain
  enforced. The negotiated interface advances independently from 2.3.0 to
  2.4.1. SN1 sensor self-loop neutralization and per-agent I calibration default
  on; their explicit opt-out settings and migration guidance are in the
  [upgrade notes](releases/4.0.0.md). Container/development defaults move to
  Python 3.15 while server support remains 3.14+ and SDK support remains 3.12+.
  Apply migrations 080 (durable calibration delivery) and 081 (neutral
  checkpoints) before starting this server; migration 079 is a manual
  prerequisite when enabling the optional hub. Mixed-version writers and
  downgrade behavior are not validated. The in-tree SDK 0.6.2 adds optional
  single-attempt onboarding; published install pins stay on 0.6.1 until the
  SDK artifact is verified.

- v3.6.0 moves the interface contract from 1.56.0 to 2.3.0 and adds no
  database migration. Existing clients keep their registered callable names,
  but deployments and clients must account for several upgrade-relevant
  changes. Services no longer discover a secrets file unless
  `UNITARES_SECRETS_ENV` names it. Built-in HTTP route-pack names are replaced
  by an explicit deployment manifest. Omitted inference hosts follow
  deployment policy or one unambiguous eligible host rather than selecting a
  vendor default. Workspace-health clients must accept `null` results with
  `not_assessed` or `not_requested` status for checks the server did not
  perform. The Docker quickstart now defaults the knowledge backend to AGE and
  rebuilds an existing Postgres-backed graph on first access; set
  `UNITARES_KNOWLEDGE_BACKEND=postgres` in `.env` before updating to retain the
  old backend. A server configured beyond loopback refuses published default
  secrets. OAuth, HTTP session writes, and lease-plane mutations now require
  the bounded state or principal proof described in the release notes. The
  in-tree `unitares-sdk` 0.6.1 is a compatible patch over 0.6.0 and omits an
  absent inference host instead of sending the retired default.
- v3.5.0 removes and renames no registered callable, action or input
  parameter, and adds no database migration; the interface contract moves
  from 1.50.0 to 1.56.0. Two changes can need an operator or client step.
  `UNITARES_MODEL_ID` has no built-in default: through v3.4.0 an unset value
  meant `gemma4:latest`. A local-route `consult` now uses the model the agent
  names, then `UNITARES_MODEL_ID`, then the endpoint's only served model, and
  otherwise refuses with `MODEL_NOT_CONFIGURED`; the dialectic reviewers and
  internal enrichments need `UNITARES_MODEL_ID` itself. Setting it restores a
  default model. Under strict identity, a knowledge write that names an
  `agent_id` the call has not proven is refused with `identity_required`, and
  `supersede`, `cleanup`, `synthesize`, `promote` and `audit` refuse every
  unbound call ([GHSA-4m7p-grgw-vgmh](https://github.com/cirwel/unitares/security/advisories/GHSA-4m7p-grgw-vgmh)).
  A client that wrote under an invented name binds first with
  `start_session(force_new=true)` and passes the returned
  `client_session_id`. `UNITARES_ENABLE_GRAPH_EXPANSION` is renamed
  `UNITARES_ENABLE_RELATED_EXPANSION`; the old name is still read, with a
  deprecation warning, when the new one is unset. Two search results change
  without a setting: a bound REST knowledge search is no longer filtered to
  the caller's own rows (#2980), and a search that finds fewer than 3 active
  rows appends archived and cold rows after them. `unitares-sdk` 0.6.0 is an
  additive minor over 0.5.0.
- v3.4.0 removes and renames no registered callable, action or input
  parameter. The one retyped input, `delegate_inference`'s `host_id`, moves
  from an enum to a bounded string and still accepts every value it accepted
  before; `consult` gains an optional `host_id`. It is a minor release: each
  behavior change is documented with what it affects and, where one exists,
  the setting that restores the old behavior. Several have none. These change
  what an existing client receives or may do.
  `observe(action="agent")` returns the listed identifier instead of the UUID
  to a caller that is neither the operator nor the observed agent, and refuses
  a target that names several agents with `AMBIGUOUS_TARGET` (#2736). An
  onboard that declares `parent_agent_id` without `spawn_reason` is recorded
  as `new_session`, and its lineage is rejected while that parent is live, so
  a dispatched child passes `spawn_reason="subagent"` (#2777). Imported memory
  is classified only by `source-<provider>-memory` tags (#2866). A paused
  agent cannot lift its own pause with `agent(action="resume")` (#2813). An
  expired pause reports writes held until its token-fenced resume commits
  (#2836). `POST /v1/effect-veto` vetoes archived, disabled, deleted and
  paused proposers (#2840). The others without a setting are the local
  fallback reviewer's lost approval when reviewer hosts are set, the codex
  lane hardening, unweighted search ranking on the AGE backend, CIRS
  auto-emit and the EISV decision-path repairs.
  Migrations 074 to 078 must be applied before any 3.4.0 process starts, and
  recovery is forward-only once 077 or 078 is applied: code from before 3.4.0
  must not run on that schema. The `scripts/unitares update` of v3.0.0 to v3.3.0
  cannot pass the attestation that 077 and 078 require, so a Compose install
  on any of them moves its code to v3.4.0 by hand first and then runs the
  3.4.0 `update`
  ([release notes](releases/3.4.0.md)). `unitares-sdk` 0.5.0 is a behavioral
  minor over 0.4.0 that removes nothing public; the in-tree 0.4.1 that
  v3.2.0 declared was never published.
- v3.3.0 removes no registered callable's canonical name and no input
  parameter. It changes identity defaults in ways an existing install can
  notice; the release is a minor by operator decision (2026-10-08), because
  each change has a setting that restores the old behavior or a one-time
  step, and a client that mints with `start_session(force_new=true)` and
  passes back the returned `client_session_id` (the SDK, the governance
  plugin, the Hermes host adapter, the reference residents) needs neither.
  Strict identity is the default: a bare UUID resume without a continuity
  token, an unresolved write, and an arg-less `onboard()` are refused, and
  `STRICT_IDENTITY_REQUIRED=false` with `UNITARES_IDENTITY_STRICT=log`
  restores the permissive behavior (#2666). Credentials go only to a caller
  that proved ownership; `UNITARES_CREDENTIAL_ISSUANCE=log` issues as before
  and logs what it would withhold (#2681). Stable session ids are keyed
  (`agent-{uuid12}-{tag}`) and a legacy `agent-{uuid12}` id is refused;
  `UNITARES_LEGACY_SESSION_IDS=log` or `accept` admits it during a migration
  (#2702). The continuity key is the server's own: an install that left
  `UNITARES_CONTINUITY_TOKEN_SECRET` unset, blank or at the Compose default
  loses its outstanding continuity tokens and effect grants once, and each
  resident anchor holding such a token must be moved aside and re-provisioned
  with `scripts/ops/provision_resident_anchor.py --apply` (#2674). Archiving,
  deleting or resuming another agent needs a valid `X-Unitares-Operator`
  token (#2667). The LaunchAgent template and `scripts/ops/start_unitares.sh`
  bind to loopback; clients on other machines need
  `UNITARES_BIND_ALL_INTERFACES=1`, and Docker Compose installs are unchanged
  (#2659). The interface contract moves 1.27.0 → 1.31.0 to record
  authorization and output changes; no parameter is added, removed or
  renamed. One database migration is
  introduced, `db/postgres/migrations/073_retention_keep_record.sql`, which
  stops partition maintenance from deleting check-ins and outcome events and
  dropping old audit months; until it is applied the old retention keeps
  running. Apply it with `scripts/unitares update` on Docker Compose or
  `python3 scripts/dev/apply_migrations.py --apply` on an operator install;
  the code does not depend on it, so rolling back with it applied keeps the
  record and is safe (#2711). v3.3.0 also removes the three older
  local-model setting names that v3.2.0 kept
  as aliases: `UNITARES_OLLAMA_BASE` and `UNITARES_OLLAMA_BASE_URL` (replaced
  by `UNITARES_MODEL_BASE_URL`) and `UNITARES_LLM_MODEL` (replaced by
  `UNITARES_MODEL_ID`). Nothing reads them any more, and Docker Compose no
  longer passes them into the server container. An install that still sets
  only the old names gets no error and no warning: the server, the
  orchestrated reviewer and the local residents fall back to the defaults
  (`http://localhost:11434/v1` and `gemma4:latest`), which inside a container
  usually means consult and the local reviewer cannot reach a model. Rename
  the settings in `.env`, the LaunchAgent plist, or wherever the environment
  is set; an Ollama root URL can move over unchanged, because a base with no
  path gets `/v1` added. `./scripts/unitares model` rewrites `.env` with the
  new names.
- v3.2.0 removes no registered callable's canonical name. It retires 37 of
  the last 38 pre-consolidation aliases, each of which renamed one router call
  and injected its action (`list_agents`, `observe_agent`,
  `request_dialectic_review`, `store_knowledge_graph`, `check_calibration`,
  `get_system_history`, `get_connection_status`, and 30 more; the full list and
  replacements are in the [changelog entry](https://github.com/cirwel/unitares/blob/v5.2.0/docs/CHANGELOG.md#320---2026-10-04)); each now returns
  `tool_not_found_error`, and the same router call with that action replaces it
  (#2593). The eight advertised workflow aliases and `get_server_info` remain,
  and the advertised surface digest is unchanged. These names were not
  undocumented: v3.1.0's tool reference listed them in an "Older names"
  column, and they dispatched on REST `/v1/tools/call` and in stdio, though
  not on `/mcp`, and no listing advertised them. The release is a minor by
  operator decision (2026-10-04): the "Older names" column records legacy
  redirects, not part of the client contract, which is the router call and
  action each one named, and that contract is unchanged. A client still
  sending an older name over REST or stdio must switch to the router call. The local model endpoint is
  now set with `UNITARES_MODEL_BASE_URL` and `UNITARES_MODEL_ID`;
  `UNITARES_OLLAMA_BASE`, `UNITARES_OLLAMA_BASE_URL` and `UNITARES_LLM_MODEL`
  keep working as aliases until v3.3.0. A `privacy='local'` model request
  (the default) to an endpoint classified as external is now refused with
  `MODEL_ENDPOINT_NOT_LOCAL`; set `UNITARES_MODEL_LOCAL_HOSTS` or
  `UNITARES_MODEL_PRIVACY` if a local endpoint is misclassified (#2571). The
  interface contract moves 1.25.0 → 1.27.0 with compatible description changes.
  Dependency floors rise to `numpy>=2.3.2` and `starlette>=1.0.0`, and
  `pydantic>=2.12.0` is declared (#2641). On the default local posture, a
  client that reaches the server by a dotted hostname (`curl`, the SDKs, a
  Tailscale MagicDNS name) now needs that host in `UNITARES_MCP_ALLOWED_HOSTS`
  or a bearer or passkey session, and a browser page from another origin no
  longer gets the trusted-network bypass (#2658). No database migration is
  introduced.
- v3.1.0 removes no registered callable's canonical name, but retires 24
  unadvertised aliases that only redirected a guessed or pre-consolidation
  name to one that keeps its own (`status`, `start`, `checkin`, `hello`,
  `get_agent_api_key`, and 20 more; the full list and replacements are in the
  [changelog entry](https://github.com/cirwel/unitares/blob/v5.2.0/docs/CHANGELOG.md#310---2026-09-28)); each now returns `tool_not_found_error`
  (#2576). The eight advertised workflow aliases, the complete catalog, and
  the interface contract's advertised surface digest are unchanged. The HTTP
  adjudication surface (`/v1/sentinel/adjudication-queue`, `/adjudicate`,
  `/model-adjudicate`) is removed; it was mounted only by the opt-in
  `reference-residents` route pack, so a default install is unaffected, and
  Sentinel's CLI `--resolve`/`--dismiss` paths remain the supported way to
  record an operator verdict (#2546). Two runtime defaults tighten: the REST
  local-posture auth bypass no longer trusts `100.64.0.0/10` (Tailscale/CGNAT)
  by default, so a deployment reached over a tailnet or another overlay must
  set `UNITARES_TRUSTED_NETWORKS` explicitly or its callers get 401 (#2560);
  and the Compose stack stops publishing Postgres and Redis to the host and
  drops container privileges, so a deployment that reached either directly
  needs the new `docker-compose.admin.yml` overlay (#2580). No database
  migration is introduced.
- v3.0.0 preserves lifecycle envelopes; it does not preserve the registered
  callable names, the `dialectic` wire schema, or the database schema.
  `direct_resume_if_safe`, deprecated 2026-01-29 and advertised only in `full`
  mode, is removed with no alias (#2093); the old name now returns
  `tool_not_found_error`. Repoint callers at `self_recovery(action="quick")`
  when risk is below 0.40 with no void, and at `self_recovery(action="review")`
  with a reflection otherwise; the removed tool resumed without a reflection up
  to 0.60, and retiring that band is the substance of the removal. `dialectic`
  drops the `vote` parameter from its wire schema (#2103); no handler read it,
  and the schema still ignores undeclared keys, so a client that keeps sending
  it is not rejected and needs no change. No other advertised parameter is
  removed or renamed; `cirs_protocol`, `observe`, `describe_tool` and
  `list_tools` gain declarations instead, which tightens validation for REST
  and in-process callers that used to receive those keys raw: a string boolean
  is now parsed, and an explicit null for a parameter that has a default is
  refused. Two database migrations are introduced,
  `db/postgres/migrations/070_outcome_prediction_bindings.sql` and
  `071_knowledge_closure_class_survives_tiering.sql`, and the server never
  applies migrations itself: run
  `python3 scripts/dev/apply_migrations.py --apply` against an existing
  database, or `scripts/install/bootstrap_postgres.sh --apply` on a fresh one,
  before the new code starts. Until 070 lands, an `outcome_event` /
  `record_result` call carrying `prediction_id` fails with `DB_ERROR`; calls
  without one are unaffected. Until 071 lands, a finding closed with a
  `closure_class` cannot be archived or moved to cold: the knowledge-graph
  lifecycle leaves it `resolved` and logs the refusal on every run (on the
  Postgres knowledge backend the run stops at that row), and an update that
  sets `archived` or `cold` on it fails. `scripts/ops/deploy-mcp.sh` refuses
  to restart across either gap and prints the apply recipe. Rolling the code
  back while 071 stays applied is safe only while no finding carries a
  `closure_class`: earlier code does not clear the class when it reopens a
  finding, so reopening a classified one (dialectic's resolution included)
  violates the constraint and is reported as "Discovery not found". Check with
  `SELECT count(*) FROM knowledge.discoveries WHERE closure_class IS NOT NULL`;
  if it is not zero, either roll forward or first run
  `UPDATE knowledge.discoveries SET closure_class = NULL, closure_evidence = NULL WHERE closure_class IS NOT NULL`,
  which discards the classes. On the AGE backend the graph nodes keep their
  class properties; earlier code does not read them, but after a later roll
  forward those findings read as classified again until they are next
  reopened or reclassified. Discovery profiles are gone
  (#2137), and the initial listing is progressive (#2328): `tools/list` starts
  with the workflow tools plus `list_tools`, `describe_tool` and `use_tool`,
  and the rest of the catalog stays callable and reachable through them. A
  client that took its tools from a v2.22.0 `lite` or `full` listing therefore
  sees fewer names in the initial list; set `UNITARES_TOOL_ADVERTISEMENT=full`
  to advertise every schema up front. The only callable removed is
  `direct_resume_if_safe`, which only `full` mode advertised. Legacy
  `GOVERNANCE_TOOL_MODE` settings and REST `mode` query parameters are accepted
  but ignored, `minimal` included, so that value no longer restores the v2.22.0
  default surface; see the
  [interface contract](INTERFACE_CONTRACT.md). The server also returns an
  MCP `instructions` string describing the catalog.
- v2.22.0 preserves registered callable names, input schemas, lifecycle
  envelopes, and the selectable `lite` contract; no database migration is
  introduced. Its default discovery profile changes from 29 tools to five.
  Clients that select tools from discovery need `GOVERNANCE_TOOL_MODE=lite`
  in the server environment to retain the wider workflows. Recreate the
  Compose service and reconnect clients after changing the setting. This is
  a discovery behavior change, not a promise of unchanged default workflows.
- The latest server release and `master` are the supported server lines; see
  [SECURITY.md](../.github/SECURITY.md).
- Server aliases and the documented response envelope are the preferred client
  contract. Experimental or operator-internal fields are outside that contract
  and may change in a documented release.
- The in-tree SDK is tested in server CI. A tagged SDK release must pass its
  standalone package tests before publication.
- The governance plugin and host adapter remain thin clients: server policy,
  scoring, identity semantics, and storage stay in this repository.
- When reporting an integration problem, include all component versions rather
  than only the server version.

See the [release process](operations/RELEASE_PROCESS.md) for the checks that
keep this table and published artifacts aligned.
