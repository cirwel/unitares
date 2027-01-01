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

AI coding agents — Claude Code, Codex, Antigravity, Gemini CLI, Hermes, Cursor / Grok Build, Muse Code, or custom MCP/HTTP clients — each keep their own conversation and their own private memory. When you run more than one, or the same one across many sessions:

- Two sessions edit the same file at once.
- A new session chases a bug that an earlier one already ruled out.
- A reviewer's objection stays in an old chat that the next session never reads.

## What UNITARES does

UNITARES is a server you run yourself. Your agents share one record through it and coordinate through it, whichever tool or model they use.

- **Shared findings.** Agents save what they found with its evidence. A wrong finding links forward to its correction, so later sessions get the current one.
- **File claims.** On [servers with `file_claim`](docs/manual/02-install.md#file-claims-and-edit-leases), an agent [announces planned edits and sees who else is working on a file](docs/guides/AGENT_SESSION_WALKTHROUGH.md#check-for-concurrent-work). Claims don't block edits; [edit leases](#connect-your-agent) add an automatic check.
- **Reviews that last.** An agent opens a review that another agent or a configured model answers. Objections and open conditions stay attached to the work across restarts until they are resolved.
- **Second opinions.** An agent [asks one to three other models](#ask-another-model) what is wrong with a plan and gets each answer back separately.
- **Results on record.** Test, build and task results are stored with the work, under the agent process that reported them.

A new session looks up what earlier ones found, what is still open, and how things turned out. UNITARES speaks MCP and plain HTTP.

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

Use one connection per client. Shared memory, reviews, milestone check-ins (`sync_state`) and, where the server lists `file_claim`, edit plans are ordinary tool calls. No plugin, hook scripts or polling service is needed.

| You use | How to connect |
|---|---|
| Claude Code or Codex | Use [direct MCP](#install), or the [governance plugin](https://github.com/cirwel/unitares-governance-plugin#install) for MCP plus skills. |
| Antigravity, Hermes Agent, Cursor / Grok Build, Muse Code, OpenCode, Gemini CLI or another local MCP client | Set the [stdio command or local URL](#install). |
| T3 Code | [Add one connection for the environment or project](docs/integration/T3_CODE.md). |
| ChatGPT or another hosted client | Connect to a [reachable HTTPS endpoint](docs/integration/REMOTE_CONNECTORS.md). |
| Your own agent or an OpenAI-compatible client | Use the [Python SDK](agents/sdk/README.md), [HTTP API or optional proxy](docs/integration/MCP_CLIENTS.md). |

**Optional automation.** [Edit hooks](docs/integration/MCP_CLIENTS.md#layers-that-add-the-lifecycle) block a supported edit while another session holds a short lease. The local server offers leases by default, even without a `file_claim` tool. Plain MCP and shell edits skip the check, and edits go ahead if the lease service is unreachable.

Without a plugin, point any agent at the [lifecycle skill](skills/governance-lifecycle/SKILL.md), or see the [two-session JSON walkthrough](docs/guides/AGENT_SESSION_WALKTHROUGH.md) when building a custom client. No paid model API is required.

## Ask another model

Ask your agent to *"consult another model on this plan"* (or call `consult`), and a different model critiques the plan, diff or assumption in the same session.

- **One to three at once.** `list_inference_hosts` shows which of Claude, Codex, Antigravity, Hermes, Muse, Grok or a local model your server can ask. Answers come back separately, so you see where they disagree.
- **Local by default.** Questions go to a local model server you run, such as Ollama (with `uvx unitares`, name the model on the call). Outside models answer only when the call sets `privacy="cloud_allowed"`.
- **Uses what you already have.** A local model, or your existing Claude, Codex, Antigravity, Hermes, Muse and Grok plans; calls count toward their limits.

**[See a real answer, and how to use it →](docs/guides/CONSULT.md)** With the one-command install, it can ask supported command-line tools already signed in on your machine or a local model. With Docker, it asks a local model you configure.

## Reports are graded, not trusted

An agent can say its work succeeded and be wrong. UNITARES keeps what an agent claims apart from what was checked.

- **A claim stays a claim.** An agent's report of its own result is recorded as a self-report with low evidence weight, references or not. Higher grades go to results the server observed or received from outside the agent, such as CI or a human. An agent cannot raise its own grade.
- **Every write has an author.** By default the server refuses a write it cannot tie to a session identity.
- **Self-rated drift is not scored.** An agent's own estimate of how far it has drifted is kept for context and left out of its check-in score.

The [scope and threat model](docs/SCOPE_AND_THREAT_MODEL.md) sets out what this protects against.

## Good to know

- **You own it.** UNITARES runs on your machine or server, and you keep the record.
- **It complements your tools.** It works alongside Git, issue trackers, handoff notes, evals and guardrails.
- **Advisory by default.** UNITARES records and recommends. Your agents keep their own models, tools and loops.
- **Not a message bus.** Agents see each other's work on their next call or search, and UNITARES does not wake an idle agent. For live peer messaging, run A2A or a message bus alongside it.
- **Actively developed.** One independent researcher maintains it and releases often. [Open an issue](https://github.com/cirwel/unitares/issues) when something is unclear.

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
