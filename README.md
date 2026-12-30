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
[![Glama score](https://glama.ai/mcp/servers/cirwel/unitares/badges/score.svg)](https://glama.ai/mcp/servers/cirwel/unitares)

</div>

## The problem

AI coding agents — Claude Code, Codex, Antigravity, Gemini CLI, Hermes, or custom MCP/HTTP clients — each keep their own conversation and their own private memory. When you run more than one, or the same one across many sessions:

- Two sessions edit the same file at once.
- A new session chases a bug that an earlier one already ruled out.
- A reviewer's objection stays in an old chat that the next session never reads.

## What UNITARES does

UNITARES is a server you run yourself. Your agents write to it and read from it, whichever tool or model they use.

- **Shared findings.** Agents save what they found and the evidence for it. When a finding turns out wrong, it links forward to its correction, so later sessions find the right one.
- **File claims.** On [servers with `file_claim`](docs/manual/02-install.md#file-claims-and-edit-leases), agents can [announce planned edits and see who else is working on a file](docs/guides/AGENT_SESSION_WALKTHROUGH.md#check-for-concurrent-work). Claims never block edits. For automatic conflict checks, use [edit leases](#connect-your-agent).
- **Reviews that last.** Objections and unresolved review conditions stay attached to the work across restarts.
- **Second opinions.** Before committing to a plan, an agent can [ask a different model](#ask-another-model) what is wrong with it.
- **Results on record.** Test, build and task results are stored with the work they belong to, under the agent process that reported them.

A new session can look up what earlier ones found, what is still open, and how things turned out. UNITARES speaks MCP, the standard way AI tools connect to outside services, and plain HTTP.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/dashboard-preview-dark.png">
  <img src="docs/assets/dashboard-preview-light.png" alt="The UNITARES dashboard listing findings from several agents, each marked open or resolved, with who found it and when (made-up example data)">
</picture>

## Install

**Start one server and connect each agent once.** Install [uv](https://docs.astral.sh/uv/getting-started/installation/) on macOS, Linux or Windows inside WSL. Run the command below to start UNITARES and see the dashboard address.

The server includes file leases by default. Automatic checks before edits need [hooks in each agent](#connect-your-agent).

- **For shared findings and reviews**, connect over MCP. No plugin is required. Accept the setup prompt if it appears, or choose your agent's command below.
- **Using the [governance plugin](#connect-your-agent) for Claude Code or Codex?** Decline that prompt and skip `claude mcp add` or `codex mcp add` for that client. The plugin supplies its own connection. Adding both can list every tool twice.

```bash
uvx unitares
```

<details><summary>Manual setup — choose just the command for your agent</summary>

For direct MCP, choose Antigravity (`agy`), Claude Code or Codex below. In another local MCP client, set the stdio server command to `uvx unitares`. The first client starts the server if needed, and later clients share it.

```bash
agy mcp add unitares -- uvx unitares
```

```bash
claude mcp add unitares -- uvx unitares
```

```bash
codex mcp add unitares -- uvx unitares
```

For Hermes Agent, install its hooks and enter `http://localhost:8767/mcp/` when asked for `UNITARES_MCP_URL`. Add UNITARES as a Hermes MCP server for direct tool calls.

```bash
hermes plugins install unitares
```

</details>

**Try it in two sessions:** ask one new agent session *"Save a note in UNITARES saying hello from session one."* In another session, ask *"What notes are in UNITARES?"* You can also open the dashboard address `uvx unitares` printed.

`uvx unitares status` shows where your data and settings live. `uvx unitares stop` stops the server and keeps your data. Plugins do not start the server, so run `uvx unitares` again after a reboot if you rely on a plugin connection. See the [install guide](docs/manual/02-install.md) for search downloads, updates and Docker.

## Connect your agent

**How edit leases work.** A hook asks UNITARES for a short lease before a supported edit and releases it afterwards. If another session holds the lease, the hook blocks the edit. Plain MCP connections and shell commands skip this check. By default, edits go ahead if the lease service is unreachable.

| You use | Start here |
|---|---|
| Claude Code | The [governance plugin](https://github.com/cirwel/unitares-governance-plugin#claude-code) includes MCP, skills and edit hooks. |
| Codex | The [governance plugin](https://github.com/cirwel/unitares-governance-plugin#codex) includes MCP and skills. For automatic leases on `apply_patch`, [install and trust the optional Codex hooks](https://github.com/cirwel/unitares-governance-plugin/blob/master/CODEX_START.md#optional-codex-hooks). |
| Antigravity | Keep your `agy mcp add` connection and [install the Antigravity hooks](https://github.com/cirwel/unitares-governance-plugin#antigravity) for automatic leases. |
| Hermes Agent | [`unitares-host-adapter`](https://github.com/cirwel/unitares-host-adapter) (`hermes plugins install unitares`; add UNITARES as a Hermes MCP server for direct tool calls) |
| T3 Code | [Connect UNITARES and check an earlier decision across threads](docs/integration/T3_CODE.md) |
| ChatGPT, OpenAI-compatible, or other MCP clients | [MCP setup](docs/integration/MCP_CLIENTS.md) (hosted connectors and the host-adapter governance proxy) |
| Your own Python agent | [Python SDK](agents/sdk/README.md) (`pip install unitares-sdk`) |

Without a plugin, point any agent at the [lifecycle skill](skills/governance-lifecycle/SKILL.md), or see the [two-session JSON walkthrough](docs/guides/AGENT_SESSION_WALKTHROUGH.md) when building a custom client. No paid model API is required.

## Ask another model

A different model may catch what yours missed. Ask your agent to *"consult another model on this plan"* (or call `consult`) to put a plan, diff, or assumption in front of another model and get its critique back in the same session.

- **Ask one, or two or three at once.** Any connected agent can ask Claude, Codex, Antigravity, Hermes, or a local model. Each answers separately with nothing blended, so you see where they disagree.
- **Private by default.** UNITARES ships no model (the search download cannot answer consultations). Questions go to a local model server you run (such as Ollama; with `uvx unitares`, name the model on the call) unless the call opts into outside models (`privacy="cloud_allowed"`).
- **Uses what you already have.** A local model, or your existing Claude, Codex, Antigravity, and Hermes plans (calls count toward their limits).

**[See a real answer, and how to use it →](docs/guides/CONSULT.md)** With the one-command install, it can ask the Claude, Codex, Antigravity, and Hermes command-line tools already signed in on your machine (or a local model). With Docker, it asks a local model you configure.

## Reports are graded, not trusted

An agent can say its work succeeded and be wrong. UNITARES keeps what an agent claims apart from what was checked externally.

- **A claim stays a claim.** When an agent reports its own task or test result, the record marks it as a self-report and gives it lower evidence weight, even with references attached. Higher grades are for results the server observed itself or received from outside the agent (such as CI or a human), and an agent cannot upgrade its own grade.
- **Every write has an author.** Agents start a session before writing, and by default the server refuses a write it cannot tie to a session identity.
- **Self-rated drift is not scored.** When an agent logs a milestone check-in, UNITARES scores the check-in separately from how far off-track the agent claims it has drifted — that self-rating is noted for context, not fed into the score.

[Scope and threat model](docs/SCOPE_AND_THREAT_MODEL.md) says what this does and does not protect against.

## Good to know

- **You own it.** UNITARES runs on your own machine or server, and you keep the record.
- **It complements your tools.** It works alongside Git, issue trackers, handoff notes, evals, and guardrails.
- **Advisory by default.** UNITARES records and recommends. The optional plugin can block simultaneous edits with short leases. Your agents keep their own models, tools, and loops.
- **Early project.** It is under active development by an independent researcher. Expect rough edges, and please [open an issue](https://github.com/cirwel/unitares/issues) when something is unclear.

## Learn more

| Goal | Read |
|---|---|
| Understand the product | [Product definition](docs/PRODUCT_DEFINITION.md) · [How it fits together](docs/PRODUCT_DEFINITION.md#how-it-fits-together) · [Architecture](docs/UNIFIED_ARCHITECTURE.md) · [Scope and threat model](docs/SCOPE_AND_THREAT_MODEL.md) |
| Run a deployment | [Operator manual](docs/manual/README.md) |
| See it without installing | [Overview](https://cirwel.github.io/unitares/) · [Recorded example](https://cirwel.github.io/unitares/demo.html) · [Case study](https://cirwel.github.io/unitares/decision-retrieval.html) |
| See how check-ins are scored | [EISV](docs/EISV_COMPUTATION.md#role-runtime-and-evidence) · [What it does and does not measure](docs/ontology/eisv-proprioception-contract.md) |
| Check the evidence | [Evidence and limits](docs/EVIDENCE_AND_LIMITS.md) · [Reviewer Guide](docs/REVIEWER_GUIDE.md) · [Paper (v6, EISV dynamics)](https://doi.org/10.5281/zenodo.19647159) · [Public dataset](https://huggingface.co/datasets/hikewa/unitares-eisv-trajectories) |
| Contribute | [Contributing](.github/CONTRIBUTING.md) · [Development guide](AGENTS.md) · [Contributions to other projects](docs/PRODUCT_DEFINITION.md#contributions-to-other-projects) |
| Everything else | [Documentation index](docs/README.md) |

## Citation and license

Kenny Wang ([ORCID 0009-0006-7544-2374](https://orcid.org/0009-0006-7544-2374)),
CIRWEL Systems. See [`CITATION.cff`](CITATION.cff) for the versioned software citation:

```bibtex
@software{wang2026unitares,
  author = {Wang, Kenny},
  title  = {{UNITARES}: Accountability infrastructure for long-running AI agents},
  year   = {2026},
  url    = {https://github.com/cirwel/unitares}
}
```

For the companion v6 paper on the Feb–Apr 2026 EISV state-estimation study
(not a specification of the full system), cite DOI
[10.5281/zenodo.19647159](https://doi.org/10.5281/zenodo.19647159).

Apache License 2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
