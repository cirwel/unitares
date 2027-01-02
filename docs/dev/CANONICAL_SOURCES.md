# Canonical Sources

**Last Updated:** 2026-12-29 (Paper v6 scope, per-agent I calibration default, and SN1/AGE drift guards aligned)

Use this page to resolve architecture disputes and doc drift.

Status: canonical authority map for active docs.

## Trust Order

For claims about current runtime behavior, use this order:

1. Runtime code that computes or returns the behavior
2. Prose docs explicitly marked live or canonical
3. Historical docs and archived analyses

This ordering exists because the codebase has accumulated multiple eras of explanation. Some older docs accurately describe earlier phases of the system but no longer describe the runtime that agents interact with today. If an agent reads archived prose before it reads runtime code, it can form a coherent but outdated model of the system. This page exists to prevent that failure mode and give both humans and agents a compact rule for resolving contradictions without guesswork.

Runtime code establishes what executes; it does not establish scientific validity
or operator authorization. Use the dated evaluation record for evidence, the
registered protocol for its decision rule, and the adopted proposal for staged
architecture authority.

## Contested Claims Registry

Facts that were corrected once and must not silently revert. `scripts/diagnostics/check_doc_health.py`
(`check_contested_claims`) warns when the stale wording reappears on a reader-facing surface.
When you correct an architecture fact in prose, add a row here + a deny-pattern there,
and grep all reader-facing docs for the old claim **in the same PR**.

