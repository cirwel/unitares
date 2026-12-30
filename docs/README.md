# UNITARES Documentation

Documentation map for the self-hosted, single-operator
[UNITARES federation kernel](../README.md). Canonical references, operator
runbooks, research provenance, and optional essays stay separate so proposals
and analogies are not mistaken for deployed contracts.

## Start here

| You are… | Read in this order |
|---|---|
| **Reviewing / first-time visitor** | [repo README](../README.md) → [Product](PRODUCT_DEFINITION.md) → [Architecture](UNIFIED_ARCHITECTURE.md) → [Interface](INTERFACE_CONTRACT.md) → [Evidence & limits](EVIDENCE_AND_LIMITS.md) |
| **Installing or operating** | [User manual](manual/README.md) ([install](manual/02-install.md) · [running](manual/03-running-the-server.md) · [operating](manual/06-operating.md)) → [Playbook](install/PLAYBOOK.md) → [Operator runbook](operations/OPERATOR_RUNBOOK.md) |
| **Integrating an agent client** | [`INTERFACE_CONTRACT.md`](INTERFACE_CONTRACT.md) → [`integration/MCP_CLIENTS.md`](integration/MCP_CLIENTS.md) → [`manual/04-integrating-agents.md`](manual/04-integrating-agents.md) → [`guides/TROUBLESHOOTING.md`](guides/TROUBLESHOOTING.md) |
| **Contributing or reading research** | [`../AGENTS.md`](../AGENTS.md) → [`ontology/README.md`](ontology/README.md) → [`EVALUATION_INDEX.md`](EVALUATION_INDEX.md) → [`proposals/README.md`](proposals/README.md) |

Project status & policies: [roadmap](ROADMAP.md),
[compatibility](COMPATIBILITY.md), [governance](GOVERNANCE.md),
[support](../.github/SUPPORT.md), and
[contributing](../.github/CONTRIBUTING.md).

## User manual & canonical references

- **[`manual/README.md`](manual/README.md)** — task-ordered walkthrough (overview · install · running · integrating · reading the record · operating · troubleshooting).
- **[`PRODUCT_DEFINITION.md`](PRODUCT_DEFINITION.md)** — plain-language product statement, Core/userland boundary, and honest limits.
- **[`UNIFIED_ARCHITECTURE.md`](UNIFIED_ARCHITECTURE.md)** — canonical layered architecture, module map, and maturity table.
- **[`CAPABILITIES_AND_DEPLOYMENT.md`](CAPABILITIES_AND_DEPLOYMENT.md)** — core vs. advanced capabilities, prerequisites, and discovery vs. readiness.
- **[`INTERFACE_CONTRACT.md`](INTERFACE_CONTRACT.md)** — versioned, transport-neutral capability names and host lifecycle boundary.
- **[`EISV_COMPUTATION.md`](EISV_COMPUTATION.md)** — how each check-in's state estimate, risk, margin, and warmup stages are computed.
- **[`SCOPE_AND_THREAT_MODEL.md`](SCOPE_AND_THREAT_MODEL.md)** — target deployment, signal grounding, threat boundaries, and open questions.
- **[`EVIDENCE_AND_LIMITS.md`](EVIDENCE_AND_LIMITS.md)** — public claim ledger with evidence classes, deployment record, and cross-operator blocker.
- **[`REVIEWER_GUIDE.md`](REVIEWER_GUIDE.md)** — guided tour and self-runnable falsifiability harness for evaluators.
- **[`DEPLOYMENT_SECURITY.md`](DEPLOYMENT_SECURITY.md)** — Compose security posture, profiles, exposure controls, and verification.
- **[`trust-contract.md`](trust-contract.md)** — system guarantees, boundaries, and failure reporting.
- **[`FLAGS.md`](FLAGS.md)** — generated catalog of `UNITARES_*` / `GOVERNANCE_*` environment flags.
- **[`REPO_SCOPE.md`](REPO_SCOPE.md)** — what belongs in Core vs. an operator's deployment repo.
- **[`PRODUCTION_SNAPSHOT.md`](PRODUCTION_SNAPSHOT.md)** — frozen live metrics and dashboard views.
- **[`CHANGELOG.md`](CHANGELOG.md)** — current major release history (see [`releases/`](releases/) for per-release errata and [`releases/archive/CHANGELOG-pre-3.0.md`](releases/archive/CHANGELOG-pre-3.0.md) for pre-3.0).

## Guides, install & integration

- **Subsystem skills** (co-located with code):
  [Agent lifecycle (`skills/governance-lifecycle/SKILL.md`)](../skills/governance-lifecycle/SKILL.md) ·
  [Knowledge graph (`skills/knowledge-graph/SKILL.md`)](../skills/knowledge-graph/SKILL.md)
