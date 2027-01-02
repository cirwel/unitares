# Remote and hosted connectors

Operator reference for reaching UNITARES from outside its own machine: hosted
connectors (Claude.ai, ChatGPT, Perplexity, Cursor hosted agents), tunnels, or
reverse proxies. Same-machine clients need none of this; see
[Connecting a client](MCP_CLIENTS.md). LAN exposure is in
[Running the server §3.5](../manual/03-running-the-server.md#35-exposing-beyond-loopback).

## Add a connector without restarting

Once public HTTPS and OAuth are configured, manage clients from the dashboard's
**Connectors** tab (requires an operator credential in **Security**, or a
fresh passkey session plus dashboard CSRF header; an MCP/API bearer alone
cannot create or disable connectors).

1. Start adding a custom MCP server in the client app and copy its callback
   (redirect) URL.
2. In UNITARES **Connectors**, enter a name and paste that callback URL
   verbatim (including any trailing slash). Click **Create credentials**.
3. Copy the server URL, client ID, and client secret into the client app.
   Choose **HTTP Basic / `client_secret_basic`** (`client_secret_post` is also
   accepted) and keep discovered endpoints and scope `mcp:tools`.
4. Run the client's connection flow — takes effect immediately with no env edit
   or restart.

**Missing callback URL:** try connecting anyway; the refusal
`Redirect URI '...' not registered for client` reveals the exact URI. Saved
callbacks cannot be edited, so create a replacement connector, update the app,
and disable the old one.

**Cursor:** desktop uses `http://localhost:8787/callback`; web/hosted agents
use `https://www.cursor.com/agents/mcp/oauth/callback`
([Cursor's MCP docs](https://cursor.com/docs/context/mcp)). Enter both (one per
line) if using both; they hold separate sign-ins. Same-machine Cursor needs no
connector — use the [direct MCP entry](MCP_CLIENTS.md#direct-mcp-configuration)
and keep only one configured to avoid duplicate tools.

**Managed connector rules:**

- **Credentials & revocation:** Secret is shown once (only its hash is stored);
  recover a lost secret by disabling and replacing the connector. **Disable**
  immediately rejects existing access/refresh tokens and new sign-ins.
- **Durability & callbacks:** Persist across restarts with no inactivity
  expiry. HTTP callbacks are loopback-only; remote callbacks require HTTPS. No
  vendor roster or prefilled URIs.
- **Fail-closed storage:** Fails closed if PostgreSQL is down (never silently
  saves in memory).
- **Coexistence & prefix:** Env static clients continue working. Client IDs
  starting with `unitares_connector_` are reserved for managed connectors;
  setting one in `UNITARES_OAUTH_STATIC_CLIENT_ID` fails OAuth startup (`503`).
  Dynamic Client Registration (DCR) stays separate and off by default.
- **One-time upgrade:** Apply migration `082_oauth_connectors.sql`. The
  **Connectors** tab reports if OAuth is unconfigured, failed at startup, or
  storage is unavailable.

## Remote connectors (hosted Claude.ai, Perplexity, etc.)

A hosted connector reaches `/mcp` over public HTTPS (reverse proxy or
Cloudflare tunnel, e.g. `https://gov.example.org/mcp`). Configure both
server-side gates or connections fail before any tool runs.

### 1. Host and Origin allowlist (DNS-rebinding protection)

Enabled by default. Requests arriving with an unallowlisted `Host` header fail
with **HTTP 421** (not an auth error; no credential fixes it); Origin rejections
return **HTTP 403**. Because the bearer/OAuth gate runs *ahead* of the SDK's
`Host` check, uncredentialed requests stop at **401** before reaching the
allowlist.

```bash
export UNITARES_BIND_ALL_INTERFACES=1
export UNITARES_MCP_ALLOWED_HOSTS="gov.example.org,gov.example.org:*"
export UNITARES_MCP_ALLOWED_ORIGINS="https://gov.example.org"
```

List both the bare host and `host:*`: HTTPS requests typically send a bare
`Host`, while proxies may forward a port. The Host allowlist applies regardless
of auth method.

### 2. Authentication

Never expose a public endpoint with auth set to "none". Choose bearer tokens,
OAuth 2.1, or both (keeping a bearer token as break-glass is recommended).

#### Option A: Bearer API key (simplest)

Mint a secret yourself, export it on the server, and paste the identical string
into the client's API key field (sent as `Authorization: Bearer <token>`):

```bash
export UNITARES_MCP_BEARER_TOKENS="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
```

Comma-separated tokens let old and new values overlap across the restart
required for rotation with no lockout window.

#### Option B: OAuth 2.1 (`src/oauth_provider.py`)

Set `UNITARES_OAUTH_ISSUER_URL` to the public base URL. The protected resource
defaults to `<UNITARES_OAUTH_ISSUER_URL>/mcp`; set `UNITARES_OAUTH_RESOURCE_URL`
only if a proxy exposes `/mcp` at a different public URL. If the proxy serves
MCP at the domain root, UNITARES publishes `https://gov.example.org/` even
when the configured URL omits the final slash.

Copy the exact server URL from **Connectors**. Both `/mcp` and `/mcp/` accept
requests directly. OAuth advertises one URL. Any `resource` sent at sign-in,
code exchange or refresh must match it exactly, including the trailing slash.
If omitted at sign-in, it defaults to the configured URL. Refresh preserves
the original resource across token rotations and, with persistent storage,
restarts.

**Upgrading an existing connector** — Sign in again if the public URL changed
or your refresh token predates resource binding. Keep the client ID and secret.
Resource binding requires no new database migration.

> **Prerequisite:** Apply `db/postgres/migrations/090_durable_runtime_state.sql`
> (`core.oauth_state`) before deploying so registrations and tokens persist via
> `PostgresOAuthStore` (SHA-256 token digests, TTLs matching token lifetimes),
> with optional read-through fallback to legacy Redis `unitares:oauth:*` keys
> when Redis is enabled. Without PostgreSQL / `core.oauth_state`, OAuth falls
> back to per-client-bounded memory and resets on restart.

**Cache bounds and isolation:**

- Per-client caches and global DCR client/token caps isolate live clients from
  churn. Evicted DCR tokens reload from PostgreSQL; evicting a DCR client drops
  its cached tokens (without PostgreSQL, open-enrollment churn can force
  re-registration).
- Used refresh tokens are capped per client and globally for DCR; failed store
  deletes stay pinned until expiry and refuse new refreshes with
  `invalid_request` if full.
- Static and managed connectors are exempt from global caps. Auth codes carry
  signed 5-minute state (no pending-code cache).

**Static client (clients without DCR, e.g. Google custom MCP connector):**

```bash
export UNITARES_OAUTH_STATIC_CLIENT_ID="$(python3 -c 'import secrets; print("unitares_" + secrets.token_hex(12))')"
export UNITARES_OAUTH_STATIC_CLIENT_SECRET="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
export UNITARES_OAUTH_STATIC_REDIRECT_URIS="<redirect URI the connector shows>"
```

- All three variables are required together; incomplete config fails OAuth
  startup (`503`). Loaded from env on each start (not stored in DB, so secret
  rotation applies on restart; tokens persist). Accepts `client_secret_post` or
  HTTP Basic.
- **Static-only allowances:** Missing PKCE gets a server-derived secret-bound
  PKCE pair (redemption still needs the secret; client PKCE is untouched).
  Scopes beyond `mcp:tools` are narrowed rather than rejected on sign-in and
  refresh.
- **Sharing one static client:** Comma-separate redirect URIs and reuse the
  ID/secret (e.g. Claude.ai advanced settings). Shared connectors share
  `oauth:<client_id>` attribution; if revocation is enabled (unmounted by
  default), revoking an access token blocks refreshes for all connectors on
  that client across restarts (existing access tokens live up to 1h), while
  revoking a refresh token ends only that one. Use managed clients or DCR for
  isolation.

**Dynamic Client Registration (bounded enrollment window):**

`UNITARES_OAUTH_DYNAMIC_REGISTRATION` and `UNITARES_OAUTH_AUTO_APPROVE` both
default to `false`. Put all `UNITARES_OAUTH_*` variables in the LaunchAgent
plist or process environment (read at import, before `~/.env.mcp` loads).

1. Temporarily enable both for DCR clients (e.g. Claude.ai with blank
   ID/secret):
   ```bash
   export UNITARES_OAUTH_DYNAMIC_REGISTRATION=true
   export UNITARES_OAUTH_AUTO_APPROVE=true
   ```
   While both are `true`, any reachable caller can register and mint a token
   (`POST /register` alone writes nothing to DB; completing sign-in persists
   client + tokens to `core.oauth_state`). Opening DCR without auto-approve
   warns because new clients cannot finish sign-in.
2. Restart, enroll the connector, then set both back to `false` and restart
   (startup logs both flags).
3. Closing them stops *new* enrollments only; enrolled DCR clients stay
   admitted and renew for 30 days on each token issuance (idle >30 days must
   re-enroll).

**`[OAUTH]` logging:** Each `GET`/`POST` to `/authorize` or `/token` logs one
`[OAUTH]` line (client, PKCE/scope facts, status, OAuth error) with no secrets,
codes, tokens, userinfo, or query strings (raw HTTP access logs, if enabled,
record `GET /authorize` queries verbatim). CORS/HEAD are skipped; bodies >64
KiB log unparsed. Two 60/min budgets cap output (static client ID vs all
others, logging drop counts; note the static client ID is public).

**Evict all OAuth clients and tokens:** Stop the server first (live deletes are
overwritten from memory), delete `core.oauth_state` (and legacy
`unitares:oauth:*` keys if Redis is enabled — never truncate other tables or
flush Redis), then start ([cutover runbook](../operations/redis-retirement-soak-runbook.md)).
Under launchd, run `bootout` and `bootstrap` as separate commands:

```bash
launchctl bootout gui/$(id -u)/com.unitares.governance-mcp
psql "$DB_POSTGRES_URL" -c "DELETE FROM core.oauth_state;"
# If Redis is enabled and may still hold legacy cutover keys:
R="${REDIS_URL:-redis://localhost:6379/0}"
redis-cli -u "$R" --scan --pattern 'unitares:oauth:*' | xargs -r redis-cli -u "$R" del
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.unitares.governance-mcp.plist
```

### 3. Split public OAuth listener (`UNITARES_OAUTH_PUBLIC_PORT`)

By default OAuth gates `/mcp` on every request, blocking local clients that do
not speak OAuth. Give the public tunnel its own loopback-only OAuth listener:

```bash
export UNITARES_OAUTH_PUBLIC_PORT=8772   # binds 127.0.0.1:8772 only
```

Point tunnel ingress at `http://127.0.0.1:8772` (explicit IPv4, not
`localhost`).

> **Migration order:** Repoint the tunnel *before* restarting with
> `UNITARES_OAUTH_PUBLIC_PORT`. A tunnel still pointed at the main port becomes
> ungated immediately on restart (until restart, the repointed tunnel simply
> gets connection refused).

Listener identity comes from the accepting socket (unforgeable via `Host`,
peer address, or forwarding headers). In split mode:

- **Main listener:** Not OAuth-gated (presented OAuth tokens are still checked
  for attribution; bad tokens are ignored). Startup warns if bound beyond
  loopback (`--host` or `UNITARES_BIND_ALL_INTERFACES=1`) with no bearer
  allowlist.
- **Public listener:** OAuth-gated; REST routes reached through it never
  receive the trusted-network bypass.
- **Bearer allowlist:** `UNITARES_MCP_BEARER_TOKENS` stays global across both
  listeners.

| Condition | Behavior |
|---|---|
| Invalid `UNITARES_OAUTH_PUBLIC_PORT` or bind fails (in use / equals main port) | Logs error; OAuth gates every request on the main listener. |
| OAuth setup fails (e.g. incomplete static client, reserved prefix) | Public listener answers `503 auth_unavailable`; main listener still serves (unless `UNITARES_OAUTH_REQUIRED=1`). |
| OAuth setup fails *and* public port cannot bind | Every `/mcp` request answers `503`. |
| `UNITARES_OAUTH_REQUIRED=1` + public port + no bearer allowlist | Refuses to start before bootstrap (running predecessor untouched). `UNITARES_OAUTH_REQUIRED` is read at import (process env/plist); bearer allowlist is read in `main()` after `~/.env.mcp`. |

### 4. Sanity check from outside

Restart after changing any setting, then verify:

```bash
curl -i https://gov.example.org/mcp -H 'Accept: text/event-stream'
# 401 -> auth gate active (expected without a bearer/OAuth token)
# 421 -> Host missing from UNITARES_MCP_ALLOWED_HOSTS
# 403 -> Origin rejected by UNITARES_MCP_ALLOWED_ORIGINS
```

### When nothing can connect

Diagnose the gate before changing credentials:

```bash
python3 scripts/dev/unitares_doctor.py --mode operator
```

`mcp_route_gate` probes the local listener with the public `Host` and identifies
which gate closed. Set `UNITARES_DOCTOR_PUBLIC_URL` when the public authority
differs from `UNITARES_OAUTH_ISSUER_URL` (skips rather than guesses if neither
is set). When `UNITARES_OAUTH_PUBLIC_PORT` is exported in the doctor shell and
its `/health` matches the main listener's process, the doctor probes the public
port; otherwise it probes the main listener.

Because auth runs ahead of the `Host` check, an anonymous probe stops at `401`
and reports inconclusive. Export a valid `UNITARES_MCP_BEARER_TOKENS` value in
the doctor shell so it reaches the `Host` check; on an OAuth-only host, verify
`UNITARES_MCP_ALLOWED_HOSTS` manually.

**Lockout traps and break-glass rules:**

- **A healthy server can still return 421.** DNS-rebinding protection checks
  `Host` on `/mcp`, `/mcp/` and the MCP mode paths. `/health` can still return
  `200`. Add both `host` and `host:port` (or `host:*`) to `UNITARES_MCP_ALLOWED_HOSTS`.
- **Keep a bearer break-glass:** `UNITARES_MCP_BEARER_TOKENS` is independent of
  OAuth and reopens `/mcp` even if OAuth fails to start.
- **No loopback or UDS bypass on `/mcp`:** `check_mcp_bearer` authenticates
  every `/mcp` request (TCP and UDS). Loopback / RFC1918 /
  `UNITARES_TRUSTED_NETWORKS` bypass applies to REST only, and setting
  `UNITARES_MCP_BEARER_TOKENS` enables REST strict mode (`UNITARES_REST_STRICT=0`
  restores the REST bypass).
- **Stuck OAuth state:** Restarting keeps `core.oauth_state` (and legacy Redis
  fallback); use the stop → delete → start procedure above. The revocation
  endpoint is unmounted by default — use Dashboard **Disable** for managed
  connectors.
- **Fail-closed modes (`503` vs `UNITARES_OAUTH_REQUIRED=1`):** OAuth setup
  failure closes `/mcp` with `503 auth_unavailable` while `/health*`, `/v1`,
  websocket, dashboard, and UDS stay up (a bearer token reopens `/mcp`).
  `UNITARES_OAUTH_REQUIRED=1` (import-time process env/plist; satisfied by
  OAuth *or* bearer) refuses process startup before binding if `/mcp` would be
  ungated — weigh this against route-scoped `503`, because launchd respawns
  every 10s indefinitely while gateway `:8768/health` stays hardcoded `ok`.
