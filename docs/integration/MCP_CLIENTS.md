# Connecting a client

There is one server. MCP clients reach it at `/mcp/` (port `8767`); scripts and
hooks reach it at `/v1/tools/call`. Both reach the same tools and the same
record.

**Start with one direct connection.** No hooks, plugin or polling service
are needed for tool calls. Each fresh, unbound agent calls
`start_session(force_new=true)` once before its first write, keeps its own
`client_session_id` and passes it on later writes. It calls `sync_state` at a
meaningful milestone. Tool calls alone don't forward client events.

A plugin can supply skills and a connection. Optional hooks or a host adapter
can forward events. A tunnel or reverse proxy only gives the server a public
address. The optional gateway exposes a smaller set of tools.

## Routes

### Ways to reach the server

On each of these the agent calls the tools itself, `start_session` included.
Nothing binds an identity or checks in for it.

| Route | Use it for | Set up |
|---|---|---|
| One-command install (stdio) | Local MCP clients, including Claude Code, Codex, Gemini CLI, Antigravity, OpenCode, Hermes Agent, Cursor / Grok Build and Muse Code | Set command `uvx` and argument `unitares` ([CLI commands](../../README.md#install)). The first agent starts the server and later clients share it. |
| Direct MCP | Any Streamable HTTP MCP client, with a server already running | [Config below](#direct-mcp-configuration) |
| T3 Code | Agents in the same T3 environment or project | [Choose a command or URL, verify the connection and try a handoff](T3_CODE.md) |
| Stdio bridge | Clients without HTTP MCP, such as Claude Desktop, with a server already running | [`mcp-remote` config below](#direct-mcp-configuration) |
| REST | Scripts, CLIs, non-MCP clients | `POST /v1/tools/call` ([call shape](../manual/03-running-the-server.md#33-transports--three-ways-to-call-it)) |
| Hosted connector | Claude.ai, ChatGPT, Perplexity, Cursor's hosted agents over public HTTPS | [Remote and hosted connectors](REMOTE_CONNECTORS.md): tunnel or proxy, Host allowlist, Bearer or OAuth |
| Gateway (`:8768`) | Weak external clients that need a reduced tool surface | Optional; not started by Compose. It forwards to `:8767` and exposes six tools: `status`, `checkin`, `search`, `note`, `query`, `help`. It cannot start a session: for a write that needs an identity, pass a `client_session_id` from `start_session` on `:8767` |

### Plugins and skills

The [governance plugin](https://github.com/cirwel/unitares-governance-plugin#install)
bundles skills and a local MCP connection for Claude Code and Codex. Start
`uvx unitares` in a terminal first. Leave clients using the plugin unselected.
If a yes/no prompt includes a client you want to skip, answer `n`. Choose
other clients by number when offered or use the
[manual commands](../../README.md#install) for those clients.
Older versions may also load hooks. Check the installed version before
upgrading if you rely on automatic leases or session tracking.

For ChatGPT, the [portable skill package](https://github.com/cirwel/unitares-governance-plugin/blob/master/docs/chatgpt.md)
uses an existing app or hosted connector. Antigravity, Hermes, Cursor / Grok Build
and Muse Code can use direct MCP alone. In Hermes, `hermes mcp add unitares --command uvx --args unitares`
registers the tools without installing the lifecycle adapter. Cursor desktop
uses the local URL `http://localhost:8767/mcp/` when the server is already
running; T3 Code uses the same connection for Grok Build threads.

Use just one connection per client. If you switch to the bundled local
connection, remove only the entry created by the setup prompt with
`claude mcp remove unitares -s user` or `codex mcp remove unitares`.
Keep your own entry and disable the bundle if you need authentication
or a custom endpoint.

With both in Claude Code, the result depends on where your entry points
([Claude Code: scope precedence](https://code.claude.com/docs/en/mcp#scope-hierarchy-and-precedence)).
An entry with the same URL as the plugin's connection replaces it: Claude Code
connects once and tools keep your entry's name. An entry spelled differently
(`127.0.0.1` for `localhost`) or the `uvx unitares` command connects alongside
it, and every tool appears twice.

### Layers that add the lifecycle

Only opt in if you want automatic handling of host events. The
[client-specific instructions](https://github.com/cirwel/unitares-governance-plugin#install)
cover Claude Code, Codex and Antigravity. Keep the direct MCP connection
in Antigravity. A hook can carry a bound session's ID on supported calls,
request a lease before a covered edit and release it afterwards. A Stop
hook can report a host observation. That observation is separate from
the agent's own check-in.

The one-command server handles edit leases on port `8788`. A server deployment
runs the separate lease plane there. Any MCP client can use the advisory
[`file_claim` tool](../guides/AGENT_SESSION_WALKTHROUGH.md#check-for-concurrent-work)
when the server offers it. Claims do not block edits.

- **Hermes automatic turn reporting.** The [host adapter](https://github.com/cirwel/unitares-host-adapter)
  supplies hooks only. For that feature, run `hermes plugins install unitares`
  and set `UNITARES_MCP_URL` to the running server's endpoint. Without the
  URL the adapter logs a warning and sends nothing. Keep direct MCP for tools.
- **OpenAI-compatible clients.** The host adapter's governance proxy sits in
  front of the model server and shares an identity across requests.
- **Custom agents.** The [Python SDK](../../agents/sdk/README.md) offers
  `GovernanceAgent` for runtime-managed identity and check-ins.

On every route:

- Optional hooks and adapters see only the events their host exposes. Core
  accepts explicit tool calls regardless of how many host events arrive.
- The client decides what to do with a returned policy action outside
  UNITARES-governed writes.
- UNITARES Resident (early skeleton) is a sibling userland, not an elevated
  mode of Core. It must connect through MCP or the public SDK, hold an ordinary
  agent identity, and receive the same policy responses as external clients. No
  direct database, scoring, or private dispatcher path is part of it.

The transport-neutral capability seam is the versioned
[public interface contract](../INTERFACE_CONTRACT.md).

## Direct MCP configuration

Native `type: http` support:

```json
{
  "mcpServers": {
    "unitares": {
      "type": "http",
      "url": "http://localhost:8767/mcp/"
    }
  }
}
```

Without native HTTP support, bridge through stdio with `mcp-remote`:

```json
{
  "mcpServers": {
    "unitares": {
      "command": "npx",
      "args": ["mcp-remote", "http://localhost:8767/mcp/"]
    }
  }
}
```

No hardcoded agent-name header is required.

## Tool names and permission rules in Claude Code

Claude Code names a tool after the route that supplied it, so the same tool has
a different name on each route:

| Route | Tool name | Allow rule |
|---|---|---|
| Your own entry named `unitares` (one-command install or direct MCP) | `mcp__unitares__sync_state` | `mcp__unitares__*` |
| Governance plugin | `mcp__plugin_unitares-governance_unitares__sync_state` | `mcp__plugin_unitares-governance_unitares__*` |

A permission rule matches one name only. If you move from your own entry to the
plugin, rules written for the old name stop matching and Claude Code asks for
approval on every call. Add the plugin rule to `permissions.allow` in
`~/.claude/settings.json` and delete the old one.

Plugin versions through 0.4.96 named their server `unitares-governance`, so their
tools begin with `mcp__plugin_unitares-governance_unitares-governance__`. After
updating, change that prefix in your existing rules and keep each rule's scope.

A `*` rule approves every tool on the server in every project, including the
ones that write. For narrower access, name tools one at a time or put the rule
in one project's `.claude/settings.json`.

## Endpoints

| Endpoint | Transport | Use case |
|----------|-----------|----------|
| `/mcp/` | Streamable HTTP | MCP clients |
| `/v1/tools/call` | REST POST | CLI, scripts, non-MCP clients |
| `/dashboard` | HTTP | Web dashboard |
| `/health` | HTTP | Health checks |

Ports for every service: [`DEFINITIVE_PORTS.md`](../operations/DEFINITIVE_PORTS.md).

## Bind address and security

The server binds to `127.0.0.1` by default. For LAN or remote access:

- Set `UNITARES_BIND_ALL_INTERFACES=1` (or `UNITARES_MCP_HOST` to an explicit interface).
- Configure `UNITARES_MCP_ALLOWED_HOSTS` and `UNITARES_MCP_ALLOWED_ORIGINS` (comma-separated) to allowlist Host and Origin headers.
- Optional: `UNITARES_HTTP_CORS_EXTRA_ORIGINS`, `UNITARES_MCP_ALLOW_NULL_ORIGIN` (default on for `file://`).

[`scripts/ops/`](../../scripts/ops/) holds a LaunchAgent plist template, which
binds loopback until you change it
([§3.7](../manual/03-running-the-server.md#37-run-at-login-macos-launchagent)).
See [Remote and hosted connectors](REMOTE_CONNECTORS.md) for a public host, its
authentication and what to check when nothing can connect.

## After connecting

[Integrating agents](../manual/04-integrating-agents.md) owns what a client does
next: the default workflow (§4.1), the identity rule (§4.2), the primary tools
and their response shapes (§4.3), and handling a policy response (§4.4). The
identity model is in [`identity.md`](../ontology/identity.md).

See also: [User Manual](../manual/README.md), [Operator Runbook](../operations/OPERATOR_RUNBOOK.md), [Troubleshooting](../guides/TROUBLESHOOTING.md).
