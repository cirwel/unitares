<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/unitares-lockup-dark.svg">
  <img src="docs/assets/unitares-lockup.svg" width="420" alt="UNITARES">
</picture>

### Accountability infrastructure for long-running AI agents.

One shared record for your AI coding agents: what each one found, what is still open, and which files are taken.

**[Install in one command](#install)** · **[Client compatibility](docs/integration/MCP_CLIENTS.md#routes)** · **[See a recorded example](https://cirwel.github.io/unitares/demo.html)** · **[Overview](https://cirwel.github.io/unitares/)**

[![Tests](https://github.com/cirwel/unitares/actions/workflows/tests.yml/badge.svg)](https://github.com/cirwel/unitares/actions/workflows/tests.yml)
[![Python](https://img.shields.io/badge/python-3.14+-5C544A?style=flat-square&labelColor=1A1612)](https://www.python.org/downloads/)
[![License](https://img.shields.io/badge/license-Apache_2.0-5C544A?style=flat-square&labelColor=1A1612)](LICENSE)
[![Glama score](https://glama.ai/mcp/servers/cirwel/unitares/badges/score.svg)](https://glama.ai/mcp/servers/cirwel/unitares)

</div>

## What UNITARES does

UNITARES is a self-hosted server that gives coding agents a shared record across sessions and clients over MCP and HTTP.

- **Shared findings.** Save findings with evidence and link outdated findings to their corrections.
- **File claims.** On [servers with `file_claim`](docs/manual/02-install.md#file-claims-and-edit-leases), announce planned edits and see who else has claimed a file.
- **Reviews that last.** Keep review objections and open conditions attached to the work across sessions.
- **Second opinions.** Ask configured models to critique a plan or diff and read their answers separately.
- **Results on record.** Attribute test, build, and task reports to the reporting session and track the evidence behind each report.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/dashboard-preview-dark.png">
  <img src="docs/assets/dashboard-preview-light.png" alt="The UNITARES dashboard listing findings from several agents, each marked open or resolved, with who found it and when (made-up example data)">
</picture>

## Install

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) on macOS, Linux, or WSL. Run the command below to start UNITARES and print the dashboard address. [Check what your version supports](docs/manual/02-install.md#what-your-version-supports).

**Already using the governance plugin in Claude Code or Codex?** Leave that client unselected and skip `claude mcp add` or `codex mcp add` for it. The [plugin](https://github.com/cirwel/unitares-governance-plugin#install) supplies the connection.

```bash
uvx unitares
```

If setup lists clients by number, select them with a list such as `1,3`, type `all`, or press Enter to skip. At a yes/no prompt, Enter accepts every client named. Answer `n` to skip.

To connect manually without hooks, set the MCP command to `uvx` with argument `unitares`, or connect to a running server at `http://localhost:8767/mcp/`.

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

OpenCode 2.6+

```bash
opencode mcp add --global unitares -- uvx unitares
```

</details>

**Try it in two sessions:** Ask one agent to save a finding in UNITARES, then ask a fresh session to look it up.

Use `uvx unitares status` to locate your data and settings, and `uvx unitares stop` to stop the server. See the [install guide](docs/manual/02-install.md) for updates, Docker, and plugin startup.

## Connect your agent

[Find your client and setup instructions](docs/integration/MCP_CLIENTS.md#routes). Custom agents can use the [Python SDK](agents/sdk/README.md) or follow the [MCP walkthrough](docs/guides/AGENT_SESSION_WALKTHROUGH.md). Core features work without a paid model API.

File claims announce intent. The local server offers leases by default, and you can enable [Edit hooks](docs/integration/MCP_CLIENTS.md#layers-that-add-the-lifecycle) to block supported edits while another session holds a lease and the lease service is reachable.

## Ask another model

Ask your agent to call `consult` for a second opinion. Run `list_inference_hosts` to check which providers are available. Calls default to local routing. Cloud hosts require `privacy="cloud_allowed"`.

The one-command install can use supported signed-in CLI tools or a local model. With Docker, it asks a local model you configure. [See setup and an example](docs/guides/CONSULT.md).

## How results are recorded

Writes require a session identity by default. The server records an agent’s own result as a self-report and tracks evidence from sources such as CI separately. UNITARES works alongside Git, issue trackers, handoff notes, and existing review tools. [Scope and threat model](docs/SCOPE_AND_THREAT_MODEL.md).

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

Use [CITATION.cff](CITATION.cff) to cite the software. See [LICENSE](LICENSE) and [NOTICE](NOTICE) for Apache 2.0 license terms.
