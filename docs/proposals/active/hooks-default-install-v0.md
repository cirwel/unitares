# Hooks: on for the fleet, opt-in for outside installs: v0

**Status: draft for operator decision, 2026-12-31.** Nothing here is built.
This revision replaces a first draft that made hooks the default for every
`uvx unitares` install. A Grok 4.7 critique (§8) and the operator's recorded
preference showed that was the wrong default. The choices in §6 are the
operator's.

## 1. Direction

These are the operator's words:

- 2026-12-30 (KG `2026-12-30T21:51:13.426765+00:00`): "I'm trying to have
  unitares hook-free for all clients- so we don't have to keep manually
  customizing and updating".
- 2026-12-31, in the session that produced this draft: hooks are "doing a lot
  of work i would like but not necessarily an outside adoptor".

Proposed default:

- **Fleet hosts the operator runs:** hooks on, with automatic onboarding on,
  through the fleet's deploy profile.
- **Outside installs:** hook-free by default, with one documented opt-in step.
- **The main `unitares-governance` plugin:** keeps shipping no hooks.
- **`uvx unitares`:** keeps its current stdio connection, unchanged.

## 2. Why hooks matter on the fleet

Since plugin 0.4.113 went hook-free, Claude Code's EISV input on the reference
Mac fell to near zero for new sessions. From 12-23 to 12-28 there were 1,592
Claude Code check-ins. Every one came from the end-of-turn hook
(`reporting_channel=host_hook_payload`); none was written by an agent (KG
`2026-12-31T10:23:29.789764+00:00`). Codex and Antigravity kept their input
because their user-level hooks stayed in place.

That record shows the hooks are this Mac's only source of Claude Code
check-ins. It does not show that the regular beat improves EISV; §7 step 4
says how to find out.

Hooks help identity in two ways:

- **Session ID on calls.** `pre-governance-call` puts the session ID on
  UNITARES calls.
- **Binding.** The session-start hook does not bind an identity: it confirms
  the server is reachable and tells the agent to call `start_session`.
  `post-identity` records the result. With `UNITARES_AUTO_ONBOARD=on` (off by
  default, `config/defaults.env`), the hooks bind at session start
  (`UNITARES_EAGER_BIND`, default on) or lazily at the first Stop.

Without automatic onboarding, a turn report becomes a check-in only in a
session the agent bound itself. So hooks with onboarding off feed EISV little.
The fleet profile must turn it on; this Mac's live settings already do.

## 3. Why outside installs stay opt-in

Making hooks the default in `uvx unitares` would also change how Claude Code
connects. The installer's stdio entry starts the server on demand or joins one
already running (`ensure_running`, `running_port` in `src/local_install.py`).
`unitares-hooks` depends on the main plugin, whose `.mcp.json` is HTTP to a
literal `http://localhost:8767/mcp/`. That connection starts nothing and
misses a server on a fallback port (`_choose_port`).

Installing the plugin does not remove the stdio entry. Two endpoints for one
server both connect, and every tool appears twice (plugin README). Changing the
shared `.mcp.json` to stdio would break cloud and remote users, who connect
over HTTPS. It would also lose what the installer writes for Dock-launched
apps: the full path to `uvx`, plus `UNITARES_LOCAL_PORT` and
`UNITARES_LOCAL_HOME` (`_agent_entry`, `_entry_environment`). Default-on for
outside installs therefore costs connection work and per-machine maintenance,
the cost the 12-30 preference set out to avoid.

## 4. The outside opt-in path (already documented)

The plugin README already describes a working combination:

1. Keep the `uvx unitares` stdio entry named `unitares`.
2. Install `unitares-hooks`.
3. Disable the plugin's own MCP entry in `/mcp`. Only one connection remains,
   and it keeps on-demand startup. The hooks recognize a server named
   `unitares`.
4. Set `UNITARES_AUTO_ONBOARD=on` if turn reports should become check-ins
   without the agent binding first.

Gap: the hooks' REST calls use `UNITARES_SERVER_URL`, default
`http://localhost:8767`. On a machine where the server fell back to another
port, they fail open and record nothing.

The only installer change proposed is text. Where `_welcome` now says "MCP
tools work without hooks", it should name this path and the port caveat.

## 5. The fleet's default handler set

`unitares-hooks` has 18 handlers on 9 events. Their roles (Grok, checked
against the hook scripts):

