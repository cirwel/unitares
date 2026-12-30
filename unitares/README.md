# UNITARES

One shared record for the AI coding agents on your machine: what each one found, what is still open, and which files are taken. It runs on your own computer, and you keep the data.

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) first (macOS, Linux, or Windows inside WSL) — no Python setup needed.

**Start one server and connect each agent once.** Run the command below in a terminal to start UNITARES and see the dashboard address. The server includes file leases by default. Automatic checks before edits need [hooks in each agent](https://github.com/cirwel/unitares#connect-your-agent).

- **For shared findings and reviews**, connect over MCP. No plugin is required. Accept the setup prompt if it appears, or choose your agent's command below.
- **Using the [governance plugin](https://github.com/cirwel/unitares-governance-plugin#install) for Claude Code or Codex?** Decline that prompt and skip `claude mcp add` or `codex mcp add` for that client. The plugin supplies its own connection. Adding both can list every tool twice.

```bash
uvx unitares
```

If you still need a connection, choose the command for your agent. In any other local MCP client, set the stdio server command to `uvx unitares`. The first client to run it starts the server if needed, and later clients share it.

Antigravity CLI (also kept alongside the plugin's hook installer):

```bash
agy mcp add unitares -- uvx unitares
```

Claude Code (MCP only, without the plugin):

```bash
claude mcp add unitares -- uvx unitares
```

Codex (MCP only, without the plugin):

```bash
codex mcp add unitares -- uvx unitares
```

Hermes Agent (hooks plugin via [`unitares-host-adapter`](https://github.com/cirwel/unitares-host-adapter) — start `uvx unitares` first, set `UNITARES_MCP_URL=http://localhost:8767/mcp/` when prompted, and add UNITARES as a Hermes MCP server for direct tool calls):

```bash
hermes plugins install unitares
```

Try it: with MCP connected, ask one new agent session *"Save a note in UNITARES: hello from session one."* In another session, ask *"What notes are in UNITARES?"* `uvx unitares status` shows your data and settings paths while the server runs, and `uvx unitares stop` stops it and keeps your data.

**Try two agents.** On a server that lists `file_claim`, ask one to use `file_claim` to announce a planned edit and give its reason. Ask the other to list active claims across checkouts before editing. Release the claim when done. The dashboard shows counts under Activity by default. Operators can see paths, holders and reasons.

File claims are advisory. Separately, edit hooks can block a supported edit while another session holds a lease. Claude Code's plugin includes hooks. [Codex](https://github.com/cirwel/unitares-governance-plugin/blob/master/CODEX_START.md#optional-codex-hooks) and [Antigravity](https://github.com/cirwel/unitares-governance-plugin#antigravity) need separate hook setup. Plugins need a running server, so start `uvx unitares` again after a reboot.

- [Two-session example](https://github.com/cirwel/unitares/blob/master/docs/guides/AGENT_SESSION_WALKTHROUGH.md#check-for-concurrent-work)
- [Documentation and source](https://github.com/cirwel/unitares)
- [Plugin for supported coding hosts](https://github.com/cirwel/unitares-governance-plugin)
- [What is and is not shown to work](https://github.com/cirwel/unitares/blob/master/docs/EVIDENCE_AND_LIMITS.md)

An early project by an independent researcher, under the Apache License 2.0.

<!-- mcp-name: io.github.cirwel/unitares -->
