# Connecting a client

There is one server. MCP clients reach it at `/mcp/` (port `8767`); scripts and
hooks reach it at `/v1/tools/call`. Both reach the same tools and the same
record.

Three things sit around that server and are easy to mistake for separate
systems:

- **A plugin, host adapter or agent runtime** is a layer on top of a connection.
  It runs the lifecycle: it carries the session identity between calls, checks
  in, and forwards host events. "Automatic" is a property of the client host,
  never of MCP itself.
- **A tunnel or reverse proxy** only gives the same server a public address. It
  adds no tools and no lifecycle.
- **The gateway** is a second port in front of the same server with fewer tools.

Installing a plugin does not start a server. Start one first
([Installation](../manual/02-install.md)).

## Routes

### Ways to reach the server

On each of these the agent calls the tools itself, `start_session` included.
Nothing binds an identity or checks in for it.

| Route | Use it for | Set up |
|---|---|---|
| One-command install (stdio) | Any client that runs a local stdio server (Antigravity CLI, Claude Code, Codex, and others) | `uvx unitares` as the server command, or `agy mcp add unitares -- uvx unitares`, `claude mcp add unitares -- uvx unitares`, or `codex mcp add unitares -- uvx unitares`. The first agent starts the server and later ones join it ([Installation](../manual/02-install.md#on-your-own-machine)) |
| Direct MCP | Any Streamable HTTP MCP client, with a server already running | [Config below](#direct-mcp-configuration) |
| T3 Code | Agents in the same T3 environment or project | [Choose a command or URL, verify the connection and try a handoff](T3_CODE.md) |
| Stdio bridge | Clients without HTTP MCP, such as Claude Desktop, with a server already running | [`mcp-remote` config below](#direct-mcp-configuration) |
| REST | Scripts, CLIs, non-MCP clients | `POST /v1/tools/call` ([call shape](../manual/03-running-the-server.md#33-transports--three-ways-to-call-it)) |
| Hosted connector | Claude.ai, ChatGPT, Perplexity, Cursor's hosted agents over public HTTPS | [Remote and hosted connectors](REMOTE_CONNECTORS.md): tunnel or proxy, Host allowlist, Bearer or OAuth |
| Gateway (`:8768`) | Weak external clients that need a reduced tool surface | Optional; not started by Compose. It forwards to `:8767` and exposes six tools: `status`, `checkin`, `search`, `note`, `query`, `help`. It cannot start a session: for a write that needs an identity, pass a `client_session_id` from `start_session` on `:8767` |

### Layers that add the lifecycle

| Layer | Hosts | Brings its own MCP connection | Identity | Check-ins |
|---|---|---|---|---|
| [Governance plugin](https://github.com/cirwel/unitares-governance-plugin#install) | Claude Code, Codex | Yes. Skip `claude mcp add` and `codex mcp add`, and start the server by typing `uvx unitares` in a terminal | With hooks, the agent is prompted to call `start_session` and hooks carry its session id on later calls. They create the identity themselves only with `UNITARES_AUTO_ONBOARD=on` | With hooks, automatic at turn stop, labeled apart from a check-in the agent writes. Claude Code also checks in on edits |
| Governance plugin | Antigravity | No. Register the endpoint as a direct entry and install the hooks with the plugin's installer ([Antigravity](https://github.com/cirwel/unitares-governance-plugin#antigravity)) | As above | As above |
| [Portable skill package](https://github.com/cirwel/unitares-governance-plugin/blob/master/docs/chatgpt.md) | ChatGPT | No. It needs an app already registered in ChatGPT or a hosted connector | The agent calls `start_session`, following the skill ([`CODEX_START.md`](../guides/CODEX_START.md)) | The agent's own |
| Hermes plugin ([host adapter](https://github.com/cirwel/unitares-host-adapter)) | Hermes Agent | No. It registers hooks only; add the server as a normal Hermes MCP server if the agent should call tools itself | Adapter-owned | One per turn, adapter-owned |
| Governance proxy (host adapter) | OpenAI-compatible clients with no hooks | No. It sits in front of the model server | One identity for every request through the proxy | Proxy-owned |
| [`unitares-sdk`](../../agents/sdk/README.md) `GovernanceAgent` | Your own long-running or scheduled agent | Yes | Runtime-owned | Runtime-owned |

In Claude Code and Codex, choose one connection. If you switch to the bundled
plugin connection, remove the entry created by the setup prompt with
`claude mcp remove unitares -s user` or `codex mcp remove unitares`.
Antigravity and Hermes need the layer and a direct entry together.

With both in Claude Code, the result depends on where your entry points
([Claude Code: scope precedence](https://code.claude.com/docs/en/mcp#scope-hierarchy-and-precedence)).
An entry with the same URL as the plugin's connection replaces it: Claude Code
connects once and tools keep your entry's name. An entry spelled differently
(`127.0.0.1` for `localhost`) or the `uvx unitares` command connects alongside
it, and every tool appears twice.

Claude Code loads edit hooks with the plugin. Codex requires
[installing and trusting user hooks](https://github.com/cirwel/unitares-governance-plugin/blob/master/CODEX_START.md#optional-codex-hooks)
separately for automatic leases. Antigravity uses its own hook installer.
These hooks request per-file edit leases on port `8788`. With the one-command install the
governance server handles edit leases on that port itself. A server deployment
runs the separate lease plane there. Any MCP client can use the advisory
[`file_claim` tool](../guides/AGENT_SESSION_WALKTHROUGH.md#check-for-concurrent-work)
through the ordinary server connection.

For Hermes, install the reviewed `unitares` plugin from the Hermes plugin
catalog with `hermes plugins install unitares`
(`hermes plugins install cirwel/unitares-host-adapter` installs the unreleased
repository version instead). At install it asks for `UNITARES_MCP_URL`, your
server's endpoint (for example `http://localhost:8767/mcp/`). With it unset, the
plugin logs a warning and sends nothing.

On every route:

- Hooks and adapters see only the events their host exposes; a route with no
  hooks forwards none. Codex gives a strong explicit start and sparse check-ins
  at meaningful boundaries; Claude Code exposes a denser hook stream. Core
  accepts both and does not require their event volumes to match.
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

Agents identify themselves through `start_session()`; no hardcoded agent-name
header is required.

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