- **`guides/`** — [`AGENT_SESSION_WALKTHROUGH.md`](guides/AGENT_SESSION_WALKTHROUGH.md) (end-to-end captured session),
  [`CONSULT.md`](guides/CONSULT.md),
  [`CODEX_START.md`](guides/CODEX_START.md),
  [`TROUBLESHOOTING.md`](guides/TROUBLESHOOTING.md),
  [`CIRS_PROTOCOL.md`](guides/CIRS_PROTOCOL.md),
  [`kg-audit-limits.md`](guides/kg-audit-limits.md),
  [`kg-statistics.md`](guides/kg-statistics.md),
  [`INDEPENDENT_OPERATOR_COHORT.md`](guides/INDEPENDENT_OPERATOR_COHORT.md) (v0 closed),
  [`START_HERE.md`](guides/START_HERE.md) (redirect)
- **`install/` & `deployment/`** —
  [`CHOOSING_INSTALLATION.md`](install/CHOOSING_INSTALLATION.md),
  [`HOMEBREW_SETUP.md`](install/HOMEBREW_SETUP.md),
  [`PLAYBOOK.md`](install/PLAYBOOK.md) (bare-metal source install),
  [`cross-machine-surface.md`](install/cross-machine-surface.md) (2026-04-24 audit),
  [`deployment/glama.md`](deployment/glama.md)
- **`integration/`** —
  [`MCP_CLIENTS.md`](integration/MCP_CLIENTS.md),
  [`T3_CODE.md`](integration/T3_CODE.md),
  [`REMOTE_CONNECTORS.md`](integration/REMOTE_CONNECTORS.md),
  [`INTENT_MAP.md`](integration/INTENT_MAP.md) *(draft)*,
  [`INTENT_MAP_AUDIT.md`](integration/INTENT_MAP_AUDIT.md) *(draft)*

## Operations & developer internals

- **`operations/`** → [`operations/README.md`](operations/README.md) separates live runbooks from dated records. Key docs:
  [Operator runbook](operations/OPERATOR_RUNBOOK.md),
  [port registry](operations/DEFINITIVE_PORTS.md),
  [database architecture](operations/database_architecture.md),
  [offline record export](operations/OFFLINE_EXPORT.md),
  [deployment-data caveat](operations/DEPLOYMENT_DATA_CAVEAT.md).
- **`dev/`** — developer-internal references:
  [`CANONICAL_SOURCES.md`](dev/CANONICAL_SOURCES.md) (dispute resolution),
  [`DRIFT_LEDGER.md`](dev/DRIFT_LEDGER.md) (guard/seam index),
  [`GOVERNANCE_SENSITIVITY.md`](dev/GOVERNANCE_SENSITIVITY.md),
  [`KNOWLEDGE_GRAPH_SEMANTICS.md`](dev/KNOWLEDGE_GRAPH_SEMANTICS.md),
  [`SESSION_KEY_DERIVATION.md`](dev/SESSION_KEY_DERIVATION.md),
  [`TOOL_REGISTRATION.md`](dev/TOOL_REGISTRATION.md),
  [`TOOL_EDGE_INDEX.md`](dev/TOOL_EDGE_INDEX.md) *(generated)*,
  [`TOOL_REFERENCE.md`](dev/TOOL_REFERENCE.md) *(generated)*,
  [`REVIEW_HISTORY_IMPORT.md`](dev/REVIEW_HISTORY_IMPORT.md),
  [`CIRCUIT_BREAKER_DIALECTIC.md`](dev/CIRCUIT_BREAKER_DIALECTIC.md),
  [`proposals-layout-2347.md`](dev/proposals-layout-2347.md).

## Research, provenance & essays

| Area | Entry point | What lives there |
|---|---|---|
| **Identity ontology & glossary** | [`ontology/README.md`](ontology/README.md) | Identity rules ([`identity.md`](ontology/identity.md)), EISV telemetry envelope ([`eisv-telemetry-envelope-v1.md`](ontology/eisv-telemetry-envelope-v1.md)), and [`glossary.md`](ontology/glossary.md) ([published site](https://cirwel.github.io/unitares/glossary.html)) |
| **Evaluations & ablations** | [`EVALUATION_INDEX.md`](EVALUATION_INDEX.md) | Catalog of validation scripts, labeled sets, and dated studies under [`evaluations/`](evaluations/) |
| **Proposals & RFCs** | [`proposals/README.md`](proposals/README.md) | [Active designs](proposals/active/README.md), [registered protocols](proposals/registered/README.md), and [archived work](proposals/archive/README.md) |
| **Dated audits & plans** | [`analysis/`](analysis/) · [`plans/`](plans/) | Point-in-time measurement reads, audits, and execution plans (not deployed contracts) |
| **Optional essays** | [`essays/README.md`](essays/README.md) | Non-normative analogies and philosophical readings |
| **Assets** | [`assets/`](assets/) | Rendered diagrams referenced from the root README |

## Sibling repos

- Companion EISV paper (Feb–Apr 2026 study): [`unitares-paper-v6`](https://github.com/cirwel/unitares-paper-v6) (DOI [10.5281/zenodo.19647159](https://doi.org/10.5281/zenodo.19647159))
- Plugin (skills & hooks): [`unitares-governance-plugin`](https://github.com/cirwel/unitares-governance-plugin)
- Discord bridge: [`unitares-discord-bridge`](https://github.com/cirwel/unitares-discord-bridge)
- Pi embodiment: [`anima-mcp`](https://github.com/cirwel/anima-mcp)
