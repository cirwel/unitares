# UNITARES

One shared record for the AI coding agents on your machine: what each one found, what is still open, and which files are taken. It runs on your own computer, and you keep the data.

You need [uv](https://docs.astral.sh/uv/getting-started/installation/), on macOS or Linux (on Windows, inside WSL).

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

Hermes Agent (lifecycle plugin via [`unitares-host-adapter`](https://github.com/cirwel/unitares-host-adapter)):

```bash
hermes plugins install cirwel/unitares-host-adapter
```

The first agent starts the server and later ones share it, so what one agent saves, the next can find. Typed in a terminal, `uvx unitares` also prints the address of the dashboard. `uvx unitares status` shows where your data and settings are, and `uvx unitares stop` stops the server and keeps your data.

**Try two agents.** On a server that lists `file_claim`, ask one to use `file_claim` to announce a planned edit and give its reason. Ask the other to list active claims across checkouts before editing. Release the claim when done. The dashboard shows counts under Activity by default. Operators can see paths, holders and reasons.

Any connected MCP client can do this without a plugin. File claims are advisory. The optional plugin adds short edit leases that can block simultaneous writes in supported tools.

- [Two-session example](https://github.com/cirwel/unitares/blob/master/docs/guides/AGENT_SESSION_WALKTHROUGH.md#check-for-concurrent-work)
- [Documentation and source](https://github.com/cirwel/unitares)
- [Plugin for supported coding hosts](https://github.com/cirwel/unitares-governance-plugin)
- [What is and is not shown to work](https://github.com/cirwel/unitares/blob/master/docs/EVIDENCE_AND_LIMITS.md)

An early project by an independent researcher, under the Apache License 2.0.

<!-- mcp-name: io.github.cirwel/unitares -->
