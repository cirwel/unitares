<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/unitares-lockup-dark.svg">
  <img src="docs/assets/unitares-lockup.svg" width="420" alt="UNITARES">
</picture>

### Accountability infrastructure for long-running AI agents.

**Shared memory, advisory edit leases, and structured review across agent runtimes.**
A self-hosted coordination and memory layer for Claude Code, Codex, and Hermes—
sessions link corrected findings forward, keep review conditions and test
outcomes attached, and coordinate file edits (with advisory per-file leases in
Claude Code and Codex).

[![Tests](https://github.com/cirwel/unitares/actions/workflows/tests.yml/badge.svg)](https://github.com/cirwel/unitares/actions/workflows/tests.yml)
[![Python](https://img.shields.io/badge/python-3.14+-5C544A?style=flat-square&labelColor=1A1612)](https://www.python.org/downloads/)
[![License](https://img.shields.io/badge/license-Apache_2.0-5C544A?style=flat-square&labelColor=1A1612)](LICENSE)
[![DOI](https://img.shields.io/badge/DOI-10.5281%2Fzenodo.19647159-7A1F1F?style=flat-square&labelColor=1A1612)](https://doi.org/10.5281/zenodo.19647159) [![Glama score](https://glama.ai/mcp/servers/cirwel/unitares/badges/score.svg)](https://glama.ai/mcp/servers/cirwel/unitares)

</div>

Run Claude Code, Codex, and Hermes on the same codebase and each tool only sees
its own conversation and client-private memory: parallel sessions edit the same
file at once, a later session chases a hypothesis another tool already ruled
out, and review conditions stay trapped inside chat transcripts the next runtime
never reads.

Git, scratchpads, and markdown notes carry code and static context, but they
cannot lease a file across concurrent terminals, link a superseded diagnosis
forward across tools, or keep cross-model review objections open across
restarts. UNITARES is the self-hosted, operator-owned record and lease layer
alongside them—any client speaking MCP or HTTP shares findings, reviews, and
test outcomes, with ready integrations for Claude Code, Codex, and Hermes Agent
(including advisory per-file edit leases for Claude Code and Codex) and a live
web dashboard.

**[Walk through a recorded incident →](https://cirwel.github.io/unitares/demo.html)** · [Read the evidence](docs/EVIDENCE_AND_LIMITS.md) · [Install](#install)

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/dashboard-preview-dark.png">
  <img src="docs/assets/dashboard-preview-light.png" alt="UNITARES operator dashboard showing active agents, check-ins, reviews, discoveries, and system health (synthetic example data)">
</picture>

*Operator dashboard (`http://localhost:8767/dashboard`), rendered from synthetic example data — [browse a recorded multi-agent incident without installing →](https://cirwel.github.io/unitares/demo.html).*

## What it provides

| Without a shared record | Mechanism in UNITARES |
|---|---|
| **Parallel sessions edit the same file** | **Advisory edit leases** — the coordination lease plane tracks claimed surfaces, and the companion plugin adds temporary per-file edit leases that cooperating Claude Code and Codex sessions check before editing. |
| **Another tool repeats a disproved diagnosis** | **Claims and evidence** — `store_finding` and `search_shared_memory` keep sourced findings outside any single context window; superseding an entry links the older claim forward to its replacement (e.g. "flaky retry test" → "clock-skew bug"). |
| **Cross-model review caveats vanish across restarts** | **Governed review** and **Outcome grounding** — `request_review` and `record_result` keep reviewer objections, open conditions, and recorded test, build, or task outcomes attached and queryable across sessions. |
| **A handoff starts cold** | **Identity and lineage** and **Reconstruction** — writes bind to the process that made them, successors can declare explicit lineage, and new sessions can search or export prior findings, open conditions, and outcomes (searching requires no identity). |

For captured MCP requests and responses end to end, see the [two-process walkthrough](docs/guides/AGENT_SESSION_WALKTHROUGH.md).

## Install

### Try in one process (no Docker, PostgreSQL, or Redis)

Requires Python 3.14+. Run `pip install . && unitares-trial` (or `python src/mcp_server_std.py --trial`) for a zero-dependency SQLite [trial server](src/trial_mcp.py) (`~/.local/share/unitares/trial.sqlite3`, `--db PATH` overrides; `unitares-trial export-bundle <dir>` exports findings as a portable `unitares.shared-memory.bundle`).

### Run the full stack

**Docker Compose** (Git, `curl`, and Docker Compose) starts the latest published release—server, PostgreSQL with AGE and pgvector, Redis, and the coordination plane:

```bash
v=$(curl -fsSL https://raw.githubusercontent.com/cirwel/unitares/master/PUBLISHED_VERSION) && git clone --branch "v$v" --depth 1 https://github.com/cirwel/unitares.git && cd unitares && docker compose up -d --wait
```

Point MCP clients at `http://localhost:8767/mcp/` and open the dashboard at `http://localhost:8767/dashboard` ([Docker quickstart](docs/manual/02-install.md#21-docker-quickstart)).

- **Other install options:** [macOS Apple Silicon Homebrew preview](https://github.com/cirwel/homebrew-unitares#install) ([first-time setup](https://github.com/cirwel/homebrew-unitares#first-time-setup) · [upgrades](https://github.com/cirwel/homebrew-unitares#upgrades-and-recovery)) · [installation choices](docs/install/CHOOSING_INSTALLATION.md) (Docker and Homebrew keep separate data) · [`docker-compose.full.yml`](docs/manual/02-install.md#24-quickstart-defaults-and-a-full-setup) · [core profile](docs/manual/02-install.md#a-smaller-stack-the-core-profile) · custom `.env` ports (`GOVERNANCE_HOST_PORT`, `LEASE_PLANE_HOST_PORT` — clone first before `docker compose up`) · switching checkouts (`docker compose down` without `-v`, or [managed launcher](docs/manual/02-install.md#managed-checkout-alternative) `scripts/install/launch.sh`) · `./scripts/unitares update` ([updating](docs/manual/02-install.md#updating)).

### Connect your agents

See [Integrating agents](docs/manual/04-integrating-agents.md) and the agent-facing [lifecycle skill](skills/governance-lifecycle/SKILL.md):

- **Claude Code, Codex, and ChatGPT:** [`unitares-governance-plugin`](https://github.com/cirwel/unitares-governance-plugin) wires MCP, skills, lifecycle hooks, and per-file edit leases for Claude Code and Codex, and builds a hook-free portable skill package for [ChatGPT](https://github.com/cirwel/unitares-governance-plugin/blob/master/docs/chatgpt.md).
- **Hermes Agent and OpenAI-compatible clients:** [`unitares-host-adapter`](https://github.com/cirwel/unitares-host-adapter).
- **Other MCP clients, hosted connectors, and Python agents:** [Streamable HTTP MCP](docs/integration/MCP_CLIENTS.md) (`npx mcp-remote` for stdio-only clients; Bearer or OAuth on a dedicated listener for hosted connectors such as Claude.ai and ChatGPT), the [Python SDK](agents/sdk/README.md) (`pip install unitares-sdk`), or [`unitares-resident`](https://github.com/cirwel/unitares-resident).
- **Optional server-side models:** the core record runs without model APIs or keys. Run `./scripts/unitares model` to connect a local OpenAI-compatible server (Ollama, vLLM, LM Studio, or llama.cpp) for `consult` ([choose a model](docs/manual/02-install.md#choose-a-model-optional)), or enable the [agent orchestrator](docs/manual/02-install.md#24-quickstart-defaults-and-a-full-setup) for cross-family CLI review.

## Who it is for

Built for developers and teams running long-lived AI agents across sessions, repositories, and vendors. UNITARES is designed with agents as its users: they write to the record, and it gives its conclusions back to them. Operators deploy it on infrastructure they control and hold its authority. It works alongside Git, issue trackers, handoff notes, evals, and guardrails: each agent keeps its own loop and model, while UNITARES ties their identities, claims, reviews, and outcomes into one queryable record (see [scope and threat model](docs/SCOPE_AND_THREAT_MODEL.md)). The operator is whoever administers a deployment, one person or a team holding its operator credentials, so "single-operator" means one administrative root, not one user.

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
