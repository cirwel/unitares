# Connecting a client

There is one server and one MCP endpoint: `http://localhost:8767/mcp/`. Every
route on this page ends there. The routes differ in who decides when to call
the tools.

- **MCP** makes the tools reachable. Any client that speaks Streamable HTTP MCP
  can connect; Claude is one client family, not a server-side assumption.
- **A plugin, host adapter or agent runtime** adds the lifecycle on top: it
  binds an identity when a process starts, checks in, and forwards host events.
  It reaches the server over the same MCP endpoint and the REST endpoint.

"Automatic" is therefore a property of the client host, never of MCP itself.

## Routes

Use one route per client. A client with both the plugin and a direct entry gets
every tool twice, under two names.

| Route | Use it for | Set up | Binds identity and checks in for you |
|---|---|---|---|
| Governance plugin | Claude Code, Codex, Antigravity | [`unitares-governance-plugin`](https://github.com/cirwel/unitares-governance-plugin): MCP connection, lifecycle hooks, skills, per-file edit leases ([Installation](../manual/02-install.md#on-a-server)) | Yes, through the host's hooks |
| Portable skill package | ChatGPT | The plugin's [hook-free package](https://github.com/cirwel/unitares-governance-plugin/blob/master/docs/chatgpt.md); lifecycle in [`CODEX_START.md`](../guides/CODEX_START.md) | No: the agent follows the skill |
| Host adapter | Hermes Agent, other model hosts and thin clients | `hermes plugins install unitares`, or the [host adapter](https://github.com/cirwel/unitares-host-adapter) directly | Yes, adapter-owned |
| Direct MCP | Any Streamable HTTP MCP client | [Config below](#direct-mcp-configuration) | No: the agent calls `start_session` itself |
| Stdio bridge | Clients without HTTP MCP, such as Claude Desktop | [`mcp-remote` config below](#direct-mcp-configuration) | No |
| Python SDK | Your own long-running or scheduled agent | [`unitares-sdk`](../../agents/sdk/README.md) and its `GovernanceAgent` | Yes, runtime-owned |
| REST | Scripts, CLIs, non-MCP clients | `POST /v1/tools/call` ([call shape](../manual/03-running-the-server.md#33-transports--three-ways-to-call-it)) | No |
| Hosted connector | Claude.ai, ChatGPT, Perplexity over public HTTPS | [Remote and hosted connectors](REMOTE_CONNECTORS.md): tunnel or proxy, Host allowlist, Bearer or OAuth | No |
| Gateway (`:8768`) | Weak external clients that need a reduced tool surface | Optional proxy to the same server; not started by Compose | No |

The Hermes plugin asks at install for `UNITARES_MCP_URL`, your server's endpoint
(for example `http://localhost:8767/mcp/`). With it unset, the plugin logs a
warning and sends nothing. `hermes plugins install cirwel/unitares-host-adapter`
installs the unreleased repository version instead.

On every route:

- Hooks and adapters see only the events their host exposes. Codex gives a
  strong explicit start and sparse check-ins at meaningful boundaries; Claude
  Code exposes a denser hook stream. Core accepts both and does not require
  their event volumes to match.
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
| Direct entry named `unitares` | `mcp__unitares__sync_state` | `mcp__unitares__*` |
| Governance plugin | `mcp__plugin_unitares-governance_unitares-governance__sync_state` | `mcp__plugin_unitares-governance_unitares-governance__*` |

A permission rule matches one name only. If you move from a direct entry to the
plugin, rules written for the old name stop matching and Claude Code asks for
approval on every call. Add the plugin rule to `permissions.allow` in
`~/.claude/settings.json` and delete the old one.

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

See [`scripts/ops/`](../../scripts/ops/) for an example LaunchAgent plist with
bind-all plus allowlists, and
[Remote and hosted connectors](REMOTE_CONNECTORS.md) for a public host, its
authentication and what to check when nothing can connect.

## After connecting

[Integrating agents](../manual/04-integrating-agents.md) owns what a client does
next: the default workflow (§4.1), the identity rule (§4.2), the primary tools
and their response shapes (§4.3), and handling a policy response (§4.4). The
identity model is in [`identity.md`](../ontology/identity.md).

See also: [User Manual](../manual/README.md), [Operator Runbook](../operations/OPERATOR_RUNBOOK.md), [Troubleshooting](../guides/TROUBLESHOOTING.md).
