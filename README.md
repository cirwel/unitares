<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/unitares-lockup-dark.svg">
  <img src="docs/assets/unitares-lockup.svg" width="420" alt="UNITARES">
</picture>

### Accountability infrastructure for long-running AI agents.

One shared record for your AI coding agents: what each one found, what is still open, and which files are taken.

**[Install in one command](#install)** · **[See a recorded example](https://cirwel.github.io/unitares/demo.html)** · **[Overview](https://cirwel.github.io/unitares/)**

[![Tests](https://github.com/cirwel/unitares/actions/workflows/tests.yml/badge.svg)](https://github.com/cirwel/unitares/actions/workflows/tests.yml)
[![Python](https://img.shields.io/badge/python-3.14+-5C544A?style=flat-square&labelColor=1A1612)](https://www.python.org/downloads/)
[![License](https://img.shields.io/badge/license-Apache_2.0-5C544A?style=flat-square&labelColor=1A1612)](LICENSE)
[![DOI](https://img.shields.io/badge/DOI-10.5281%2Fzenodo.19647159-7A1F1F?style=flat-square&labelColor=1A1612)](https://doi.org/10.5281/zenodo.19647159) [![Glama score](https://glama.ai/mcp/servers/cirwel/unitares/badges/score.svg)](https://glama.ai/mcp/servers/cirwel/unitares)

</div>

## The problem

AI coding agents — Claude Code, Codex, Antigravity, Gemini CLI, Hermes, or custom MCP/HTTP clients — each keep their own conversation and their own private memory. When you run more than one, or the same one across many sessions:

- Two sessions edit the same file at once.
- A new session chases a bug that an earlier one already ruled out.
- A reviewer's objection stays in an old chat that the next session never reads.

## What UNITARES does

UNITARES is a server you run yourself. Your agents write to it and read from it, whichever tool or model they use.

- **Shared findings.** Agents save what they found and the evidence for it. When a finding turns out wrong, it links forward to its correction, so later sessions find the right one.
- **File claims.** Any connected agent can announce planned edits and check who else is working on them. Claims are advisory. The optional [plugin](#connect-your-agent) also takes short edit leases that can block simultaneous writes in supported tools.
- **Reviews that last.** Objections and open conditions stay attached to the work across restarts.
- **Second opinions.** Before committing to a plan, an agent can [ask a different model](#ask-another-model) what is wrong with it.
- **Results on record.** Test, build and task results are stored with the work they belong to, under the agent process that reported them.

A new session can look up what earlier ones found, what is still open, and how things turned out. UNITARES speaks MCP, the standard way AI tools connect to outside services, and plain HTTP.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/dashboard-preview-dark.png">
  <img src="docs/assets/dashboard-preview-light.png" alt="The UNITARES dashboard listing findings from several agents, each marked open or resolved, with who found it and when (made-up example data)">
</picture>

## Reports are graded, not trusted

An agent can say its work succeeded and be wrong. UNITARES keeps what an agent says apart from what was checked.

- **A claim stays a claim.** When an agent reports its own result, the record says so and gives it little weight, even with references attached. The higher grades are for results the server observed itself, or that arrived from outside the agent. An agent cannot give itself one.
- **Writing takes an identity.** By default, the server refuses a write it cannot tie to a registered agent, so nothing goes on record without an author.
- **Self-rated drift is not scored.** An agent can report how far it thinks it has drifted. The number is noted, but it does not enter the agent's score.

[Scope and threat model](docs/SCOPE_AND_THREAT_MODEL.md) says what this does and does not protect against.

## Ask another model

A different model may catch what yours missed. With `consult`, whichever agent you are using can put a plan, a diff or an assumption in front of another model and get its critique back in the same session.

- **Ask one, or two or three at once.** Any connected agent can put a design in front of a different model, through Claude, Codex, Antigravity, or a local model. Each model answers separately and nothing blends the answers, so you see where they disagree.
- **Private by default.** Questions go to a model you run yourself unless the agent explicitly allows an outside one.
- **Uses what you already have.** A local model, or your existing Claude, Codex and Antigravity plans (calls count toward their limits).

**[See a real answer, and how to use it →](docs/guides/CONSULT.md)** With the one-command install, it can also ask the Claude, Codex and Antigravity command-line tools already signed in on your machine. With Docker, it asks a local model.

## Install

One command, on macOS or Linux (on Windows, inside WSL). You need [uv](https://docs.astral.sh/uv/getting-started/installation/), which fetches the right Python for you.

Any MCP client, as a local (stdio) server command:

```bash
uvx unitares
```

Or register it directly from a supported CLI:

Antigravity CLI:

```bash
agy mcp add unitares -- uvx unitares
```

Claude Code:

```bash
claude mcp add unitares -- uvx unitares
```

Codex:

```bash
codex mcp add unitares -- uvx unitares
```

Hermes Agent (lifecycle plugin):

```bash
hermes plugins install cirwel/unitares-host-adapter
```

The first agent starts the server and later ones share it, so what one agent saves, the next can find. Everything stays in one folder on your machine. The first start also downloads a small search model, about 91 MB, in the background ([how to turn it off](docs/manual/02-install.md)). Typed in a terminal, `uvx unitares` prints the address of the dashboard, `uvx unitares status` shows, while it runs, where your data and settings are, and `uvx unitares stop` stops the server and keeps your data. The [two-session walkthrough](docs/guides/AGENT_SESSION_WALKTHROUGH.md) shows what agents send and get back.

Using the [plugin](#connect-your-agent)? It connects Claude Code and Codex on its own, so skip `claude mcp add` and `codex mcp add`: adding both shows every tool twice. Antigravity pairs `agy mcp add` above with the plugin's hook installer; Hermes Agent uses `hermes plugins install cirwel/unitares-host-adapter` (plus optional direct MCP config in `~/.hermes/config.yaml`). Start the server by typing `uvx unitares` in a terminal instead, and again after the computer restarts.

The [install guide](docs/manual/02-install.md) covers settings, updates, and running it on a server that other machines connect to.

### Try coordination in two sessions

Connect any two MCP clients to the same server. No plugin is needed. Ask one agent to claim a file with `file_claim`, give its reason and wait. Ask the other to list active file claims across checkouts. It should see the file and reason. Release the claim and check again.

The dashboard's **Activity** tab shows counts by default. Operators can see paths, holders and reasons. See [matching work across checkouts](docs/guides/AGENT_SESSION_WALKTHROUGH.md#check-for-concurrent-work). If the tool is missing, check the [server version and setup](docs/manual/02-install.md#file-claims-and-edit-leases).

## Connect your agent

| You use | Start here |
|---|---|
| Claude Code, Codex, Antigravity, or ChatGPT | [`unitares-governance-plugin`](https://github.com/cirwel/unitares-governance-plugin) sets up the connection and skills, and adds per-edit leases for supported tools in Claude Code, Codex, and Antigravity |
| Hermes Agent or an OpenAI-compatible client | [`unitares-host-adapter`](https://github.com/cirwel/unitares-host-adapter) (`hermes plugins install cirwel/unitares-host-adapter`) |
| T3 Code | [Connect UNITARES and check an earlier decision across threads](docs/integration/T3_CODE.md) |
| Any other MCP client | [MCP setup](docs/integration/MCP_CLIENTS.md) |
| Your own Python agent | [Python SDK](agents/sdk/README.md) (`pip install unitares-sdk`) |

Agents can read the [lifecycle skill](skills/governance-lifecycle/SKILL.md) to learn how to use it. No paid model API is required.

## Good to know

- **You own it.** UNITARES runs on your own machine or server, and you keep the record.
- **It complements your tools.** It works alongside Git, issue trackers, handoff notes, evals, and guardrails.
- **Advisory by default.** UNITARES records and recommends. Your agents keep their own models, tools, and loops.
- **Early project.** It is under active development by an independent researcher. Expect rough edges, and please [open an issue](https://github.com/cirwel/unitares/issues) when something is unclear.

## Learn more

| Goal | Read |
|---|---|
| Understand the product | [Product definition](docs/PRODUCT_DEFINITION.md) · [How it fits together](docs/PRODUCT_DEFINITION.md#how-it-fits-together) · [Architecture](docs/UNIFIED_ARCHITECTURE.md) · [Scope and threat model](docs/SCOPE_AND_THREAT_MODEL.md) |
| Run a deployment | [Operator manual](docs/manual/README.md) |
| See it without installing | [Overview](https://cirwel.github.io/unitares/) · [Recorded example](https://cirwel.github.io/unitares/demo.html) · [Case study](https://cirwel.github.io/unitares/decision-retrieval.html) |
| See how check-ins are scored | [EISV](docs/EISV_COMPUTATION.md#role-runtime-and-evidence) · [What it does and does not measure](docs/ontology/eisv-proprioception-contract.md) |
| Check the evidence | [Evidence and limits](docs/EVIDENCE_AND_LIMITS.md) · [Reviewer Guide](docs/REVIEWER_GUIDE.md) · [Paper](https://doi.org/10.5281/zenodo.19647159) · [Public dataset](https://huggingface.co/datasets/hikewa/unitares-eisv-trajectories) |
| Contribute | [Contributing](.github/CONTRIBUTING.md) · [Development guide](AGENTS.md) · [Contributions to other projects](docs/PRODUCT_DEFINITION.md#contributions-to-other-projects) |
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
