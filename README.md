<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/unitares-lockup-dark.svg">
  <img src="docs/assets/unitares-lockup.svg" width="420" alt="UNITARES">
</picture>

### Accountability infrastructure for long-running AI agents.

**A shared record, advisory edit leases, and lasting review notes for your AI coding agents, so each session can see what the others found and are working on.**

[![Tests](https://github.com/cirwel/unitares/actions/workflows/tests.yml/badge.svg)](https://github.com/cirwel/unitares/actions/workflows/tests.yml)
[![Python](https://img.shields.io/badge/python-3.14+-5C544A?style=flat-square&labelColor=1A1612)](https://www.python.org/downloads/)
[![License](https://img.shields.io/badge/license-Apache_2.0-5C544A?style=flat-square&labelColor=1A1612)](LICENSE)
[![DOI](https://img.shields.io/badge/DOI-10.5281%2Fzenodo.19647159-7A1F1F?style=flat-square&labelColor=1A1612)](https://doi.org/10.5281/zenodo.19647159) [![Glama score](https://glama.ai/mcp/servers/cirwel/unitares/badges/score.svg)](https://glama.ai/mcp/servers/cirwel/unitares)

</div>

## The problem

AI coding agents such as Claude Code, Codex, Gemini CLI, and Hermes each keep their own conversation and their own private memory. When you run more than one, or the same one across many sessions:

- Two sessions edit the same file at once.
- A new session chases a bug that an earlier one already ruled out.
- A reviewer's objection stays in an old chat that the next session never reads.

## What UNITARES does

UNITARES is a server you run yourself. Your agents write to it and read from it, whichever tool or model they use.

- **Claims and evidence.** Agents save what they found and the evidence for it. When a finding turns out wrong, it links forward to its correction, so later sessions find the right one.
- **Edit leases.** Before editing a file, a cooperating agent can check whether another session has claimed it.
- **Governed review.** Objections and open conditions stay attached to the work across restarts.
- **Outcome grounding.** Test, build, and task results are recorded against the work they belong to.
- **Identity and lineage.** Each write is tied to the agent process that made it, and a successor can say whose work it continues.
- **Reconstruction.** A new session can look up what earlier sessions found, what is still open, and how things turned out.

It speaks MCP, the standard way AI tools connect to outside services, and plain HTTP.

**[See it in a recorded example →](https://cirwel.github.io/unitares/demo.html)** (no install needed)

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/dashboard-preview-dark.png">
  <img src="docs/assets/dashboard-preview-light.png" alt="UNITARES dashboard showing active agents, check-ins, reviews, findings, and system health (synthetic example data)">
</picture>

## Install

**Try it.** One command, nothing else to run. With [uv](https://docs.astral.sh/uv/getting-started/installation/) installed (it fetches the right Python for you), add it to your agent:

- Claude Code: `claude mcp add unitares-trial -- uvx --from git+https://github.com/cirwel/unitares unitares-trial`
- Codex: `codex mcp add unitares-trial -- uvx --from git+https://github.com/cirwel/unitares unitares-trial`
- Any other MCP client: use `uvx --from git+https://github.com/cirwel/unitares unitares-trial` as a local (stdio) server command.

This runs the current development version and keeps its data in one file, `~/.local/share/unitares/trial.sqlite3` (`--db PATH` changes it). It covers findings, check-ins and outcomes; reviews, edit leases and the dashboard come with the install below. The [two-session walkthrough](docs/guides/AGENT_SESSION_WALKTHROUGH.md) shows what agents send and get back.

**Install it.** The server, with Docker (needs Git, `curl`, and Docker Compose):

```bash
v=$(curl -fsSL https://raw.githubusercontent.com/cirwel/unitares/master/PUBLISHED_VERSION) && git clone --branch "v$v" --depth 1 https://github.com/cirwel/unitares.git && cd unitares && docker compose up -d --wait
```

Then point your agent at `http://localhost:8767/mcp/` and open the dashboard at `http://localhost:8767/dashboard`. Homebrew, custom ports, updates, and the parts you can switch on or off are in the [install guide](docs/manual/02-install.md).

To switch to another checkout later, run `docker compose down` without `-v` so your data stays, or use the [managed launcher](docs/manual/02-install.md#managed-checkout-alternative), `scripts/install/launch.sh`.

## Connect your agent

| You use | Start here |
|---|---|
| Claude Code, Codex, or ChatGPT | [`unitares-governance-plugin`](https://github.com/cirwel/unitares-governance-plugin) sets up the connection and skills, and adds advisory per-file edit leases for Claude Code and Codex |
| Hermes Agent or an OpenAI-compatible client | [`unitares-host-adapter`](https://github.com/cirwel/unitares-host-adapter) |
| Any other MCP client | [MCP setup](docs/integration/MCP_CLIENTS.md) |
| Your own Python agent | [Python SDK](agents/sdk/README.md) (`pip install unitares-sdk`) |

Agents can read the [lifecycle skill](skills/governance-lifecycle/SKILL.md) to learn how to use it. No paid model API is required.

## Good to know

- **You own it.** UNITARES runs on your machine or server and keeps an operator-owned record. The operator is whoever administers a deployment, one person or a team holding its operator credentials, so "single-operator" means one administrative root, not one user.
- **It complements your tools.** It works alongside Git, issue trackers, handoff notes, evals, and guardrails.
- **Advisory by default.** UNITARES records and recommends. Your agents keep their own models, tools, and loops.
- **Early project.** It is under active development by an independent researcher. Expect rough edges, and please [open an issue](https://github.com/cirwel/unitares/issues) when something is unclear.

## How it fits together

UNITARES is self-hosted. Its single-operator federation kernel connects independent runtimes to one operator-controlled server over MCP or HTTP, where they share a durable record while keeping their own models, tools, and loops. They interoperate with each other over their own transports or A2A; UNITARES is the record behind them, not the transport between them.

The record holds claims and evidence, review, outcomes, and reconstruction for later sessions, each bound to the process that recorded it.

When an agent checks in at a milestone, an instrument called EISV summarizes its recent behavior and returns feedback and a policy recommendation, advisory by default with opt-in hold enforcement ([computation contract](docs/EISV_COMPUTATION.md#role-runtime-and-evidence)). The project calls this **Digital proprioception**: it gives an agent runtime [proprioception](docs/ontology/eisv-proprioception-contract.md), a reading of its own state. Storage is PostgreSQL and Redis.

## Learn more

| Goal | Read |
|---|---|
| Understand the product | [Product definition](docs/PRODUCT_DEFINITION.md) · [Architecture](docs/UNIFIED_ARCHITECTURE.md) · [Scope and threat model](docs/SCOPE_AND_THREAT_MODEL.md) |
| Run a deployment | [Operator manual](docs/manual/README.md) |
| See it without installing | [Recorded example](https://cirwel.github.io/unitares/demo.html) |
| Check the evidence | [Evidence and limits](docs/EVIDENCE_AND_LIMITS.md) · [Reviewer Guide](docs/REVIEWER_GUIDE.md) · [Paper](https://doi.org/10.5281/zenodo.19647159) · [Public dataset](https://huggingface.co/datasets/hikewa/unitares-eisv-trajectories) |
| Contribute | [Contributing](.github/CONTRIBUTING.md) · [Development guide](AGENTS.md) |
| Everything else | [Documentation index](docs/README.md) |

## Upstream contributions

Contributions to other projects:

- A [Tenstorrent bug report](https://github.com/tenstorrent/tt-metal/issues/57988) that led to a tensor-slicing [fix with regression tests](https://github.com/tenstorrent/tt-metal/pull/64384), now merged.
- A [merged Hermes plugin patch](https://github.com/soyelmismo/hermes-antigravity-subscription/pull/13) for reusing an Antigravity login on macOS.
- Everything filed from the `cirwel` account and marked `Provenance: UNITARES`: [issues](https://github.com/search?q=is%3Apublic+author%3Acirwel+-user%3Acirwel+%22Provenance%3A+UNITARES%22+in%3Abody&type=issues) · [pull requests](https://github.com/search?q=is%3Apublic+author%3Acirwel+-user%3Acirwel+%22Provenance%3A+UNITARES%22+in%3Abody&type=pullrequests).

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
