# MCP client configuration

UNITARES is client-neutral at the MCP boundary. Any client that supports
Streamable HTTP MCP can connect to a local governance server at
`http://localhost:8767/mcp/`; clients without native HTTP support can usually
bridge through stdio. Claude is one example client family, not a server-side
assumption. Codex, Hermes, other MCP-capable editors and agent CLIs, hosted
connectors, and custom hosts can use the same server when they expose MCP or go
through a thin adapter. For Hermes Agent, that adapter is the `unitares` plugin
from [`unitares-host-adapter`](https://github.com/cirwel/unitares-host-adapter).

## Streamable HTTP clients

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

## Stdio-bridge clients

Some clients do not support `type: http` natively; use `mcp-remote` as a stdio
bridge. Claude Desktop is the common example:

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

Agents self-identify through the primary `start_session()` tool; no hardcoded
agent-name header is required. The raw implementation tool is `onboard(...)`.

Primary agent-facing workflow tools are registered for the core loop:

- `start_session(...)` → `onboard(...)`
- `sync_state(...)` → `process_agent_update(...)`
- `check_working_state(...)` → `get_governance_metrics(...)`
- `search_shared_memory(...)` → `knowledge(action="search", ...)`
- `record_result(...)` → `outcome_event(...)`
- `request_review(...)` → `dialectic(action="request", ...)`

## Endpoints

| Endpoint | Transport | Use case |
|----------|-----------|----------|
| `/mcp/` | Streamable HTTP | MCP clients |
| `/v1/tools/call` | REST POST | CLI, scripts, non-MCP clients |
| `/dashboard` | HTTP | Web dashboard |
| `/health` | HTTP | Health checks |

## Bind address and security

The server binds to `127.0.0.1` by default. For LAN or remote access:

- Set `UNITARES_BIND_ALL_INTERFACES=1` (or `UNITARES_MCP_HOST` to an explicit interface).
- Configure `UNITARES_MCP_ALLOWED_HOSTS` and `UNITARES_MCP_ALLOWED_ORIGINS` (comma-separated) to allowlist Host and Origin headers.
- Optional: `UNITARES_HTTP_CORS_EXTRA_ORIGINS`, `UNITARES_MCP_ALLOW_NULL_ORIGIN` (default on for `file://`).

See [`scripts/ops/`](../../scripts/ops/) for an example LaunchAgent plist with bind-all plus allowlists.

## Add a connector without restarting

Once public HTTPS and OAuth are configured, open the dashboard's **Connectors**
tab. Sign in again if prompted, or use the operator credential in **Security**.

1. In the app you want to connect, start adding a custom MCP server. Copy the
   callback (also called redirect) URL it displays.
2. In UNITARES, enter a recognizable connector name and paste that callback URL
   exactly, including any trailing slash. Click **Create credentials**.
3. Copy the displayed server URL, client ID and client secret into the app.
   Choose **HTTP Basic / client_secret_basic** for token authentication. Form-body
   authentication (`client_secret_post`) is also accepted. Keep the discovered
   endpoints; the page supplies them and the `mcp:tools` scope if needed.
4. Start the app's connection flow again. Registration takes effect immediately;
   no environment edit or server restart is needed.

Each connector has separate credentials. The secret is shown only when created;
UNITARES stores its hash, so a lost secret requires disabling the connector and
creating a replacement. **Disable** rejects its existing access and refresh
tokens as well as new sign-ins. Registrations remain across restarts and do not
expire from inactivity. HTTP callbacks are accepted only on loopback; remote
callbacks require HTTPS. The form accepts any compatible client, with no vendor
roster or prefilled callback addresses.

Connector management requires an operator credential, or a recently authenticated
passkey session with the dashboard's CSRF header. An MCP/API bearer alone cannot
create or disable connectors. When Postgres is unavailable, managed clients fail
closed and the form reports the failure; it never silently saves only in memory.
Existing environment-configured clients continue to work and remain managed by
their environment configuration (client IDs starting with `unitares_connector_`
are reserved for managed connectors; setting one in
`UNITARES_OAUTH_STATIC_CLIENT_ID` fails OAuth startup closed with 503). Dynamic
client registration remains a separate, off-by-default facility.

**Upgrading:** apply migration `082_oauth_connectors.sql` with the normal migration
workflow when deploying this version. This is a one-time schema upgrade, not a
step for each connector. Public HTTPS, OAuth issuer configuration and operator
sign-in still need initial setup as described below. If OAuth is absent, failed at
startup, or connector storage is unavailable, the Connectors tab reports which
setup step failed.

## Remote connectors (hosted Claude.ai, Perplexity, etc.)

A hosted MCP connector reaches the server over the public internet, usually via
a reverse proxy or Cloudflare tunnel (e.g. `https://gov.example.org/mcp/`).
Two server-side gates must be configured or the connection fails before any
tool runs:

1. **Host/Origin allowlist (DNS-rebinding protection, on by default).** The
   request arrives with `Host: gov.example.org`, which is rejected with
   **HTTP 421** unless allowlisted; 403 is the SDK's Origin rejection, not a
   Host one. A 421 is not an auth failure and no credential fixes it. Note
   the order: this server's own bearer/OAuth gate runs *ahead* of the SDK's
   `Host` check, so on a gated deployment an uncredentialed request stops at
   401 and never reaches the allowlist. Fix:

   ```bash
   export UNITARES_BIND_ALL_INTERFACES=1
   export UNITARES_MCP_ALLOWED_HOSTS="gov.example.org,gov.example.org:*"
   export UNITARES_MCP_ALLOWED_ORIGINS="https://gov.example.org"
   ```

   List both the bare host and the `:*` form: over HTTPS the `Host` header is
   usually bare (`gov.example.org`), but a proxy may forward a port.

2. **Authentication.** A public endpoint must not run on the connector's
   "none" option. Two choices:

   - **API key (simplest).** Mint a secret yourself — it is not retrieved from
     anywhere — and set it on the server, then paste the identical string into
     the client's "API key" field:

     ```bash
     export UNITARES_MCP_BEARER_TOKENS="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
     ```

     The client sends it as `Authorization: Bearer <token>`. Comma-separated
     values keep old and new tokens valid together, so a rotation needs a
     restart but no lockout window.

   - **OAuth 2.1.** Set `UNITARES_OAUTH_ISSUER_URL` to the public base URL.
     Dynamic Client Registration is closed by default; when an operator opens
     it, a DCR-capable client (e.g. Claude.ai custom connector) leaves
     client_id/client_secret blank and self-registers. Client registrations and issued tokens are
     kept in Redis (keys `unitares:oauth:*`, token keys are SHA-256 digests,
     TTLs follow token lifetimes), so a restart does not sign connectors out;
     with Redis unavailable they fall back to per-client-bounded memory and
     reset on restart. One client's token-cache churn cannot evict another
     client's live tokens until dynamically registered clients' cached
     tokens reach a global cap well above single-operator use; past it the
     oldest of those leave memory and reload from Redis on their next use.
     The separate dynamic-client cache is globally bounded, and evicting a
     client also drops its cached tokens; without Redis, churn during an open
     registration window can evict a cached registration and require that
     client to register again. Used refresh tokens are remembered per client,
     and dynamically registered clients' ones globally, up to a cap. A used
     token whose Redis delete failed is kept in that record until it expires,
     so if failed deletes fill it, further refresh grants are refused with
     `invalid_request` until entries expire or the server restarts. Static
     and managed connectors are exempt from every global cap, so open
     registration cannot sign them out or block their refreshes.
     Authorization codes carry signed, five-minute state rather than occupying
     a server-side pending-code cache.
     The protected MCP resource defaults to
     `<UNITARES_OAUTH_ISSUER_URL>/mcp`; set `UNITARES_OAUTH_RESOURCE_URL` only
     if a reverse proxy exposes the MCP resource at a different public URL.
     See `src/oauth_provider.py`.

     A connector that cannot self-register asks for a client ID and secret
     instead (Google's custom MCP connector does this, and shows a redirect
     URI to allow). Pre-register one:

     ```bash
     export UNITARES_OAUTH_STATIC_CLIENT_ID="$(python3 -c 'import secrets; print("unitares_" + secrets.token_hex(12))')"
     export UNITARES_OAUTH_STATIC_CLIENT_SECRET="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
     export UNITARES_OAUTH_STATIC_REDIRECT_URIS="<redirect URI the connector shows>"
     ```

     A configured static client is explicitly approved. It comes from the environment on every start (it is
     never written to Redis, so rotating its secret takes effect on the next
     restart); its tokens persist like any other. The token
     endpoint accepts its secret either in the form body or as HTTP Basic.
     A connector that sends no PKCE (the likely reason Google's custom MCP
     connector failed to link; unconfirmed, which is what the log below is
     for) still signs in as the static client: the server
     supplies a PKCE pair it derives from the client secret, and redeeming
     the code still requires that secret. Requested scopes other than
     `mcp:tools` are narrowed away rather than refused, on every static-client
     sign-in and refresh. A client's own PKCE is never altered, and no other client gets
     either allowance.
     Each GET or POST to `/authorize` and `/token` is logged as one `[OAUTH]`
     line (client, PKCE and scope facts, status, OAuth error), which is where
     to look when a connector fails to link: an access log records only the
     request line and status, not why a sign-in failed. The `[OAUTH]` line
     never carries a secret, code, token, URL userinfo or URL query. The
     access log, where enabled, records each request line verbatim, including
     whatever a caller puts in the `GET /authorize` query; it is not redacted.
     Other methods (CORS preflight, HEAD) are not
     logged, and a body over 64 KiB is logged as unparsed. Lines are capped
     by two budgets of 60 a minute: one for lines naming the static client,
     so a flood under other ids cannot hide the connector's own failures,
     and one for everything else, with a count of any dropped. The static
     client id is public, so a caller who sends it can still spend that
     budget.
     An incomplete static-client configuration fails OAuth setup, which
     closes the gated route rather than opening it (see below).

     **Open enrollment only as a bounded operator action.** Dynamic
     registration and automatic approval are both closed by default. A
     dynamically registered client cannot complete authorization unless the
     operator deliberately enables both controls:

     ```bash
     export UNITARES_OAUTH_DYNAMIC_REGISTRATION=true
     export UNITARES_OAUTH_AUTO_APPROVE=true
     ```

     While both are enabled, any caller that can reach the endpoint can
     register and mint a token. Put the values (like every
     `UNITARES_OAUTH_*` variable) in the LaunchAgent plist or process
     environment because they are read at import, before `~/.env.mcp` loads.
     Close the enrollment window by setting both values to `false` and
     restarting. The OAuth startup line states both controls; opening
     registration without automatic approval logs a warning because new
     clients can register but cannot complete their first sign-in.
     One static client can serve several
     connectors: list each connector's redirect URI in
     `UNITARES_OAUTH_STATIC_REDIRECT_URIS` (comma-separated) and paste the
     same ID and secret into each (claude.ai: the custom connector's
     advanced settings). Connectors sharing a static client share its
     `oauth:<client_id>` session attribution, and if you enable token
     revocation (it is not mounted by default), revoking one connector's
     **access** token stops every connector on that client from refreshing,
     across restarts (their current access tokens still work until they
     expire, up to an hour); revoking a **refresh** token ends only that one. Give each connector its own client via DCR
     if either matters. Alternatively, open registration and approval briefly
     to add a DCR connector and close both again: a registration that received a token
     is kept in Redis and remains approved for later sign-ins while that
     stored registration exists. `POST /register` alone writes
     nothing to Redis, but while registration and approval are open, anyone
     can still register, sign in and obtain a token,
     which writes a client and its tokens to Redis. Closing either control
     stops that enrollment path; close both to make the operator posture
     unambiguous. Closing them bounds **new** registrations only: a DCR
     client that has received a token stays admitted, and later token issuance
     renews its registration for 30 days. A client idle beyond that window must
     be enrolled again. To evict every client and token, **stop** the
     server, delete the OAuth keys, then start it. Deleting while it runs
     does not work: the process still holds the tokens in memory and writes
     them back on the next refresh or sign-in. With launchd (KeepAlive
     would respawn it, so unload rather than kill):

     ```bash
     launchctl bootout gui/$(id -u)/com.unitares.governance-mcp
     R="${REDIS_URL:-redis://localhost:6379/0}"   # the server's REDIS_URL
     redis-cli -u "$R" --scan --pattern 'unitares:oauth:*' | xargs -r redis-cli -u "$R" del
     launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.unitares.governance-mcp.plist
     ```

     Run `bootout` and `bootstrap` as separate commands, not chained on one
     line. The deletion is targeted (never flush Redis, which holds the live
     session store); pre-registered connectors simply sign in again.

   OAuth gates `/mcp` on **every** request by default, which locks out
   local clients that do not speak OAuth. To keep them working, give the
   public tunnel its own listener:

   ```bash
   export UNITARES_OAUTH_PUBLIC_PORT=8772   # loopback only
   ```

   The server then also listens on `127.0.0.1:8772`, and the OAuth gate
   applies to that listener alone. Point the tunnel's ingress at
   `http://127.0.0.1:8772` (an explicit IPv4 address, not `localhost`).
   **Order matters when migrating an existing OAuth deployment:** a tunnel
   still pointed at the main port is served ungated the moment this variable
   takes effect. The startup warning cannot see that (the main listener is
   on loopback); `UNITARES_OAUTH_REQUIRED=1` refuses the combination unless
   a bearer allowlist gates the main listener.
   Repoint the tunnel first; until the restart it simply gets connection
   refused on the new port.

   The main listener is **not** OAuth-gated in this mode. Anything that
   reaches it — a reverse proxy or tunnel pointed at the main port, or LAN
   and tailnet callers when `UNITARES_BIND_ALL_INTERFACES=1` — gets `/mcp`
   without a credential, as with no OAuth configured. The server warns at
   startup when the main listener binds beyond loopback (`--host` included)
   with no bearer allowlist. `UNITARES_OAUTH_REQUIRED=1` ("a gate on `/mcp`
   or no service") refuses to serve with a public port and no bearer
   allowlist whatever the host, since a loopback main listener is still
   reachable by local processes and by a tunnel left on the main port. The
   refusal runs before bootstrap, so it never stops a running predecessor.
   The flag itself is read at import (a `UNITARES_OAUTH_REQUIRED` set only in
   `~/.env.mcp` does not reach it); the bearer allowlist is read when `main()`
   runs, after `~/.env.mcp`, as the per-request gate reads it. The public entry point belongs on the public port. The
   listener is identified by the socket that accepted the connection, which
   nothing in a request can forge, unlike `Host`, the peer address or
   forwarding headers. REST routes reached through the public listener never
   get the trusted-network bypass.

   On the main listener a presented OAuth token is still checked, so a
   local OAuth client keeps its session attribution; a bad token there is
   ignored rather than refused. An invalid `UNITARES_OAUTH_PUBLIC_PORT`
   is warned about and leaves OAuth on every request. So does a public port
   that cannot be bound (in use, or equal to the main port): with no public
   listener serving, OAuth gates every request on the main listener, and the
   error is logged. If OAuth
   setup fails, the public listener answers 503 and the main listener is
   still served, unless `UNITARES_OAUTH_REQUIRED=1`, which refuses to start.
   If setup fails *and* the public listener cannot bind, nothing confines
   the failed gate, so every `/mcp` request answers 503.
   `scripts/dev/unitares_doctor.py`'s `mcp_route_gate` probes the public
   listener when `UNITARES_OAUTH_PUBLIC_PORT` is exported in its shell and
   that port's `/health` names the same server process as the main
   listener's; otherwise (nothing listening, no issuer on the server, or
   another service on the port) it probes the main listener.
   An incomplete static-client configuration (any of the three variables
   without the others) fails OAuth setup. A bearer allowlist
   (`UNITARES_MCP_BEARER_TOKENS`) stays global regardless.

The Host allowlist applies regardless of the auth choice — set it even when
using "none" locally is fine, but for a public host you need both the
allowlist entry *and* an auth gate.

After changing any of these, restart the server, then sanity-check from
outside:

```bash
curl -i https://gov.example.org/mcp/ -H 'Accept: text/event-stream'
# 401 -> auth gate is on (expected before the client sends a valid bearer/OAuth access token).
# 421 -> the Host is not on the allowlist. 403 is an Origin rejection, not a Host one.
```

### When nothing can connect

Diagnose the gate before touching credentials. `python3
scripts/dev/unitares_doctor.py --mode operator` runs `mcp_route_gate`, which
probes the local listener carrying the public `Host` and names which gate is
closed. Set `UNITARES_DOCTOR_PUBLIC_URL` when the public authority differs from
the OAuth issuer; the check skips rather than guesses if neither is set.

Give that probe a credential if you can. This server runs its bearer/OAuth gate
*ahead* of the SDK's `Host` check, so an anonymous probe stops at 401 having
learned nothing about the allowlist — the check reports that as inconclusive
rather than as health. Export a valid `UNITARES_MCP_BEARER_TOKENS` value in the
shell you run the doctor from and it reaches the `Host` check. On an OAuth-only
deployment there is no token to borrow, and comparing the hostname against
`UNITARES_MCP_ALLOWED_HOSTS` by hand is the only route.

Three things make a lockout harder than it needs to be:

- **421 is not an auth failure and no credential fixes it.** DNS-rebinding
  protection validates the `Host` on `/mcp/` only, so `/health` and every other
  custom route keeps returning 200 while MCP calls are refused, and both the
  deploy check and the status table read green. Add the hostname to
  `UNITARES_MCP_ALLOWED_HOSTS`. An entry without a port does not match a `Host`
  that carries one, so use an explicit `host:port` or a `host:*` wildcard.
- **Do not let OAuth be the only credential.** `UNITARES_MCP_BEARER_TOKENS` is
  an independent path, and comma-separated values let old and new tokens
  overlap across the restart a rotation needs. Keep
  one set, and keep a copy somewhere you can reach while locked out.
- **`/mcp` has no loopback or UDS bypass, by design.** `check_mcp_bearer` has no
  trusted-network branch, because a hosted server sees only its proxy's address;
  every request to `/mcp` authenticates, over UDS as much as over TCP. The
  loopback, RFC1918 and `UNITARES_TRUSTED_NETWORKS` bypass exists on the REST surface only — and
  setting `UNITARES_MCP_BEARER_TOKENS` flips REST into strict posture, which
  removes it there too. So the break-glass is a credential you kept, not a
  network position; for REST specifically, `UNITARES_REST_STRICT=0` restores the
  bypass.

OAuth state now survives a restart (`src/oauth_provider.py`, `RedisOAuthStore`),
so a restart is no longer a way to clear it. To sign every OAuth client out,
stop the server, delete the `unitares:oauth:*` keys, then start it (targeted —
never flush Redis, which holds the live session store; steps above). Deleting
while it runs is undone by its next token issuance. There is no per-client
sign-out by default: the revocation endpoint is not mounted.

If provider construction fails, `/mcp` **closes rather than opening**. The route
answers `503 auth_unavailable`, because serving it unauthenticated would answer a
different question than the one `UNITARES_OAUTH_ISSUER_URL` asked, and on a
public deployment that means the whole tool catalog and the knowledge graph. The
closure is scoped to that route: `/health*`, `/v1`, the websocket, the dashboard
and the UDS resident listener keep their own gates, which is why the process
stays up instead of refusing to start. Setting `UNITARES_MCP_BEARER_TOKENS`
reopens `/mcp` with a credential that does not depend on OAuth, so hardening
never locks you out on its own.

`UNITARES_OAUTH_REQUIRED=1` goes further and refuses to start the process at all.
It is satisfied by a bearer allowlist as well as by OAuth — what it requires is a
gate on `/mcp`, not OAuth specifically — and it must be in the process
environment (LaunchAgent plist or a shell export), since `~/.env.mcp` is loaded
after import and cannot reach it. Weigh it against the route-scoped closure
above, which already prevents an unauthenticated `/mcp`: the process-level
refusal exits before binding, launchd respawns it every ten seconds
indefinitely, and that outage is not self-announcing, because the gateway's
`/health` on `:8768` is hardcoded to `ok`.

## Agent Identity

The identity rule every client follows is owned by
[Integrating agents §4.2](../manual/04-integrating-agents.md#42-identity-rule)
(with the default workflow in §4.1), and the identity model by
[`identity.md`](../ontology/identity.md): fresh processes, threading
`client_session_id`, explicit handoff from an exited predecessor, subagents,
substrate agents, and same-owner rebind with a `continuity_token`. This section
covers only what a client sees in the responses. One identity response to
expect: a succession claim naming a still-running parent is rejected
(`lineage_state: "rejected_coincidental"`, audited as
`lineage_coincidental_rejected`) and the declared parent is cleared.

### Workflow response envelopes

Use raw `onboard(...)` instead of `start_session` when targeting older servers or when a raw
implementation response shape is required. Primary workflow responses lift
`agent_uuid`, `client_session_id`, and `next_action`. Read aliases, routine
`sync_state` check-ins, a plain fresh `start_session` and the write aliases
`store_finding`, `update_finding` and `record_result` default to a compact
envelope (`response_shape: "routine"` marks the trimmed lifecycle ones). Read
the new identity's uuid from `agent_uuid`. A plain fresh `start_session` carries
no `raw_governance_hint`; pass `response_mode="full"` on the mint to keep the
payload. On the others, `raw_governance_hint` names the route to more:
`response_mode="full"` on `search_shared_memory` and on the next `sync_state`,
`verbosity="full"` on `check_working_state`, and for `record_result`, which has
no read by outcome id, one of two routes. An outcome recorded with a
`prediction_id` can be replayed: the identical call repeated under the same
identity (pass `client_session_id`) with
`response_mode="full"` returns the stored outcome in full
(`idempotent_replay: true`) and records no second outcome while the binding is
retained, and a changed outcome is refused with `PREDICTION_REUSE_CONFLICT`.
Without a `prediction_id` a repeat records a second outcome, so the ack's own
payload cannot be fetched again and the hint names `response_mode="full"` on a
later `record_result`. The finding writes, `store_finding` and
`update_finding`, get a `knowledge(action="details", discovery_id=...)` read,
which returns the stored record rather than the ack's payload (`response_mode`
does not apply to them; the canonical `knowledge` tool returns their payload
directly). Over REST and stdio a finding alias called with an explicit `action`
other than its own (for example `update_finding(action="details", ...)`) runs
that `knowledge` action, and its response keeps the payload under
`raw_governance`, since it is that action's answer rather than a write ack;
its `next_action` names the action that ran. No read returns the omitted payload (the outcome
replay is a repeat of the write, safe only under the conditions above), so
these three write acks do not set `raw_governance_available`. Neither does a
bounded `sync_state`: its omitted payload is that check-in's decision (reason,
margin, policy gates, enforcement), which no read returns, and
`check_working_state(verbosity="full")` reports the current state rather than
what the check-in decided, so `response_mode="full"` applies to the next
check-in, which writes one. Only the two read aliases set the flag.
Write-time warnings and a bounded `related_discoveries` snapshot are kept in
the ack itself: the read does not return the warnings or the snapshot's summary
previews, while the snapshot's ids are the stored record's `related_to`, so a
`store_finding` ack that carries the snapshot does not repeat them as
`state_summary.related_to`. Repeating a write to see its payload writes again,
except the identical prediction-bound `record_result` described above. The finding writes take `agent_uuid` from the
response's signature and add `written_as` (the writer's `agent_id`,
`display_name` and assurance tier) whenever the binding is not a routine strong
caller-proven one (`tier == "strong"` and `caller_proven == true` keep only
`agent_uuid`), so a caller without a strong, caller-proven binding can see which identity a write
was recorded under. `record_result` carries `agent_uuid` (and `written_as`
unless `tier == "strong"` and `caller_proven == true`) only when its binding was not
server-inferred (for example, the call passed `client_session_id`):
`outcome_event` signs nothing for a server-inferred binding, so such an ack
names no writer.

See also: [Integrating agents](../manual/04-integrating-agents.md), [User Manual](../manual/README.md), [Operator Runbook](../operations/OPERATOR_RUNBOOK.md).
