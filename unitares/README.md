# UNITARES

One shared record for the AI coding agents on your machine: what each one found, what is still open, and which files are taken. It runs on your own computer, and you keep the data.

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) first (macOS, Linux, or Windows inside WSL) — no Python setup needed.

Run `uvx unitares` in a terminal to start the server, print the dashboard address, and (on first run; later via `uvx unitares connect`) offer to connect Claude Code, Codex, Antigravity, or OpenCode. Planning to use the [governance plugin](https://github.com/cirwel/unitares-governance-plugin) for Claude Code or Codex? Decline that prompt (or remove an existing entry with `claude mcp remove unitares -s user` / `codex mcp remove unitares`) and skip `claude mcp add` / `codex mcp add` below, since the plugin connects them itself. (In any local stdio MCP client, `uvx unitares` also works as the server command, where the first agent starts the server and later ones share it.)

```bash
uvx unitares
```

Or connect one CLI by hand:

Antigravity CLI (also kept alongside the plugin's hook installer):

```bash
agy mcp add unitares -- uvx unitares
```

Claude Code (MCP only, without the plugin):

```bash
claude mcp add --scope user unitares -- uvx unitares
```

Codex (MCP only, without the plugin):

```bash
codex mcp add unitares -- uvx unitares
```

Hermes Agent (hooks plugin via [`unitares-host-adapter`](https://github.com/cirwel/unitares-host-adapter) — start `uvx unitares` first, set `UNITARES_MCP_URL=http://localhost:8767/mcp/` when prompted, and add UNITARES as a Hermes MCP server for direct tool calls):

```bash
hermes plugins install unitares
```

The first start downloads about 100 MB and creates the database, so run `uvx unitares` in a terminal before connecting an agent.

Try it: with MCP connected, ask one new agent session *"Save a note in UNITARES: hello from session one."* In another session, ask *"What notes are in UNITARES?"* `uvx unitares status` shows your data and settings paths while the server runs, and `uvx unitares stop` stops it and keeps your data.

**Try two agents.** On a server that lists `file_claim`, ask one to use `file_claim` to announce a planned edit and give its reason. Ask the other to list active claims across checkouts before editing. Release the claim when done. The dashboard shows counts under Activity by default. Operators can see paths, holders and reasons.

Any connected MCP client can do this without a plugin. File claims are advisory. The optional plugin adds short edit leases that can block simultaneous writes in supported tools.

- [Two-session example](https://github.com/cirwel/unitares/blob/master/docs/guides/AGENT_SESSION_WALKTHROUGH.md#check-for-concurrent-work)
- [Documentation and source](https://github.com/cirwel/unitares)
- [Plugin for supported coding hosts](https://github.com/cirwel/unitares-governance-plugin)
- [What is and is not shown to work](https://github.com/cirwel/unitares/blob/master/docs/EVIDENCE_AND_LIMITS.md)

An early project by an independent researcher, under the Apache License 2.0.

<!-- mcp-name: io.github.cirwel/unitares -->
