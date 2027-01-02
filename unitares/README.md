# UNITARES

One shared record for the AI coding agents on your machine: what each one found, what is still open, and which files are taken. It runs on your own computer, and you keep the data.

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) first (macOS, Linux, or Windows inside WSL) — no Python setup needed.

**[Find your client](https://github.com/cirwel/unitares/blob/master/docs/integration/MCP_CLIENTS.md#routes)** and connect once, without hooks. For local MCP, use command `uvx` with the single argument `unitares`. The first client starts the server and later clients share it. For a running local server, enter `http://localhost:8767/mcp/`.

Run the command below to start the server and see the dashboard address. If setup lists several clients by number, enter the numbers you want (for example, `1,3`), type `all`, or press Enter to skip. At a yes/no prompt, Enter accepts every client named. Answer `n` to skip. If your version has no prompt, use the manual commands below.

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

Try it: with MCP connected, ask one new agent session *"Save a note in UNITARES: hello from session one."* In another session, ask *"What notes are in UNITARES?"* `uvx unitares status` shows your data and settings paths while the server runs, and `uvx unitares stop` stops it and keeps your data.

**Try two agents.** On a server that lists `file_claim`, ask one to use `file_claim` to announce a planned edit and give its reason. Ask the other to list active claims across checkouts before editing. Release the claim when done. The dashboard shows counts under Activity by default. Operators can see paths, holders and reasons.

File claims are advisory. The server offers edit leases by default, even on versions without `file_claim`. Automatic checks before edits require [optional client hooks](https://github.com/cirwel/unitares#connect-your-agent). The Claude Code and Codex plugins connect to an existing server, so start `uvx unitares` again after a reboot if you use their bundled connection.

- [Check what your version supports](https://github.com/cirwel/unitares/blob/master/docs/manual/02-install.md#what-your-version-supports)
- [Two-session example](https://github.com/cirwel/unitares/blob/master/docs/guides/AGENT_SESSION_WALKTHROUGH.md#check-for-concurrent-work)
- [Documentation and source](https://github.com/cirwel/unitares)
- [Plugin for supported coding hosts](https://github.com/cirwel/unitares-governance-plugin)
- [What is and is not shown to work](https://github.com/cirwel/unitares/blob/master/docs/EVIDENCE_AND_LIMITS.md)

An early project by an independent researcher, under the Apache License 2.0.

<!-- mcp-name: io.github.cirwel/unitares -->
