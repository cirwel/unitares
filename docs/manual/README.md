# UNITARES User Manual

A task-ordered walkthrough for **operators** standing up the server and
**integrators** wiring agents into it.

> This manual is a guided front door, not the canonical spec. Where it
> summarizes a deeper doc it links to it; **if this manual and runtime code
> disagree, runtime code wins**
> ([`../dev/CANONICAL_SOURCES.md`](../dev/CANONICAL_SOURCES.md)). For the
> one-paragraph overview and 60-second demo, start at the
> [repo README](../../README.md).

UNITARES is a self-hosted, single-operator federation kernel: independent agent
runtimes share one operator-controlled record (identity and lineage, durable
findings, structured review, typed outcomes) over MCP or HTTP while keeping
their own models, tools, and loops
([product definition](../PRODUCT_DEFINITION.md); why the package still says
"governance": [glossary](../ontology/glossary.md#governance-the-name-vs-control)).
Each check-in also returns an EISV-derived policy recommendation — observational
by default, with opt-in hard-hold enforcement
([computation contract](../EISV_COMPUTATION.md#role-runtime-and-evidence)).
Identity, authorization, archive, durable-pause, and coordination boundaries
remain authoritative; the host remains responsible for actions outside them.

## Chapters

| Chapter | Covers |
|---|---|
| **[1 · Overview & concepts](01-overview.md)** | What UNITARES is, where it fits, the record's vocabulary, policy actions, and the EISV instrument |
| **[2 · Installation](02-install.md)** | Local one-command install, Docker on a server, and links to source/Homebrew paths |
| **[3 · Running the server](03-running-the-server.md)** | Entry point, ports, transports, dashboard, environment flags, optional parts, and remote exposure |
| **[4 · Integrating agents](04-integrating-agents.md)** | Check-in loop, identity rules, primary tools, response shapes, and policy-action handling |
| **[5 · Reading the record](05-reading-the-signals.md)** | Findings, outcomes and their trust boundary, policy actions/recovery, and interpreting EISV honestly |
| **[6 · Operating](06-operating.md)** | Resident agents, security posture, database ownership, tuning, updates, backups, and runbooks |
| **[7 · Troubleshooting](07-troubleshooting.md)** | Routes to the symptom-indexed troubleshooting guide and install playbook |

**Fast paths:**
- **Operator ("just make it run"):** [2 · Installation](02-install.md) → [3 · Running the server](03-running-the-server.md).
- **Integrator ("wire my agent"):** [4 · Integrating agents](04-integrating-agents.md) → [5 · Reading the record](05-reading-the-signals.md).

## Canonical references

Keep these open alongside the manual:

- **Product & architecture:** [`../PRODUCT_DEFINITION.md`](../PRODUCT_DEFINITION.md) · [`../UNIFIED_ARCHITECTURE.md`](../UNIFIED_ARCHITECTURE.md) · [`../CAPABILITIES_AND_DEPLOYMENT.md`](../CAPABILITIES_AND_DEPLOYMENT.md)
- **Contracts & tools:** [`../INTERFACE_CONTRACT.md`](../INTERFACE_CONTRACT.md) · [`../dev/TOOL_REFERENCE.md`](../dev/TOOL_REFERENCE.md) · [`../EISV_COMPUTATION.md`](../EISV_COMPUTATION.md)
- **Scope & evaluation:** [`../SCOPE_AND_THREAT_MODEL.md`](../SCOPE_AND_THREAT_MODEL.md) · [`../REVIEWER_GUIDE.md`](../REVIEWER_GUIDE.md)
- **Clients & operations:** [`../integration/MCP_CLIENTS.md`](../integration/MCP_CLIENTS.md) · [`../integration/REMOTE_CONNECTORS.md`](../integration/REMOTE_CONNECTORS.md) · [`../install/PLAYBOOK.md`](../install/PLAYBOOK.md) · [`../operations/OPERATOR_RUNBOOK.md`](../operations/OPERATOR_RUNBOOK.md) · [`../README.md`](../README.md)