| Claim | Canonical wording | Owner |
|-------|-------------------|-------|
| Client setup | Direct MCP works without hooks. Optional hooks add lifecycle events and automatic edit checks. | [Client guide](../integration/MCP_CLIENTS.md) · `src/local_install.py` |
| Install defaults | The local CLI, file claims and search settings vary by release. Read the promoted tag and source separately. | [Install table](../manual/02-install.md#what-your-version-supports) · `scripts/ci/install_docs.py` |
| File coordination | MCP file claims are advisory. With edit hooks enabled, supported tools use separate short edit leases to block simultaneous edits. | `src/agent_file_claims.py` · `docs/integration/INTENT_MAP.md` |
| EISV / core direction | The operator adopted moving EISV out of the core to an optional module on 2026-10-10. This settles the direction, not implementation authorization: the staged gates and standing governed-review conditions still apply. Successful fresh check-ins still run EISV synchronously; default observe posture controls actuation, not estimator execution. Receipt-only replay supplies no new assessment. Retired assertion: "Whether EISV moves out of the core is an open proposal". | `docs/proposals/active/eisv-core-boundary-v0.md` (operator decision, staged authorization) · `AGENTS.md` / `CLAUDE.md` · `scripts/diagnostics/check_doc_health.py` (`_CONTESTED_CLAIMS`) |
| EISV role, runtime and evidence | The instrument records defined blends of observations and controller history and supplies feedback and inferred recommendations. Integration, interpretation, useful compression, prediction and intervention benefit are distinct claims. Neither architectural dependency nor inconclusive outcome evidence establishes usefulness. | [`EISV_COMPUTATION.md#role-runtime-and-evidence`](../EISV_COMPUTATION.md#role-runtime-and-evidence) (summary owner) · `EVIDENCE_AND_LIMITS.md` / dated evaluations (evidence) · `scripts/diagnostics/check_doc_drift.py` (selected active-surface regression checks) |
| Companion paper v6 scope | `unitares-paper-v6` (DOI `10.5281/zenodo.19647159`, *Information-Theoretic Governance of Heterogeneous Agent Fleets*) covers the Feb–Apr 2026 EISV dynamics and calibration study, not the full current accountability kernel (shared findings, file claims, cross-model consult, governed review, outcomes, reconstruction). Cite `CITATION.cff` for the software and qualify v6 links as the EISV dynamics paper rather than the live system spec. | `README.md` · `CITATION.cff` · `docs/UNIFIED_ARCHITECTURE.md` · `docs/EISV_COMPUTATION.md` |
| Calibration input to I (per-agent vs fleet) | Under default `UNITARES_PER_AGENT_I_CALIBRATION=1` (`SN1`), behavioral `I` uses eligible per-agent tactical calibration (and holds unread under `HU1` when neither per-agent verification nor outcome supply exists), not lifetime fleet strategic bins (restored only if `UNITARES_PER_AGENT_I_CALIBRATION=0`). Retired assertions: claiming the live handler "uses lifetime fleet strategic bins", that the handler's calibration input is "lifetime fleet strategic error", or that "the agent-scoped candidate is measurement-only". | `docs/EISV_COMPUTATION.md` · `src/behavioral_sensor.py` · `src/governance_glossary.py` · `scripts/diagnostics/check_doc_health.py` (`_CONTESTED_CLAIMS`) |
| Agent response to EISV | Report readings faithfully, inspect their source and scope, and support challenges with attributed evidence. Model basin/status labels are classifications; changing a number alone does not demonstrate improvement or recovery. Existing applied holds and recovery rules remain authoritative. | `docs/manual/05-reading-the-signals.md` §5.3 (policy handling) · `skills/dialectic-reasoning/SKILL.md` (challenge procedure) |
| Public product sentence | The tagline is the README's own heading, "Accountability infrastructure for long-running AI agents." The definition is the opening paragraph of the *How it fits together* section of `docs/PRODUCT_DEFINITION.md` (it moved there from the README on 2026-12-21, so the README can describe the product in plain words). It is three sentences long, beginning "UNITARES is self-hosted. Its single-operator federation kernel connects independent runtimes to one operator-controlled server". The former opening sentence, "UNITARES is self-hosted accountability infrastructure for operators running multiple AI agents", left the README in #3380 and is retired. Audience (design intent, not an adoption claim): agents are the users it serves and gives conclusions back to; operators deploy it and hold its authority (product definition, *Who it is for*). Why the package, server and database names say "governance" is defined once, in the [glossary](../ontology/glossary.md#governance-the-name-vs-control). "Many agents, one record." is a display headline for the site, not a definition. A public surface that states the tagline or the definition copies it verbatim rather than re-deriving it; the README states only the tagline. Retired, in any hyphenation and whether the noun is "AI agents" or "AI-agent fleets": "Runtime governance for heterogeneous AI-agent fleets", "Infrastructure for long-lived AI agents", "Runtime governance for long-lived AI agents", "runtime state telemetry for long-lived AI agents". Non-markdown surfaces are covered by `_CONTESTED_EXTRA_SURFACES`; the GitHub repository description is covered by `check_repo_description.py`, run weekly by the `Positioning Surfaces` workflow and pinned as wired by `tests/test_public_positioning_contract.py`. Only the social-preview PNG is still checked by hand, because the tagline is pixels there — which is why the standing rule is not to bake a sentence into an image. | `README.md` (tagline owner) · `docs/PRODUCT_DEFINITION.md` (definition owner) · `scripts/diagnostics/check_doc_drift.py` (`CANONICAL_TAGLINE`, `PRODUCT_CATEGORY`, and `SINGLE_OPERATOR_SCOPE` across the pinned surfaces; `ACTIVE_DOC_CHECKS` on `CLAUDE.md`, `AGENTS.md`, `skills/unitares-governance`, and `skills/governance-fundamentals`) · `scripts/diagnostics/check_doc_health.py` (`_CONTESTED_CLAIMS` and `_CONTESTED_EXTRA_SURFACES`) · `scripts/diagnostics/check_repo_description.py` · `tests/test_readme_evidence_contract.py`, `tests/test_build_public_site.py` · `scripts/dev/brand/render_social_preview.py` (`TAGLINE`) · `cirwel/cirwel-site` `EDITORIAL.md` §1. `PRODUCT_CATEGORY` (`"federation kernel"`) and `SINGLE_OPERATOR_SCOPE` (`"single-operator"`) are checked separately on three headline surfaces (`docs/PRODUCT_DEFINITION.md`, `docs/CAPABILITIES_AND_DEPLOYMENT.md`, `src/tool_modes.py`), and `docs/deployment/glama.md` has its own literal check for `"self-hostable, single-operator federation kernel"`; those four carry the scoped noun `"single-operator federation kernel"` (#2451). `README.md` and `pyproject.toml` do not: both are front-door summaries checked for the canonical tagline only. Meanwhile the multi-authority sense is written `"cross-operator"` or `"multi-principal"` (#2451, #2454). |
| Tool surface measurement | Catalog fingerprints describe source schemas, and the `/mcp/` registrar advertises those schemas verbatim (`tests/test_mcp_schema_parity.py`). Measure the final MCP listing for payload costs. Static hint candidates do not establish caller severity or observed failure incidence. | `src/tool_mode_listing.py` · `scripts/diagnostics/tool_surface_cost.py` · `scripts/diagnostics/hint_target_advertisement.py` |
| Redis posture | PostgreSQL is the primary durable store for identities, session bindings (`core.session_bindings`), onboard pins (`core.onboard_pins`), identity anchors (`core.identity_anchors`), OAuth state (`core.oauth_state`), and provider cooldowns (`core.provider_cooldowns`). Redis multi-process modules (`redis_client.py`, `metadata_cache.py`, `distributed_lock.py`, `rate_limiter.py`) and Compose `--profile redis` are retained as an optional opt-in acceleration cache (off by default unless `REDIS_URL`, `REDIS_SENTINEL_HOSTS`, or `REDIS_ENABLED=1` is configured; adopted via `operator-decision` KG `2026-12-28T07:39:22.587940+00:00`, updated `2026-12-29T00:13:07Z`: *"(Recommended) Make Redis optional opt-in by default and flip UNITARES_SESSION_MIRROR_SHADOW/APPLY default-ON without a 24h soak, keeping Redis modules and --profile redis available for multi-process opt-in (approve PR #3760)"*, with revisit trigger if multi-process becomes the default deployment shape). Retired assertion: calling Redis the "de-facto primary session store" or "not optional". | `docs/UNIFIED_ARCHITECTURE.md` · `docs/operations/redis-retirement-soak-runbook.md` · `src/cache/redis_client.py` · `src/services/identity_continuity.py` |
| PostgreSQL extensions & Apache AGE | Apache AGE is retired as a required extension; plain PostgreSQL (`pgcrypto`, `pg_trgm`) is the sole canonical store (`pgvector` is optional for `bge-m3`/HNSW, and pure-NumPy `UNITARES_EMBEDDING_RUNTIME=numpy` requires no extensions), including `knowledge.discovery_edges` for `supersedes`/`related`/`responds_to` edges and `knowledge(action="supersede")`. `UNITARES_KNOWLEDGE_BACKEND=age` is a deprecated 1-release alias for `postgres`. Retired assertions: claiming the AGE extension is required, labelling the active store `PostgreSQL + AGE`, or claiming `discovery_edges` / `supersede` / `superseded_by` require the AGE backend. | `src/db/postgres_backend.py` (`REQUIRED_EXTENSIONS`) · `src/knowledge_graph.py` · `db/postgres/README.md` · `scripts/diagnostics/check_doc_health.py` (`_CONTESTED_CLAIMS`) |
| Database bootstrap | The server refuses an uninitialized database. Docker initializes an empty volume through `db/postgres/docker-initdb.sh`; advanced bare-metal installs and resets run `scripts/install/bootstrap_postgres.sh --apply` before restart. | `src/db/postgres_backend.py` · `db/postgres/docker-initdb.sh` · `scripts/install/bootstrap_postgres.sh` |
| PyPI publication | Two packages are published on PyPI: `unitares` (the server and its command) and `unitares-sdk` (the client library). Use the matching Git tag only for deliberate unreleased-source testing. | `agents/sdk/README.md` · `docs/COMPATIBILITY.md` |
| REST tool-call envelope | `POST /v1/tools/call` accepts `{"name":"<tool>","arguments":{...}}`; the key is `name`, not `tool`. | `src/http_api.py` · `scripts/unitares` · `tests/test_http_endpoints.py` |
| CIRS per-protocol actions | `cirs_protocol` routes `action` per protocol, and only `void_alert` and `state_announce` take `emit`. `coherence_report` takes `compute` (pairwise, `target_agent_id` required) or `query`; `boundary_contract` takes `set`/`get`/`list`; `governance_action` takes `initiate`/`respond`/`query`/`status`. Neither `coherence_report` nor `governance_action` has an `emit` action. | `src/mcp_handlers/cirs/coherence.py` · `src/mcp_handlers/cirs/governance_action.py` · `docs/guides/CIRS_PROTOCOL.md` |
| CIRS boundary_contract parameters | `boundary_contract set` sets the caller's own contract and takes `trust_default`, `trust_overrides`, `void_response_policy`, `max_delegation_complexity` and `accept_coherence_threshold`, all optional; it takes no `target_agent_id`. `trust_level` and `void_policy` are read by no handler, so a call using them stores `partial` and `notify` whatever it asked for. | `src/mcp_handlers/cirs/boundary.py` · `src/mcp_handlers/schemas/core.py` · `docs/guides/CIRS_PROTOCOL.md` |
| Warmup and baselining | With unread axes held by default (`HU1`), three stages count read check-ins (after the first three unreadable check-ins): check-ins 1–5 use the Φ cold-start prior (`behavioral.confidence < 0.3`); check-ins 6–27 use fixed universal thresholds once ≥3 readings arrive (or draw `safe`/risk `0` via `insufficient_reading` when still unread); at check-in 28, `baseline_confidence >= 0.8` against the 30-read target enables self-relative z-score scoring (`1–2 / 3–24 / 25` when `UNITARES_HOLD_UNREAD_AXES=0`). Absolute safety floors apply to scored dimensions (`< 10` check-ins since last reading), and structural basin gates remain in force. | `docs/EISV_COMPUTATION.md` · `src/behavioral_state.py` · `src/cold_start_risk_confirmation.py` · `src/governance_monitor.py` |
| Assessment and final policy authority | Behavioral assessment owns the post-cold-start assessment. ODE state still feeds final structural basin, void and coherence checks; under default `SN1`/`SD1`, ODE coherence and regime no longer feed back into behavioral E/I/S observations. Φ is telemetry by default. Retired wording: “ODE (diagnostic only)” and “parallel ODE model is diagnostic by default”. | `docs/EISV_COMPUTATION.md` · `src/governance_monitor.py` · `src/monitor_decision.py` |
| Raw coordinates and relative risk | With behavioral-sensor inputs, E/I/S are smoothed weighted indices and V separately smooths raw E_obs−I_obs. Assessment adds baseline-relative comparisons after warmup; raw coordinates are not z-scores. Retired wording: “Each score is self-relative after warmup”. | `src/behavioral_sensor.py` · `src/behavioral_state.py` · `src/behavioral_assessment.py` |
| Outcome-evidence trust | `record_result()` records an outcome claim and its provenance; it does not make an agent-authored result independently true. CI-, tool-, or operator-authored evidence can be a stronger calibration anchor. If the monitored process controls both confidence and every outcome record, it can forge a consistent story. | `docs/SCOPE_AND_THREAT_MODEL.md` · `src/grounding/outcome_anchors.py` · `src/mcp_handlers/observability/outcome_events.py` |
| Current public ablation read | The frozen 2026-08-09 trusted-anchor matrix classifies all 12 overall scope/window/lead slices `NON_DETECTION` against the best-of-candidates null (selective p = 0.070–0.567). That does not establish absence or refutation; unadjusted lift is not selection-adjusted evidence, and no prevention is demonstrated. | `docs/operations/eisv-ablation-frozen-2026-08-09.md` · `docs/REVIEWER_GUIDE.md` |
| What that read licenses | A non-detection, not a demonstrated negative and not a ceiling on forecasting power. Predictive lift is **unresolved** in that frozen record; the registered protocol owns the current schedule and amendments. The instrument's power on a cohort of that shape is measured, not assumed. | `docs/operations/falsifiability-power-audit-2026-08-23.md` · `scripts/analysis/ablation_power_probe.py` · `docs/proposals/registered/eisv-outcome-grounding-stop-rule-v0.md` |
| Pausing and posture | Under the default `observe` posture a recommended pause is recorded as guidance and holds nothing; under `enforce` the circuit breaker applies a durable pause, which refuses check-ins and new shared-memory entries in either posture until expiry, recovery, review or an operator lifts it. A loop cooldown refuses check-ins only under `enforce` (#3436). Every mechanism that can stop an agent, and its behavior under each posture, is in the generated [`STOP_PATHS.md`](../STOP_PATHS.md). Retired: an unqualified "a pause holds governed writes", "can still pause a later check-in", "`pause` means stop", "halt current approach", and loop cooldowns described as outside the posture, independent controls, or enforced in both postures. | `src/stop_paths.py` (owner) · `scripts/dev/stop_paths_catalog.py` (`--check` in CI) · `tests/test_stop_paths.py` · `scripts/diagnostics/check_doc_health.py` (`_CONTESTED_CLAIMS`; the loop-cooldown rule is in `_CONTESTED_PARAGRAPH_CLAIMS`, matched across wrapped lines) |

## Current Architecture Truth

These files are the canonical runtime sources for current behavior:

| Topic | Canonical source | Why it matters |
|------|-------------------|----------------|
| Shared runtime state and monitor access | `src/agent_state.py`, `src/mcp_handlers/shared.py` | Defines the live singleton/facade that many handlers dereference |
| Core governance runtime | `src/governance_monitor.py` | Initializes dual-log grounding, behavioral state, ODE diagnostics, calibration hooks, and verdict flow |
| Dual-log grounding | `src/dual_log/continuity.py` | Cross-checks reflective inputs against operational signals and tool-derived complexity |
| Behavioral EISV state | `src/behavioral_state.py` | Defines warmup, bootstrap confidence, baselining, and self-relative assessment |
| Behavioral sensor inputs | `src/behavioral_sensor.py` | Shows which observable signals feed behavioral EISV |
| Public semantics returned to operators/agents | `src/services/runtime_queries.py` | Declares the surfaced state hierarchy; final policy authority is in `src/monitor_decision.py` |
| Calibration and outcome ingestion | `src/calibration.py`, `src/auto_ground_truth.py`, `src/grounding/outcome_anchors.py` | Defines outcome records, provenance classes, anchor scopes, and confidence correction; independence depends on the producer |

## How To Use This Page

Use this page differently depending on the task:

- If you are summarizing the system, read `docs/PRODUCT_DEFINITION.md` for the product framing, then `docs/UNIFIED_ARCHITECTURE.md` for the layered architecture, then confirm the relevant claims in the runtime files listed above. The architecture summary copies the product definition's headline sentence; `README.md` owns the public tagline, and the product definition owns the opening definition (see the public product sentence row above).
- If you are debugging a discrepancy between docs and behavior, skip straight to the runtime files and treat prose as secondary evidence.
- If you are changing architecture docs, update the relevant live doc and then verify that the runtime source still supports the wording.
- If you are changing runtime semantics, update this file only if the authority map or doc classifications have changed.

This page is not intended to duplicate the full architecture narrative. It is the index that tells you where truth lives and which docs are allowed to summarize that truth.

## Active Docs

These docs should stay aligned with the runtime sources above:

| Doc | Status | Intended use |
|-----|--------|--------------|
| `README.md` | live overview | Public-facing summary and top-level framing |
| `docs/PRODUCT_DEFINITION.md` | canonical product framing | What UNITARES is: the one-sentence product, the five questions the record answers, the Core/userland boundary, and the honest limits |
| `docs/UNIFIED_ARCHITECTURE.md` | canonical prose summary | Human-readable architecture explanation: the record's layers, the check-in and policy action, transports, and storage |
| `docs/EISV_COMPUTATION.md` | canonical instrument reference | Owner of EISV role/runtime/evidence framing and computation: inputs, smoothing, warmup, risk, margin and ODE coupling; dated evaluations own their findings |
| `docs/manual/05-reading-the-signals.md` §5.3 | canonical agent-facing reference | Owner of agent-facing policy-action handling: what each `action` / `sub_action` asks the agent to do |
| `docs/guides/TROUBLESHOOTING.md` | live troubleshooting guide | Failure diagnosis and practical remediation |
| `docs/operations/OPERATOR_RUNBOOK.md` | live operator guide | Startup, health checks, and operator procedures |
| `docs/guides/START_HERE.md` | thin compatibility entrypoint | Minimal workflow and links outward; should stay short |
| `docs/operations/database_architecture.md` | thin infrastructure reference | Storage/backend facts only; should not restate runtime semantics |
| `docs/operations/DEFINITIVE_PORTS.md` | thin operational registry | Port assignments only; should stay small and factual |

## Specialized Active Docs

These are live but intentionally specialized. They should not be treated as general onboarding or architecture truth:

| Doc | Status | Intended use |
|-----|--------|--------------|
| `docs/guides/CIRS_PROTOCOL.md` | specialized protocol reference | CIRS-specific coordination flows |
| `docs/dev/CIRCUIT_BREAKER_DIALECTIC.md` | specialized recovery reference | Circuit-breaker and dialectic recovery flow |
| `docs/dev/KNOWLEDGE_GRAPH_SEMANTICS.md` | specialized developer reference | Shared-memory write/read, link, and audit semantics |
| `docs/dev/SESSION_KEY_DERIVATION.md` | specialized developer reference | Session-key resolution priority and proof-origin trust model |
| `docs/dev/TOOL_REGISTRATION.md` | specialized developer reference | MCP/tool registration work |

## Supporting Non-Canonical Artifacts

These are useful, but they are not runtime authority:

| Artifact | Status | Intended use |
|-----|--------|--------------|
| Paper / preprint snapshots | versioned research framing | Explain a dated architecture and deployment snapshot; not the live canonical system description |
| `docs/CHANGELOG.md` | release history | Track what changed over time; not a substitute for current runtime semantics |

## Known Stale-Risk Patterns

If you see these in active docs, treat them as drift candidates:

- "system operates on agent-reported inputs"
- descriptions implying self-report is the sole or primary substrate
- descriptions that collapse behavioral assessment and final policy, either giving the ODE sole authority or denying its structural influence
- descriptions that omit dual-log grounding from the live architecture

Additional stale-risk patterns:

- long onboarding docs that quietly become second architecture manuals
- operational docs that start restating runtime semantics
- niche deployment guides that read like the default local path
- references to archived design language without an explicit historical label

## Maintenance Rules

Use these rules when deciding whether to edit, shrink, or add a doc:

1. If the content is broad and user-facing, prefer updating an existing live doc rather than creating a new one.
2. If the content is narrow and task-specific, mark it as specialized so agents do not treat it as default guidance.
3. If a doc mainly points to other docs, keep it thin and add an explicit status line saying so.
4. If a statement describes runtime behavior, verify it against the canonical source files before merging.
5. If a doc becomes historical, delete it or note its status inline. Do not preserve stale docs.

The goal is not to minimize documentation at all costs. The goal is to keep the active docs set small enough that agents can form the right model quickly, while still preserving specialized references for the narrower workflows that genuinely need them.

For EISV summaries, link the role/runtime/evidence section rather than copying
a second contract. State whether a claim concerns shipped behavior, staged
architecture, an intended interpretation or a demonstrated result. Preserve
dated evaluation scope and do not turn a wording correction into a new runtime
or recovery rule. Selected known regressions are checked by `check_doc_drift.py`;
those phrase checks do not establish semantic completeness.
