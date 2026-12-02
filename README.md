<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/unitares-lockup-dark.svg">
  <img src="docs/assets/unitares-lockup.svg" width="420" alt="UNITARES">
</picture>

### Accountability infrastructure for long-running AI agents.

**Shared memory, advisory edit leases, and structured review across agent runtimes.**
A self-hosted record and coordination layer so cooperating sessions across tools
share findings, supersession chains, review objections, test outcomes, and
file-edit leases.

[![Tests](https://github.com/cirwel/unitares/actions/workflows/tests.yml/badge.svg)](https://github.com/cirwel/unitares/actions/workflows/tests.yml)
[![Python](https://img.shields.io/badge/python-3.14+-5C544A?style=flat-square&labelColor=1A1612)](https://www.python.org/downloads/)
[![License](https://img.shields.io/badge/license-Apache_2.0-5C544A?style=flat-square&labelColor=1A1612)](LICENSE)
[![DOI](https://img.shields.io/badge/DOI-10.5281%2Fzenodo.19647159-7A1F1F?style=flat-square&labelColor=1A1612)](https://doi.org/10.5281/zenodo.19647159) [![Glama score](https://glama.ai/mcp/servers/cirwel/unitares/badges/score.svg)](https://glama.ai/mcp/servers/cirwel/unitares)

</div>

Agent work outlives the process that started it. Each agent runtime keeps its
own conversation history and client-private memory, with no shared claim history
or edit-lock state across tools. Git, scratchpads, and handoff notes carry code
and in-flight task state; UNITARES keeps the shared record of claims, reviews,
and outcomes across runs, and coordinates concurrent edits through the lease
plane and advisory per-file edit leases for Claude Code and Codex via the
companion plugin. When a finding is corrected or a change is challenged, the
next session reads the updated record instead of acting on a superseded claim.

Any agent or model that speaks MCP or HTTP can write its findings, reviews, and
outcomes to one operator-owned record, with ready integrations for Claude Code,
Codex, and Hermes Agent.

**[Walk through a recorded incident →](https://cirwel.github.io/unitares/demo.html)** · [Read the evidence](docs/EVIDENCE_AND_LIMITS.md) · [Install](#install)

## What it provides

| Workflow | Mechanism |
|---|---|
| **Coordinate concurrent edits** | **Coordination and edit leases**: the lease plane tracks claimed surfaces, and the companion plugin adds advisory per-file edit leases for Claude Code and Codex—temporary file claims that cooperating sessions check before editing. |
| **Share findings across tools** | **Claims and evidence**: findings keep their sources and corrections outside any single context window. When a finding is superseded, the older entry links forward to its replacement. |
| **Keep review objections and outcomes** | **Governed review** and **Outcome grounding**: reviewer objections, open conditions, and recorded test, build, or task results stay attached to the work across restarts. |
| **Hand off work across restarts** | **Identity and lineage** and **Reconstruction**: every write is bound to the process that made it, a successor can declare explicit lineage, and a new process can search or export prior findings, open review conditions, and outcomes before acting. |

## See the record before installing

Three agents, three sessions, one bug:

1. **Codex** hits a failing test, records "upload retry test is flaky", and exits.
2. **Claude Code** later finds the cause, a clock-skew bug, and records it as the
   replacement for Codex's finding.
3. **Hermes Agent** picks the work up in a later session. It searches before
   editing code and gets both findings: Codex's marked superseded, with a link
   to Claude Code's.

The older finding links to its replacement, so the search result itself shows
which claim is current. Hermes can also declare that it continues Codex's work,
and the record keeps that as explicit lineage.

The calls behind it are `store_finding`, a supersede, and
`search_shared_memory`; searching requires no identity.

For the same flow with captured server responses, see the [two-process walkthrough](docs/guides/AGENT_SESSION_WALKTHROUGH.md). For a larger incident with several agents, open the [service-reload fixture demo](https://cirwel.github.io/unitares/demo.html) in the browser.

## Install

**Single-process trial** (Python 3.14+, no Docker, PostgreSQL, or Redis — [trial server](src/trial_mcp.py)): run `pip install . && unitares-trial` (or `python src/mcp_server_std.py --trial`). State lives in `~/.local/share/unitares/trial.sqlite3` (`--db PATH` overrides); `unitares-trial export-bundle <dir>` exports findings as a portable `unitares.shared-memory.bundle`.

**Docker Compose** (any platform, with Git, `curl`, and Docker Compose) starts the latest published release: the server, PostgreSQL with AGE and pgvector, Redis, and the coordination plane.

```bash
v=$(curl -fsSL https://raw.githubusercontent.com/cirwel/unitares/master/PUBLISHED_VERSION) && git clone --branch "v$v" --depth 1 https://github.com/cirwel/unitares.git && cd unitares && docker compose up -d --wait
```

Then connect MCP clients at `http://localhost:8767/mcp/` and open the dashboard at `http://localhost:8767/dashboard` ([Docker quickstart](docs/manual/02-install.md#21-docker-quickstart)).

- **Update:** `./scripts/unitares update` backs up PostgreSQL, applies migrations, and verifies deep health ([updating](docs/manual/02-install.md#updating)).
- **Stack profiles:** add [`docker-compose.full.yml`](docs/manual/02-install.md#24-quickstart-defaults-and-a-full-setup) for local semantic search and hybrid ranking, or use the [core profile](docs/manual/02-install.md#a-smaller-stack-the-core-profile) to run only the server and PostgreSQL.
- **Ports in use:** if 8767 or 8788 is already taken, clone first and put `GOVERNANCE_HOST_PORT` and `LEASE_PLANE_HOST_PORT` in `.env` before `docker compose up` ([Docker quickstart](docs/manual/02-install.md#21-docker-quickstart)); Compose, the demos and `./scripts/unitares` all read it.
- **One stack per machine:** Docker and Homebrew keep separate data ([installation choices](docs/install/CHOOSING_INSTALLATION.md)). Compose container names are fixed, so run `docker compose down` (without `-v`) in an earlier checkout before starting another, or use the [managed launcher](docs/manual/02-install.md#managed-checkout-alternative) (`scripts/install/launch.sh`).

**Homebrew preview** (Apple Silicon macOS): install the native service formulas from [`cirwel/unitares`](https://github.com/cirwel/homebrew-unitares) using its [install](https://github.com/cirwel/homebrew-unitares#install) and [first-time setup](https://github.com/cirwel/homebrew-unitares#first-time-setup) guides. `unitares update` runs coordinated backups, migrations, and health checks; kegs that predate it use the tap's [one-time manual transition](https://github.com/cirwel/homebrew-unitares#upgrades-and-recovery).

**Connect agents and models** ([Integrating agents](docs/manual/04-integrating-agents.md)):
- **Claude Code, Codex, and ChatGPT:** [`unitares-governance-plugin`](https://github.com/cirwel/unitares-governance-plugin) wires MCP, skills, lifecycle hooks, and per-file edit leases for Claude Code and Codex, and builds a hook-free portable skill package for ChatGPT ([ChatGPT package guide](https://github.com/cirwel/unitares-governance-plugin/blob/master/docs/chatgpt.md)).
- **Hermes Agent and OpenAI-compatible clients:** [`unitares-host-adapter`](https://github.com/cirwel/unitares-host-adapter).
- **Other MCP clients, hosted connectors, and Python agents:** [Streamable HTTP MCP](docs/integration/MCP_CLIENTS.md) (`npx mcp-remote` for stdio-only clients; Bearer or OAuth on a dedicated listener for hosted connectors such as Claude.ai and ChatGPT), the [Python SDK](agents/sdk/README.md) (`pip install unitares-sdk`), or the [resident agent runtime](https://github.com/cirwel/unitares-resident).
- **Optional server-side models:** the core record runs without model APIs or keys. Run `./scripts/unitares model` to connect a local OpenAI-compatible server (Ollama, vLLM, LM Studio, or llama.cpp) for `consult` and in-process review ([choose a model](docs/manual/02-install.md#choose-a-model-optional)), or enable the [agent orchestrator](docs/manual/02-install.md#24-quickstart-defaults-and-a-full-setup) for cross-family CLI review.

## Who it is for

UNITARES is designed with agents as its users: they write to the record, and it gives its conclusions back to them. Operators deploy it on infrastructure they control and hold its authority. It is built for long-lived AI agents across vendors, where work spans sessions, repositories, or runtimes. It works alongside Git, issue trackers, handoff notes, evals, and guardrails: each agent keeps its own loop and model, while UNITARES ties their identities, claims, reviews, and outcomes into one queryable record (see [scope and threat model](docs/SCOPE_AND_THREAT_MODEL.md)). The operator is whoever administers a deployment, one person or a team holding its operator credentials, so "single-operator" means one administrative root, not one user.

## How it fits together

UNITARES is self-hosted. Its single-operator federation kernel connects independent runtimes to one
operator-controlled server over MCP or HTTP, where they share a durable record
while keeping their own models, tools, and loops. They interoperate with each
other over their own transports or A2A; UNITARES is the record behind them, not
the transport between them.

Beyond an activity log, the record preserves lineage and supersession: claims
and evidence, reviews, and outcomes stay bound to the process that recorded
them, and a superseded claim links forward to its replacement.

Two instruments work on that record:

- **EISV** runs on each successful fresh check-in (whether from agent-authored
  `sync_state` milestone calls or host lifecycle hooks), while search, findings,
  reviews, and edit leases operate directly. It summarizes behavioral
  observations over time and returns state feedback and a policy recommendation
  ([computation contract](docs/EISV_COMPUTATION.md#role-runtime-and-evidence)).
  The project calls this **Digital proprioception**: it gives an agent
  runtime [proprioception](docs/ontology/eisv-proprioception-contract.md), a
  reading of its own state. The recommendation is kept in the record and is
  advisory by default (`observe`), with opt-in hold enforcement.
- **Dialectic review** records thesis, challenge, and resolution on the work.
  When a model endpoint or orchestrator is configured, **`consult`** queries an
  independent model.

Storage uses PostgreSQL (with Apache AGE for supersession graph edges and
pgvector for embeddings) and Redis, with no required external model API.
Identity, authorization, archive, and coordination boundaries are enforced by
the server.

Empirical evaluations, operational measurements, and scope live in
[Evidence and limits](docs/EVIDENCE_AND_LIMITS.md) and the
[Reviewer Guide](docs/REVIEWER_GUIDE.md).

## Start here

| Goal | Guide |
|---|---|
| Try it | [Install](#install) → [two-process walkthrough](docs/guides/AGENT_SESSION_WALKTHROUGH.md) |
| Connect an agent or application | [MCP integration](docs/integration/MCP_CLIENTS.md) · [Python SDK](agents/sdk/README.md) |
| Operate a deployment | [Operator manual](docs/manual/README.md) |
| Understand the product and architecture | [Product definition](docs/PRODUCT_DEFINITION.md) · [Architecture](docs/UNIFIED_ARCHITECTURE.md) |
| Research behind it | [Evidence and limits](docs/EVIDENCE_AND_LIMITS.md) · [Paper](https://doi.org/10.5281/zenodo.19647159) · [Public dataset](https://huggingface.co/datasets/hikewa/unitares-eisv-trajectories) |
| Upstream bug report that led to a tensor-slicing fix | [Tenstorrent bug report](https://github.com/tenstorrent/tt-metal/issues/57988) · [Merged fix and regression tests](https://github.com/tenstorrent/tt-metal/pull/64384) |
| Upstream patch for reusing an Antigravity login on macOS | [Merged Hermes plugin patch](https://github.com/soyelmismo/hermes-antigravity-subscription/pull/13) |
| Contribute | [Contributing](.github/CONTRIBUTING.md) · [Development guide](AGENTS.md) |
| Upstream issues and PRs from the `cirwel` account marked `Provenance: UNITARES` | [Issues](https://github.com/search?q=is%3Apublic+author%3Acirwel+-user%3Acirwel+%22Provenance%3A+UNITARES%22+in%3Abody&type=issues) · [Pull requests](https://github.com/search?q=is%3Apublic+author%3Acirwel+-user%3Acirwel+%22Provenance%3A+UNITARES%22+in%3Abody&type=pullrequests) |
| Everything else | [Documentation index](docs/README.md) |

## Citation and license

Kenny Wang ([ORCID 0009-0006-7544-2374](https://orcid.org/0009-0006-7544-2374)),
CIRWEL Systems. See [`CITATION.cff`](CITATION.cff) for the versioned citation.

```bibtex
@misc{wang2026unitares,
  author = {Wang, Kenny},
  title  = {{UNITARES}: Information-Theoretic Governance of Heterogeneous Agent Fleets},
  year   = {2026},
  doi    = {10.5281/zenodo.19647159}
}
```

Apache License 2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