| Role | Handlers |
|---|---|
| Identity, load-bearing | `pre-governance-call`, `post-identity`, `post-stale-binding` |
| EISV beat | `post-stop`. `post-edit` adds a second, edit-driven check-in. |
| Session context and cleanup | `session-start`; `session-end` (presence and claim cleanup, not a check-in) |
| Housekeeping | `post-checkin` (resets the edit accumulator) |
| File leases | `pre-edit`, `post-edit-release`, `post-edit-batch-release`. Fail open while `UNITARES_FILE_LEASES_REQUIRED=0`. |
| Other guards | `pre-push`, `post-tool-failure`, `user-prompt-submit` |

The fleet already runs the full set on this Mac. The proposal does not cut
handlers now. It makes the fleet's profile explicit and verified, then decides
any cut from evidence (§6, Q2). If a cut is made, it goes through
`hooks/claude-hooks.json` and `scripts/dev/render-claude-hooks-plugin.py` in
the plugin repo, not by editing the generated plugin. Codex already has a
`thin` profile in fleet-ops; one list for both hosts would halve what is
maintained.

## 6. Decisions for the operator

- **Q1.** Confirm the direction in §1: fleet on, outside opt-in.
- **Q2.** Fleet handler set: keep the full set, or align Claude with the Codex
  `thin` profile (dropping `post-edit` and the other high-cost handlers).
- **Q3.** Cloud sessions are the operator's own. Should
  `cloud-session-setup.sh` install `unitares-hooks` there too? Their MCP
  connection is a remote connector, so §3's local connection gap does not
  apply. Their hooks reach the server only through an `https://`
  `UNITARES_SERVER_URL` on port 443, at a host on the environment's network
  allowlist or covered by an environment API credential. Without that they
  run and record nothing (`docs/operations/cloud-session-plugin.md`).

## 7. Plan, after the decisions

Each step is its own PR.

1. **fleet-ops:** the deploy check verifies that each host's Claude profile
   has `unitares-hooks` installed and enabled, and `UNITARES_AUTO_ONBOARD=on`,
   where the host's profile calls for hooks. Today it verifies package
   versions and cached files only.
2. **unitares:** the `_welcome` text names the opt-in path in §4. This is
   sequenced after the open installer PRs #3726 and #3779, which edit the same
   file.
3. **unitares, if Q3 is yes:** `cloud-session-setup.sh` installs
   `unitares-hooks` beside the main plugin.
4. **Evidence:** compare EISV from hook check-ins with EISV from manual
   check-ins for the same agents. Thresholds are stated before looking. Per the
   measurement rule, the result may change the instrument but not remove the
   capability.

The plugin's `.mcp.json` and the installer's connection stay as they are.
Changing either is out of scope unless outside default-on is reopened.

## 8. Review and fact check

**Fact check** by one fresh agent, from source at unitares `0191b1de8`, plugin
`ed90c114` and fleet-ops `708e16f`, not live:

- The installer writes a start-or-join stdio entry and never installs a
  plugin.
- The server can fall back from port 8767.
- The plugin `.mcp.json` is HTTP to a literal 8767.
- `unitares-hooks` depends on the main plugin and has 18 handlers on 9 events.
- Hooks fail open when the server is down, except where file leases are
  required.
- Cloud setup installs the main plugin only.
- The `thin` profile is Codex-only.

**Grok 4.7 critique** of the first draft. The model is as reported by the
child agent; T3 did not report the executed model. Findings and dispositions:

| Finding | Disposition |
|---|---|
| Changing the shared `.mcp.json` to stdio breaks cloud and remote users (blocker) | Accepted; that option is dropped (§3) |
| A bare `uvx` misses the installer's full-path entry and port/home env (blocker) | Accepted (§3) |
| Installing the plugin adds a second connection rather than replacing the stdio one | Accepted (§3) |
| Session start does not bind; with onboarding off, hooks feed EISV little | Accepted, checked in `hooks/session-start` and `config/defaults.env` (§2) |
| Keep stdio and disable the plugin's MCP entry | Accepted as the outside opt-in; already in the plugin README (§4) |
| Plan order and missing migration and rollback | Resolved by leaving the connection unchanged (§7) |
| The case for default-on was overstated for outside installs and understated for the fleet | Accepted; the direction is §1, the evidence §2 |
| Handler roles and the render path for cuts | Accepted (§5) |

No council has reviewed this revision. One should run before §7 step 1.
