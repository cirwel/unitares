# Hooks on by default through the installer: v0

**Status: draft for operator decision, 2026-12-31.** Nothing here is built. The
operator asked for this to be scoped after agreeing with an agent
recommendation: keep the main plugin free of hooks, and have the one-step
install add the separate `unitares-hooks` plugin by default, with an opt-out.
That agreement is recorded as advisory, not as an operator decision. The
choices in §6 are the operator's.

## 1. Goal

Hooks provide two things the MCP tools cannot. First, the session start binds
an identity, and every UNITARES call carries that session ID. Second, the end of
each turn records a check-in on a steady beat, whether or not the agent thinks
of it. EISV only sees check-ins, so without that beat its record is sparse and
weighted toward moments the agent chose to report. The operator decision of
2026-12-22 (one setup with everything working; check-in scores on by default)
assumes check-ins arrive. Whether the regular beat measurably improves EISV has
not been shown; §7 says how to find out.

What stays the same:

- The main `unitares-governance` plugin ships no hooks.
- Hooks stay one plugin that can be switched off by name.
- Manual MCP use keeps working without any of this.

## 2. What exists today

Each claim below was re-derived from source at unitares `0191b1de8`, plugin
`ed90c114` and fleet-ops `708e16f` (§8). None was observed in a live run.

| Piece | Behaviour |
|---|---|
| `uvx unitares` (`src/local_install.py`) | When the person accepts, connects Claude Code with `claude mcp add unitares --scope user -- uvx unitares` (stdio). Never installs a plugin. On the first welcome only, prints the plugin URL. |
| That stdio entry | Joins this install's server, or any healthy server on the port (8767 unless `UNITARES_LOCAL_PORT` is set). Otherwise starts one detached (`ensure_running`, `running_port`). So it recovers after a reboot. |
| Server port | Tries 8767, then any free port (`_choose_port`). The chosen port is recorded in `server.json`. |
| Plugin MCP connection (`.mcp.json`) | HTTP to a literal `http://localhost:8767/mcp/`. Starts nothing, and cannot reach a server on a fallback port. |
| `unitares-hooks` | Depends on `unitares-governance`, so installing it brings that plugin and its HTTP connection. Has 18 handlers on 9 events. Its REST calls use `UNITARES_SERVER_URL`, default `http://localhost:8767`. Fails open when the server is down, except where file leases are made required. |
| `scripts/dev/cloud-session-setup.sh` | Installs `unitares-governance` only. |
| fleet-ops | The `thin` hook profile exists only for Codex `hooks.json`. Deploy checks never verify that the Claude hooks are registered. |

## 3. The problem

Installing the hooks swaps the installer's stdio connection, which starts or
joins the server, for the plugin's HTTP connection, which assumes a server is
already running on 8767. A person who reboots and opens Claude Code would get
no UNITARES until they run `uvx unitares` again. On a machine where 8767 was
taken, the plugin would never connect. Two connections per client (stdio entry
plus plugin) are refused today for good reason. Making hooks the default
without fixing this would trade an EISV gap for a connection gap.

## 4. Options for the connection

**A. The plugin connects through `uvx unitares` over stdio (recommended).**
`.mcp.json` runs the same join-or-start command the installer writes. Outside
installs get auto-start after a reboot. Fleet hosts, whose server already
answers on 8767, are joined rather than duplicated (`running_port`). No new
service or autostart unit is needed. Open points:

- It needs `uv` on PATH.
- The first session start may fetch the package.
- The stdio bridge and the fleet's server may run different versions; the
  bridge is thin, but this has not been tested.
- Hooks still reach the server over REST at `UNITARES_SERVER_URL`. On a
  fallback port they would fail open and record nothing. Hooks should read the
  port from `server.json`, or the installer should require 8767 when hooks are
  on.

**B. Keep HTTP; the installer pins 8767 and adds a login autostart**
(launchd/systemd user unit). This works but adds a service per operating
system to maintain. That is the maintenance cost this proposal tries to avoid.

