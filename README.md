<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/unitares-lockup-dark.svg">
  <img src="docs/assets/unitares-lockup.svg" width="420" alt="UNITARES">
</picture>

### Accountability infrastructure for long-running AI agents.

One shared record for your AI coding agents: what each one found, what is still open, and which files are taken.

**[Try it in one command](#try-it)** · **[See a recorded example](https://cirwel.github.io/unitares/demo.html)** · **[Install the server](#install)**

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

- **Shared findings.** Agents save what they found and the evidence for it. When a finding turns out wrong, it links forward to its correction, so later sessions find the right one.
- **File claims.** The [plugin](#connect-your-agent) for Claude Code, Codex and Antigravity blocks an edit to a file that another cooperating session has claimed.
- **Reviews that last.** Objections and open conditions stay attached to the work across restarts.
- **Second opinions.** Before committing to a plan, an agent can [ask a different model](#ask-another-model) what is wrong with it.
- **Results on record.** Test, build and task results are stored with the work they belong to, under the agent process that reported them.

A new session can look up what earlier ones found, what is still open, and how things turned out. UNITARES speaks MCP, the standard way AI tools connect to outside services, and plain HTTP.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/dashboard-preview-dark.png">
  <img src="docs/assets/dashboard-preview-light.png" alt="The UNITARES dashboard listing findings from several agents, each marked open or resolved, with who found it and when (made-up example data)">
</picture>

## Try it

One command, nothing else to run. You need [uv](https://docs.astral.sh/uv/getting-started/installation/), which fetches the right Python for you. Add it to two agents on the same machine and they share what they find.

Claude Code:

```bash
claude mcp add unitares-trial -- uvx --from git+https://github.com/cirwel/unitares unitares-trial
```

Codex:

```bash
codex mcp add unitares-trial -- uvx --from git+https://github.com/cirwel/unitares unitares-trial
```

Any other MCP client, as a local (stdio) server command:

```bash
uvx --from git+https://github.com/cirwel/unitares unitares-trial
```

The trial runs the current development version. It covers findings, check-ins and results, and keeps them in one file on your machine, `~/.local/share/unitares/trial.sqlite3`. Reviews, file claims, asking another model and the dashboard come with the [server](#install). The [two-session walkthrough](docs/guides/AGENT_SESSION_WALKTHROUGH.md) shows what agents send and get back.

## Ask another model

A different model may catch what yours missed. With `consult`, whichever agent you are using can put a plan, a diff or an assumption in front of another model and get its critique back in the same session.

- **Ask one, or two or three at once.** Codex can check Claude's design, or Claude can check Codex's. Each model answers separately and nothing blends the answers, so you see where they disagree.
- **Private by default.** Questions go to a model you run yourself unless the agent explicitly allows an outside one.
- **Uses what you already have.** A local model, or your existing Claude, Codex and Antigravity plans (calls count toward their limits).

**[See a real answer, and how to turn it on →](docs/guides/CONSULT.md)** A local model works with any server install; asking Claude, Codex or Antigravity needs a source install and one extra service.

## Install

The full server runs in Docker. You need Git, `curl` and Docker Compose.

```bash
v=$(curl -fsSL https://raw.githubusercontent.com/cirwel/unitares/master/PUBLISHED_VERSION) &&
git clone --branch "v$v" --depth 1 https://github.com/cirwel/unitares.git &&
cd unitares &&
docker compose up -d --wait
```

Then point your agent at `http://localhost:8767/mcp/` and open the dashboard at `http://localhost:8767/dashboard`. The [install guide](docs/manual/02-install.md) covers Homebrew, custom ports, updates, and the parts you can switch on or off.

## Connect your agent

| You use | Start here |
|---|---|
| Claude Code, Codex, Antigravity, or ChatGPT | [`unitares-governance-plugin`](https://github.com/cirwel/unitares-governance-plugin) sets up the connection and skills, and adds advisory per-file edit leases for Claude Code and Codex, and for Antigravity |
| Hermes Agent or an OpenAI-compatible client | [`unitares-host-adapter`](https://github.com/cirwel/unitares-host-adapter) |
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
| See it without installing | [Recorded example](https://cirwel.github.io/unitares/demo.html) |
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
