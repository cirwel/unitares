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

**Connect once per client, without hooks.** Install [uv](https://docs.astral.sh/uv/getting-started/installation/) on macOS, Linux or Windows inside WSL. For local MCP, use command `uvx` with the single argument `unitares`. The first client starts the server on demand. Later clients share it. For a running local server, you can instead enter `http://localhost:8767/mcp/`.

Run the command below to start the server and see the dashboard address. [Check what your version supports](docs/manual/02-install.md#what-your-version-supports). If setup lists several clients by number, enter the numbers you want (for example, `1,3`), type `all`, or press Enter to skip. At a yes/no prompt, Enter accepts every client named. Answer `n` to skip. If your version has no prompt, use the manual commands below.

**Already using the governance plugin in Claude Code or Codex?** Leave that client unselected. Skip `claude mcp add` or `codex mcp add` for that client. The plugin supplies its own connection. Adding both can list every tool twice.

```bash
uvx unitares
```

<details><summary>Manual setup — run only the command for your client</summary>

```bash
agy mcp add unitares uvx unitares
```

```bash
claude mcp add unitares --scope user -- uvx unitares
```

```bash
codex mcp add unitares -- uvx unitares
```

```bash
hermes mcp add unitares --command uvx --args unitares
```

```bash
opencode mcp add --global unitares -- uvx unitares
```

</details>

**Try it in two sessions:** ask one new agent session *"Save a note in UNITARES saying hello from session one."* In another session, ask *"What notes are in UNITARES?"* You can also open the dashboard address `uvx unitares` printed.

`uvx unitares status` shows where your data and settings live. `uvx unitares stop` stops the server and keeps your data. Plugins do not start the server, so run `uvx unitares` again after a reboot if you rely on a plugin connection. See the [install guide](docs/manual/02-install.md) for search downloads, updates and Docker.

## Connect your agent

Use one connection per client. Shared memory, milestone check-ins (`sync_state`) and reviews work through tool calls. You can also share edit plans if the server lists `file_claim`. You don't need a lifecycle plugin, hook scripts or a separate polling service.

| You use | How to connect |
|---|---|
| Claude Code or Codex | Use [direct MCP](#install), or the [governance plugin](https://github.com/cirwel/unitares-governance-plugin#install) for MCP plus skills. |
| Antigravity, Hermes Agent, OpenCode, Gemini CLI or another local MCP client | Set the [stdio command or local URL](#install). |
| T3 Code | [Add one connection for the environment or project](docs/integration/T3_CODE.md). |
| ChatGPT or another hosted client | Connect to a [reachable HTTPS endpoint](docs/integration/REMOTE_CONNECTORS.md). |
| Your own agent or an OpenAI-compatible client | Use the [Python SDK](agents/sdk/README.md), [HTTP API or optional proxy](docs/integration/MCP_CLIENTS.md). |

**Optional automation.** [Edit hooks](docs/integration/MCP_CLIENTS.md#layers-that-add-the-lifecycle) can block a supported edit while another session holds a short lease. The local server offers leases by default, even when it has no `file_claim` tool. Plain MCP and shell edits skip the automatic check. By default, edits go ahead if the lease service is unreachable.

Without a plugin, point any agent at the [lifecycle skill](skills/governance-lifecycle/SKILL.md), or see the [two-session JSON walkthrough](docs/guides/AGENT_SESSION_WALKTHROUGH.md) when building a custom client. No paid model API is required.

## Ask another model

A different model may catch what yours missed. Ask your agent to *"consult another model on this plan"* (or call `consult`) to put a plan, diff, or assumption in front of another model and get its critique back in the same session.

- **Ask one, or two or three at once.** Use `list_inference_hosts` to see which of Claude, Codex, Antigravity, Hermes or a local model your server can ask. Each answers separately with nothing blended, so you see where they disagree.
- **Private by default.** UNITARES ships no model for consultations. On builds with semantic search, the search model only indexes and retrieves findings. Questions go to a local model server you run (such as Ollama; with `uvx unitares`, name the model on the call) unless the call opts into outside models (`privacy="cloud_allowed"`).
- **Uses what you already have.** A local model, or your existing Claude, Codex, Antigravity, and Hermes plans (calls count toward their limits).

**[See a real answer, and how to use it →](docs/guides/CONSULT.md)** With the one-command install, it can ask supported command-line tools already signed in on your machine or a local model. With Docker, it asks a local model you configure.

## Reports are graded, not trusted

An agent can say its work succeeded and be wrong. UNITARES keeps what an agent claims apart from what was checked externally.

- **A claim stays a claim.** When an agent reports its own task or test result, the record marks it as a self-report and gives it lower evidence weight, even with references attached. Higher grades are for results the server observed itself or received from outside the agent (such as CI or a human), and an agent cannot upgrade its own grade.
- **Every write has an author.** Agents start a session before writing, and by default the server refuses a write it cannot tie to a session identity.
- **Self-rated drift is not scored.** When an agent logs a milestone check-in, UNITARES scores the check-in separately from how far off-track the agent claims it has drifted — that self-rating is noted for context, not fed into the score.

[Scope and threat model](docs/SCOPE_AND_THREAT_MODEL.md) says what this does and does not protect against.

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