**C. Hooks without the main plugin's connection.** The hooks would run beside
the installer's stdio entry. This needs `unitares-hooks` to stop depending on
`unitares-governance`, or the main plugin to drop `.mcp.json`. Either way it
splits skills from hooks and changes the plugin's packaging contract again.

## 5. A smaller default hook set

Of the 18 handlers, the ones that carry the value in §1 are:

- `session-start` and `session-end`
- `pre-governance-call` (session ID on calls)
- `post-identity` and `post-stale-binding`
- `post-stop` (end-of-turn check-in)
- `post-checkin`

Proposed: these make the default set. The file-lease handlers (`pre-edit`,
`post-edit`, `post-edit-release`, `post-edit-batch-release`) talk to the lease
plane on `:8788`, which an outside `uvx` install may not run, and become
opt-in. `pre-push`, `post-tool-failure` and `user-prompt-submit` need a
per-handler call (§6, Q2). This mirrors the Codex `thin` profile in fleet-ops,
and the same set should become the standard on every host so one list is
maintained.

## 6. Decisions for the operator

- **Q1. Connection:** A, B or C (§4). Recommended: A.
- **Q2. Default handler set:** §5 as proposed, or a different cut. Should file
  leases be in the default for the fleet only?
- **Q3. Opt-out:** a `--no-hooks` flag and a prompt choice in `uvx unitares`.
  The fleet deploy keeps its own explicit profile.

## 7. Plan, after the decisions

Each step is its own PR. Steps 1 and 2 touch identity and onboarding, a
single-writer surface coupled across unitares and the plugin, and are expected
to need two reviewer families outside the authors.

1. **Plugin:** the connection change from Q1, and the default handler set from
   Q2 in `unitares-hooks`, with tests that each default handler runs exactly
   once.
2. **unitares installer:** for Claude Code, offer "UNITARES with hooks
   (recommended)" (`claude plugin marketplace add`, then
   `claude plugin install unitares-hooks@unitares-governance`), with
   `--no-hooks` keeping today's stdio entry. Sequence this after the open
   installer PRs #3726 and #3779, which edit the same file.
3. **Cloud sessions:** `cloud-session-setup.sh` installs `unitares-hooks` too.
4. **fleet-ops:** the deploy check verifies the Claude hook registration the
   host's profile calls for.
5. **Evidence:** compare EISV from hook-driven check-ins with EISV from manual
   milestone check-ins for the same agents. Thresholds are stated before
   looking. Per the measurement rule, the result may change the instrument but
   not remove the capability.

Codex is out of scope for v0. It already uses user-level hooks with the fleet's
`thin` profile, and `uvx unitares` connects it over stdio.

## 8. Fact check

One fresh agent re-derived nine claims from source at the commits in §2. Its
verdicts: 5 true, 2 partly true (corrected above), and 2 answered as questions.
All were from source only; none was verified live.

| Claim | Result | Changed in this plan |
|---|---|---|
| The installer writes a stdio `claude mcp add` entry and never installs a plugin | Partly: only on an accepted offer; the URL prints on the first welcome only | §2 wording |
| The stdio entry starts or joins the server, so it recovers after a reboot | True (`ensure_running`, `running_port`) | Basis for option A |
| The server can run on a port other than 8767 | True (`_choose_port`) | Open point under A |
| The plugin `.mcp.json` is HTTP to a literal 8767 | True | §3 |
| `unitares-hooks` depends on the main plugin; handler count | Partly: 18 handlers, not 17, on 9 events | §5 |
| Hooks fail open when the server is down | True, except where leases are required and for deliberate denials | §2 |
| Cloud setup installs the main plugin only | True | Step 3 |
| The thin profile is Codex-only | True | §5, step 4 |
| Hooks can target another port | Through `UNITARES_SERVER_URL`; the plugin MCP connection cannot | Open point under A |

No council has reviewed this design yet. One should run before any of §7
starts.
