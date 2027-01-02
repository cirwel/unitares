# 3 · Running the server

[← Installation](02-install.md) · [Manual index](README.md) · [Next: Integrating agents →](04-integrating-agents.md)

This chapter describes a build from current source. For a packaged install,
[check your version](02-install.md#what-your-version-supports) before using
file claims or changing search settings.

## 3.1 Starting it

```bash
python src/mcp_server.py --port 8767
```

Look for `Uvicorn running on http://127.0.0.1:8767`. Under Docker,
`docker compose up -d --wait` starts the stack; `./scripts/unitares` wraps
common Compose operations (`start`, `stop` without removing containers,
`logs [service]`, read-only `status`/`health`/`diag`, `model` in
[Choose a model](02-install.md#choose-a-model-optional), `update` in
[Updates and backups](06-operating.md#67-updates-and-backups), and `help`).

**Loopback only by default (`127.0.0.1`).** Network exposure requires explicit
opt-in ([§3.5](#35-exposing-beyond-loopback)). Defaults assume a single trusted
operator network; multi-tenant or public setups require stricter auth
([`SCOPE_AND_THREAT_MODEL.md`](../SCOPE_AND_THREAT_MODEL.md#scope-and-threat-model)).

## 3.2 Ports and services

All services bind loopback by default. Full map:
[`../operations/DEFINITIVE_PORTS.md`](../operations/DEFINITIVE_PORTS.md).

| Service | Port | Endpoint(s) | Purpose |
|---|---|---|---|
| Governance MCP | `8767` | `/mcp/` (Streamable HTTP), `/v1/tools/call` (REST), `/dashboard`, `/health` | Primary agent surface — check-ins, queries, verdicts |
| Gateway MCP | `8768` | `/mcp/` | Reduced surface for weak external clients (optional; not started by Compose) |
| Lease plane | `8788` | `/v1/lease/*`, `/v1/effects`, `/v1/dialectic/*`, `/v1/msg/*` (bearer-auth, fail-closed); open `GET /health` | Elixir/OTP coordination for single-writer surfaces and governed effects |
| PostgreSQL | `5432` | `postgresql://…/governance` | Canonical durable store — source of truth for identities, session bindings, onboard pins, identity anchors, OAuth state, cooldowns, findings, dialectic, and check-ins |
| Redis | `6379` | `redis://…/0` | Optional opt-in acceleration cache (off by default; Compose: set `REDIS_URL=redis://redis:6379/0` in `.env` and start with `docker compose --profile redis up -d` or `COMPOSE_PROFILES=redis`; native/Homebrew: set `REDIS_URL=redis://127.0.0.1:6379/0` or `REDIS_ENABLED=1`) |

**Upgrading an existing Compose deployment:** `./scripts/unitares update` automatically quiesces writers, applies migrations, and runs a two-phase migration (`scripts/migration/migrate_redis_to_postgres.py`) against any pre-existing `redis` container — copying live keys into PostgreSQL before cutover so pre-start and image-build failures revert those PostgreSQL copies and roll back cleanly leaving Redis intact (while post-start failures after the upgraded server launches fence automatic rollback to avoid resurrecting consumed OAuth tokens and require forward recovery), then pruning migrated keys and stopping optional Redis once the upgraded stack is healthy (or reconciling without pruning if Redis stays attached). If you upgrade manually (`git pull && docker compose up -d`), **stop `governance-mcp` first** (keeping PostgreSQL and Redis up so OAuth refresh rotations cannot race the scan), apply migrations, and run `docker compose run --rm --no-deps -v "$PWD/scripts/migration/migrate_redis_to_postgres.py:/tmp/migrate_redis_to_postgres.py:ro" -e REDIS_URL=redis://redis:6379/0 governance-mcp python3 /tmp/migrate_redis_to_postgres.py --delete-migrated`, then stop/remove the retired `redis` container (`docker compose --profile redis stop redis && docker compose --profile redis rm -f redis`) and remove its emptied `redis-data` volume (check via `docker volume ls --filter name=redis-data`, then `docker volume rm <project>_redis-data` — `./scripts/unitares start`/`update` intentionally fails closed if an unretired `redis-data` volume remains without a `redis-retired` stamp) before starting the upgraded server. Even if keeping Redis attached during a rolling cutover (`REDIS_URL=redis://redis:6379/0` in `.env` + `docker compose --profile redis up -d`), manual Compose upgraders must **still** quiesce writers, apply migrations, and run that pre-start reconciliation pass **without** `--delete-migrated` (adding `--prefer-redis` if pre-cutover `SHADOW=1` divergence is reported) before starting the PostgreSQL-primary server so stale PG shadow rows cannot outrank Redis on restart.

**Upgrading an existing native / Homebrew install with Redis:** **stop all UNITARES server writers first** (`brew services stop unitares` — plus `unitares-lease-plane` if running — or `launchctl bootout`) while keeping PostgreSQL and Redis up, apply database migrations, run `python3 scripts/migration/migrate_redis_to_postgres.py --redis-url redis://127.0.0.1:6379/0 --database-url "$DB_POSTGRES_URL" --delete-migrated`, then start the upgraded server (`brew services start unitares`) and stop/retire Redis. If keeping `REDIS_URL=redis://127.0.0.1:6379/0` in `native.env`/`.env` during a rolling cutover, **still** quiesce writers, apply migrations, and run that pre-start reconciliation pass **without** `--delete-migrated` (adding `--prefer-redis` if pre-cutover `SHADOW=1` divergence is reported) before starting the PostgreSQL-primary server.

## 3.3 Transports — three ways to call it

| Endpoint | Transport | Use case |
|---|---|---|
| `/mcp/` | Streamable HTTP | MCP clients (Claude Code, Codex, Hermes; stdio-only clients via bridge) |
| `/v1/tools/call` | REST POST | CLI, scripts, non-MCP clients |
| `/dashboard` | HTTP | Web dashboard |
| `/health`, `/health/live`, `/health/ready` | HTTP | Health probes (Compose healthcheck uses `/health/ready`) |
| `/health/deep` | HTTP | Component-level health; gated like a data route, reported by `update` |

REST call shape (any tool):

```bash
curl -s -X POST http://127.0.0.1:8767/v1/tools/call \
  -H 'Content-Type: application/json' \
  -d '{"name":"<tool_name>","arguments":{ ... }}'
```

Client setup (Claude Code, Codex, Claude Desktop, others):
[Connecting a client](../integration/MCP_CLIENTS.md).

## 3.4 The dashboard

Open `http://127.0.0.1:8767/dashboard` (or `/`). It reads REST endpoints (and
`/v1/tools/call`) using a passkey session or `UNITARES_HTTP_API_TOKEN`, and
marks unavailable live data (offline previews can show a bundled snapshot):

- **Overview** — activity cards (recent check-ins, verdicts, dialectic,
  discoveries, system health), latest check-in readout, and an agent feed; a
  resident strip appears only when residents are configured.
- **EISV / Risk / Security** — fleet and per-agent time-series charts, risk
  trends, and passkey/session management.
- **Agents** — searchable read-only table (lifecycle, metrics, trust tier,
  lineage/supersession); archive, resume, and review actions go through MCP or
  CLI.
- **Discoveries / Dialectic** — knowledge-graph entries and peer-review
  sessions.
- **Activity** — active file claim counts and a live timeline of check-ins,
  verdicts, and lifecycle events. To see files, holders, reasons, and expiry
  times, sign in with a passkey or enter a configured operator token in
  Security (a fresh install sets up neither credential).
- **Extensions** — deployment-specific tabs loaded from
  `UNITARES_DASHBOARD_EXT_DIR` ([`dashboard/EXTENSIONS.md`](../../dashboard/EXTENSIONS.md)).
- **Phase space (`/phase`)** — live E/I particles, basin contours, and flow
  field.

Updates stream over `/ws/eisv` with 10-second polling fallback. Without a
passkey when `UNITARES_HTTP_API_TOKEN` is set, store the token in
`localStorage.unitares_api_token` (sent via `Authorization` on REST and
`Sec-WebSocket-Protocol` on WebSocket, never in WS URLs). A one-time
`?token=<token>` page load stores and scrubs the query param, though that first
request line still carried it. Minting a passkey enrollment code on Security
requires `UNITARES_OPERATOR_TOKENS` (`X-Unitares-Operator`). Details:
[`dashboard/README.md`](../../dashboard/README.md).

## 3.5 Exposing beyond loopback

Leaving `127.0.0.1` requires both host/origin allowlists and auth.

### LAN

```bash
export UNITARES_BIND_ALL_INTERFACES=1
export UNITARES_MCP_ALLOWED_HOSTS="<your-lan-ip>:*,<your-hostname>.local"
export UNITARES_MCP_ALLOWED_ORIGINS="http://<your-lan-ip>:*"
python src/mcp_server.py --port 8767
```

### Public host / remote connector (Claude.ai, Perplexity, …)

1. **Host/Origin allowlist (DNS-rebinding protection, on by default).**
   `make_streamable_mcp_asgi` (`src/services/mcp_transport_service.py`) runs
   `authorize_mcp_request` before SDK `Host` validation, so uncredentialed
   requests stop at **401** without probing the allowlist. Authenticated
   requests get **421** for an un-allowlisted `Host` and **403** for a rejected
   `Origin`. List both bare host and `:*`:

   ```bash
   export UNITARES_BIND_ALL_INTERFACES=1
   export UNITARES_MCP_ALLOWED_HOSTS="gov.example.org,gov.example.org:*"
   export UNITARES_MCP_ALLOWED_ORIGINS="https://gov.example.org"
   ```

2. **Authentication** — never leave a public connector on "none":

   ```bash
   export UNITARES_MCP_BEARER_TOKENS="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
   ```

   Comma-separated tokens allow overlap during rotation (re-read on restart).
   For OAuth 2.1, set `UNITARES_OAUTH_ISSUER_URL`
   ([`../integration/REMOTE_CONNECTORS.md`](../integration/REMOTE_CONNECTORS.md#remote-connectors-hosted-claudeai-perplexity-etc),
   `src/oauth_provider.py`); override the resource URL with
   `UNITARES_OAUTH_RESOURCE_URL` if proxied under a different path, and set
   `UNITARES_OAUTH_PUBLIC_PORT` to isolate OAuth on a separate loopback
   listener so local non-OAuth clients keep `/mcp`. Dynamic registration and
   auto-approval stay closed by default; prefer a static client, or temporarily
   set `UNITARES_OAUTH_DYNAMIC_REGISTRATION=true` and
   `UNITARES_OAUTH_AUTO_APPROVE=true` only during a bounded enrollment window,
   then disable and restart.

Restart and verify externally:

```bash
curl -i https://gov.example.org/mcp/ -H 'Accept: text/event-stream'
# 401 → auth gate on (Host check runs only after auth).
# With valid credentials: 421 → Host not allowlisted, 403 → Origin rejected.
```

## 3.6 Key environment variables

| Variable | Effect |
|---|---|
| `DB_POSTGRES_URL` | PostgreSQL DSN (sole database backend) |
| `UNITARES_KNOWLEDGE_BACKEND` | `postgres` (canonical backend everywhere: findings, SQL discovery edges, FTS, semantic search, `superseded_by`); legacy `age` is a deprecated 1-release alias |
| `UNITARES_EMBEDDING_RUNTIME` | `numpy` (default on Compose, Homebrew, Glama, `uvx`: pure-NumPy `all-MiniLM-L6-v2` without PyTorch/`pgvector`), `none` (FTS-only), or unset (`sentence-transformers` + optional `pgvector`, e.g. `docker-compose.full.yml` with `bge-m3`) |
| `UNITARES_BIND_ALL_INTERFACES` / `UNITARES_MCP_HOST` | Bind beyond loopback |
| `UNITARES_MCP_ALLOWED_HOSTS` / `UNITARES_MCP_ALLOWED_ORIGINS` | Host/Origin allowlists |
| `UNITARES_MCP_BEARER_TOKENS` | Comma-separated bearer tokens (supports overlap rotation on restart) |
| `UNITARES_OAUTH_ISSUER_URL` | Enable OAuth 2.1 / DCR |
| `UNITARES_OAUTH_RESOURCE_URL` | Optional OAuth protected-resource URL override (defaults to `<issuer>/mcp`) |
<<<<<<< HEAD
| `UNITARES_OAUTH_PUBLIC_PORT` | Confine OAuth to a separate loopback listener, so local non-OAuth clients keep `/mcp` |
| `UNITARES_OAUTH_DYNAMIC_REGISTRATION` | Open dynamic client registration deliberately (`false` by default) |
| `UNITARES_OAUTH_AUTO_APPROVE` | Approve newly registered dynamic clients during a bounded enrollment window (`false` by default) |
| `UNITARES_TRUSTED_NETWORKS` | Extra CIDRs whose callers skip REST auth, added to the built-in loopback and private RFC1918 ranges |
| `REDIS_URL` | Optional Redis URL (setting it opts into the Redis acceleration cache unless `REDIS_ENABLED=0`; under Compose use `redis://redis:6379/0` together with `--profile redis` / `COMPOSE_PROFILES=redis`, and natively use `redis://127.0.0.1:6379/0` or `REDIS_ENABLED=1`) |
| `UNITARES_TOOL_ADVERTISEMENT` | `progressive` (default, small initial `tools/list`) or `full` |
=======
| `UNITARES_OAUTH_PUBLIC_PORT` | Isolate OAuth on a separate loopback listener so local clients keep `/mcp` |
| `UNITARES_OAUTH_DYNAMIC_REGISTRATION` | Opt in to dynamic client registration (`false` by default) |
| `UNITARES_OAUTH_AUTO_APPROVE` | Auto-approve newly registered dynamic clients during bounded enrollment (`false` by default) |
| `UNITARES_TRUSTED_NETWORKS` | Extra CIDRs skipping REST auth (added to loopback and RFC1918) |
| `REDIS_URL` | Redis URL (default `redis://localhost:6379/0`) |
| `UNITARES_TOOL_ADVERTISEMENT` | `progressive` (default, compact initial `tools/list`) or `full` |
>>>>>>> origin/master
| `UNITARES_HTTP_API_TOKEN` / `UNITARES_OPERATOR_TOKENS` | Dashboard read / operator-write tokens |
| `UNITARES_HTTP_AGENT_TOKENS` | Comma-separated per-agent scoped tokens (`<agent_uuid>:sha256:<hex>[:<scope1+scope2>]`) for `/v1/tools/call` and `/api/findings`. Omitted scopes default to `checkin` (`process_agent_update`); optional scopes add `outcome` (`outcome_event`), `knowledge_store` (direct `/v1/tools/call` naming `knowledge` with flat `action="store"` arguments — `use_tool` is excluded by the allowlist — restricted to append-only non-permanent low/medium-severity entries), and `findings` (`POST /api/findings`, stamping server-verified `provenance_verified=true` and `verified_actor_agent_uuid`). Enforces strict argument allowlists on `outcome`/`knowledge_store` and flat top-level arguments with explicit body `client_session_id` (wrapper keys and `X-Session-ID`-only injection are refused); `findings`-only tokens cannot call `/v1/tools/call`. Stores digests only; any malformed entry disables all tokens ([`src/http_agent_tokens.py`](../../src/http_agent_tokens.py)) |
| `UNITARES_RESIDENTS` | Configured resident agent set |
| `UNITARES_MODEL_BASE_URL` / `UNITARES_MODEL_ID` | OpenAI-compatible endpoint (`/v1` included) and default model ID for `consult` and the local reviewer; removed v3.3.0 names (`UNITARES_OLLAMA_BASE`, `UNITARES_OLLAMA_BASE_URL`, `UNITARES_LLM_MODEL`) are ignored ([Choose a model](02-install.md#choose-a-model-optional)) |

### Search and retrieval flags

Fresh builds from this source use `postgres` with `UNITARES_EMBEDDING_RUNTIME=numpy`
(pure-NumPy `all-MiniLM-L6-v2` + PostgreSQL FTS; pass `search_mode="fts"` to
force FTS or set `UNITARES_EMBEDDING_RUNTIME=none`). For multilingual `bge-m3`
with `pgvector` HNSW and hybrid fusion, overlay `docker-compose.full.yml` or
install `pip install -e ".[embeddings]"`.

| Variable | Effect |
|---|---|
| `UNITARES_KNOWLEDGE_BACKEND` | `postgres` (canonical default; `age` is a deprecated alias) storing findings, tags, and edges (`related`, `responds_to`, `supersedes`) in `knowledge.discoveries`, `knowledge.discovery_tags`, and `knowledge.discovery_edges` without Apache AGE |
| `UNITARES_EMBEDDING_RUNTIME` | `numpy` (pure-NumPy MiniLM over plain PostgreSQL), `none` (FTS-only), or unset (`sentence-transformers` + optional `pgvector`) |
| `UNITARES_EMBEDDING_MODEL` | `sentence-transformers` model when `UNITARES_EMBEDDING_RUNTIME` is unset (e.g. `bge-m3`; unset uses `minilm`, keeping semantic search on) |
| `UNITARES_ENABLE_HYBRID` | `1` enables reciprocal-rank fusion of semantic + FTS results (on for local installs with MiniLM, off in base Compose) |
| `UNITARES_ENABLE_RERANKER` | `1` cross-encoder re-scoring via `UNITARES_RERANKER_MODEL` (off by default; needs `sentence-transformers`) |
| `UNITARES_ENABLE_RELATED_EXPANSION` | Off by default; leave off. Expands results via stored `related_to` tag-overlap links, creating a link-count feedback loop (see `related_expansion_enabled` in `src/retrieval.py`). Deprecated alias `UNITARES_ENABLE_GRAPH_EXPANSION` is still read when unset |

The graph tracks authorship and supersession only — it is not an entity/fact
graph, and search does not traverse its edges.

## 3.7 Run at login (macOS LaunchAgent)

Render the shipped plist template with local paths and generated secrets:

```bash
sed -e "s|/PATH/TO/UNITARES|$PWD|g" \
    -e "s|/PATH/TO/PYTHON3|$PWD/.venv/bin/python|g" \
    -e "s|/YOUR/HOME|$HOME|g" \
    -e "s|GENERATE_YOUR_OWN_TOKEN|$(openssl rand -hex 32)|g" \
    -e "s|GENERATE_YOUR_OWN_SECRET|$(openssl rand -hex 32)|g" \
    scripts/ops/com.unitares.governance-mcp.plist \
    > ~/Library/LaunchAgents/com.unitares.governance-mcp.plist
launchctl load ~/Library/LaunchAgents/com.unitares.governance-mcp.plist
launchctl list | grep unitares
```

The template sets `UNITARES_BIND_ALL_INTERFACES=0` and passes no `--host`, so
the rendered plist binds `127.0.0.1` — set it to `1` (or set
`UNITARES_MCP_HOST`) only for direct LAN clients, not local tunnels/proxies
(`default_listen_host` in `src/mcp_listen_config.py`). Its `DB_POSTGRES_URL`
specifies the `postgres` role and password rather than a trust-auth DSN.

## 3.8 Parts you can switch on or off

The Docker quickstart built from this checkout runs the server, PostgreSQL (`pgcrypto` and `pg_trgm`
required, optional `pgvector`; Apache AGE retired), Redis, the lease plane, and
pure-NumPy MiniLM search (`UNITARES_EMBEDDING_RUNTIME=numpy`). Heavier or
decision-changing parts stay off by default.

Compose reads `.env` only for variables already passed through in
`docker-compose.yml` (knowledge backend, `consult` model, lease attestation).
Pass any other variable via `docker-compose.override.yml`:

```yaml
services:
  governance-mcp:
    environment:
      UNITARES_ENABLE_RERANKER: "1"
```

Recreate with `docker compose up -d governance-mcp` (add `--build` when the
image changes). Explicit `-f` or `COMPOSE_FILE` disables the automatic override
file, so list all three when combining overlays:
`COMPOSE_FILE=docker-compose.yml:docker-compose.full.yml:docker-compose.override.yml`.

To build and enable `bge-m3` semantic search + hybrid RRF:

```bash
docker compose -f docker-compose.yml -f docker-compose.full.yml up -d --wait --build
```

Pass both `-f` files on later commands or set
`COMPOSE_FILE=docker-compose.yml:docker-compose.full.yml` in `.env` (see the
overlay header for one-time re-embedding). Search flags:
[§3.6](#search-and-retrieval-flags).

| Capability | Quickstart default | How to enable | Without it | Source |
|---|---|---|---|---|
| Semantic search (`bge-m3` + hybrid) | Pure-NumPy MiniLM on (`UNITARES_EMBEDDING_RUNTIME=numpy`); `bge-m3` and hybrid RRF off | `docker-compose.full.yml` (`INSTALL_EMBEDDINGS=1`, unset `UNITARES_EMBEDDING_RUNTIME`, `UNITARES_EMBEDDING_MODEL=bge-m3`, `UNITARES_ENABLE_HYBRID=1`). Backfill prior findings with `scripts/migration/reembed_corpus.py --only-missing` | Pure-NumPy MiniLM still serves semantic search; `bge-m3` + hybrid adds multilingual vectors and RRF | `requirements/docker.txt`; `src/local_embedding_model.py`; `src/embeddings.py`; `src/storage/knowledge_graph_postgres.py` |
| Model for `consult` and local reviewer | None | `UNITARES_MODEL_BASE_URL` + `UNITARES_MODEL_ID` ([Choose a model](02-install.md#choose-a-model-optional)) or `./scripts/unitares model` | `consult` returns `MODEL_NOT_CONFIGURED`; `request_review` waits for a peer or operator | `docker-compose.yml`; `UNITARES_MODEL_BASE_URL`, `UNITARES_MODEL_ID` |
| CLI hosts (`consult(effort='thorough')`, legacy `delegate_inference`) | Unavailable (no CLI tools or agent orchestrator in Compose) | Source install ([steps](../guides/CONSULT.md#turn-it-on)): run agent orchestrator, set `UNITARES_HOST_ADAPTER_ENABLED=1`, `AGENT_ORCHESTRATOR_BEARER_TOKEN`, and an authenticated Codex, Claude, Antigravity, Hermes, Muse, Grok (or `cursor_sdk` Python), or OpenCode CLI | Calls fail as unconfigured (`list_inference_hosts` reports `extensions.agent_orchestrator`) | `src/mcp_handlers/support/inference_registry.py`; `UNITARES_HOST_ADAPTER_ENABLED` |
| Orchestrated / cross-family dialectic review | Off (in-process only) | `UNITARES_DIALECTIC_ORCHESTRATED_REVIEW=1` + `AGENT_ORCHESTRATOR_URL` + `UNITARES_DIALECTIC_REVIEWER_HOST` (or `_HOSTS`) | Uses in-process reviewer or peers; dispatch failure falls back in-process | `src/mcp_handlers/dialectic/orchestrator_dispatch.py` (`orchestrated_review_enabled`); `UNITARES_DIALECTIC_ORCHESTRATED_REVIEW` |
| Lease-holder attestations (Ed25519) | On with published dev seed and issuer `unitares-local` | Set `UNITARES_LEASE_ATTESTATION_SIGNING_KEY`, `UNITARES_LEASE_ATTESTATION_ISSUER`, and `UNITARES_LEASE_TRUSTED_ISSUERS` ([§6.3](06-operating.md#63-security-posture)) | Published seed is loopback-only; anyone with `docker-compose.yml` can sign accepted attestations | `docker-compose.yml`; `docs/DEPLOYMENT_SECURITY.md`; `UNITARES_LEASE_ATTESTATION_SIGNING_KEY` |
| Grounded E/I/S shadow | Off | `UNITARES_GROUNDING_SHADOW=1` | No `grounding_shadow` comparison audit events | `config/governance_config.py`; `UNITARES_GROUNDING_SHADOW` |
| Grounded E/I/S apply | Off | `UNITARES_GROUNDING_APPLY=1` (alters E/I/S/coherence fleet-wide; wake conditions in [dormant-capability registry](../operations/dormant-capability-registry.md), Theme 6) | Canonical metrics stay on the heuristic/ODE path | `config/governance_config.py` (`grounding_apply_enabled`); `UNITARES_GROUNDING_APPLY` |
| Cold-start risk confirmation actuation | Shadow on, actuation off | `GOVERNANCE_COLD_START_RISK_CONFIRMATION_ACTUATION=true` (flag alone does not actuate until Theme 6 conditions are met; `actuation_ready=false`) | Fallback `risk_pause` actuates without waiting for adjacent evidence; shadow logs deferrals | `config/governance_config.py`; `GOVERNANCE_COLD_START_RISK_CONFIRMATION_*` |
| Verification floor | Shadow on, floor off | `GOVERNANCE_VERIFICATION_FLOOR=true` (council-gated; `docs/proposals/active/verification-weighted-verdict-v0.md`) | Verification signal stays shadow-only | `config/governance_config.py`; `src/verification_floor_shadow.py`; `GOVERNANCE_VERIFICATION_FLOOR` |

`UNITARES_PHI_TELEMETRY_ONLY` (behavioral verdict authoritative, Φ telemetry)
and `GOVERNANCE_NON_AUTHORED_COLD_START_GUARD` are on by default (turning
either off is a rollback; see registry Theme 6). Full generated catalog:
[`../FLAGS.md`](../FLAGS.md).

<a id="a-smaller-stack-the-core-profile"></a>

### Running with fewer parts

To run without Redis, leases, and EISV against the same PostgreSQL database:

```bash
docker compose -f docker-compose.yml -f docker-compose.core.yml up -d --wait
```

Add `--build` on a `master` checkout (releases through v5.0.0 disable only
Redis and leases while leaving EISV on and refusing review requests). Trade-offs:

- **No leases or agent messages** (omits the lease plane; advisory
  [file claims](02-install.md#file-claims-and-edit-leases) still use PostgreSQL
  directly).
- **No EISV** (`sync_state` stores a checkpoint receipt with no score, verdict,
  or recommendation).
- **Keyed continuity only** (passing `client_session_id` survives restarts;
  clients omitting it start over).

Identity, findings/search, reviews, outcomes, and complete exports still work.
Pin this profile in `.env` so later commands (including `./scripts/unitares update`)
keep it:

```bash
COMPOSE_FILE=docker-compose.yml:docker-compose.core.yml
```

Note that updating an existing core-profile `.env` past v5.0.0 turns EISV off
(existing history stays in PostgreSQL but stops growing). Remove `COMPOSE_FILE`
and run `docker compose up -d --wait` to restore the full stack; checkpoints
recorded with EISV off are not retroactively assessed.

#### Reference

Other docs call this the **core profile**. It sets
`UNITARES_CHECKIN_ASSESSOR=none` ([flag catalog](../FLAGS.md)), recording a
checkpoint (identity, sequence, bounded credential-scrubbed excerpt) with no
verdict, risk, margin, E/I/S/V, or policy action. The server refuses to start
with `none` under `UNITARES_POLICY_ACTUATION=enforce`. Dialectic writes go
directly to PostgreSQL without the lease plane.

| Area | Behavior in core profile |
|---|---|
| Onboard, keyed `client_session_id` resumption (PostgreSQL), lineage | Works |
| `sync_state` | Records checkpoint; receipt has no assessment |
| `record_result`, knowledge store/search, `request_review`/dialectic, `export(action='file', complete_package=true)` | Works (outcomes omit EISV snapshots; export carries checkpoints, findings, and outcomes without estimator history) |
| `check_working_state` / `self_recovery` | Works (reports identity, lifecycle, write gate, latest checkpoint; `self_recovery` decides by ownership/status without risk readings) |
| EISV-only tools (`simulate_update`, `get_thresholds`, `set_thresholds`, `config`, `cirs_protocol`, `get_trajectory_status`, `verify_trajectory_identity`, `outcome_correlation`, `calibration`, `observe` with `agent`/`compare`/`similar`/`anomalies`) and history-only export | Return `ASSESSOR_DISABLED` |
| Prediction IDs (`core.tactical_predictions`) | Stored in PostgreSQL; survive restart within TTL |
| Non-keyed session keys (`X-Session-ID`, `Mcp-Session-Id`, fingerprint pins), OAuth state, provider cooldowns | In-memory only (lost on restart) |
| Onboard pins, surface leases/messages, EISV background tasks (auto-calibration, class promotion, lineage scoring, stuck-agent recovery) | Disabled (pass `client_session_id` explicitly) |

CI's Minimal Core Matrix workflow tests this profile on every change to
`docker-compose.core.yml`. Residents, orchestrated review, governed spawn,
GitHub outcome observer, Discord bridge, dashboard extensions, and route packs
remain off (as in the default stack). Clients using the governance plugin set
`UNITARES_FILE_LEASES_ENABLED=0` and need no dev-fleet hooks. Not yet available
under Homebrew (its service script starts all four services); plain PostgreSQL
without Apache AGE is standard across all install methods.

## 3.9 Model settings

Configuring a model enables `consult` and the in-process local dialectic
reviewer (which drafts an antithesis and proposed synthesis when no peer claims
`request_review`). Without one, `consult` answers "Standard advisory
consultation is unavailable" (`MODEL_NOT_CONFIGURED`, or
`MODEL_PROVIDER_UNAVAILABLE` if unreachable) and `request_review` waits for a
peer or operator — also the fallback on self-recusal, review timeout, or
non-approving synthesis.

This single OpenAI-compatible endpoint is all a default install uses. The CLI
thorough lane (`consult(effort='thorough')` and `delegate_inference`, under
`extensions.agent_orchestrator` in `list_inference_hosts`) requires a source
install plus the BEAM agent orchestrator ([§3.8](#38-parts-you-can-switch-on-or-off),
[Ask another model](../guides/CONSULT.md#turn-it-on)).

| Setting | Meaning | Default |
|---|---|---|
| `UNITARES_MODEL_BASE_URL` | OpenAI-compatible server base URL (`/v1` included) | Explicit model calls fall back to `http://localhost:11434/v1`; set explicitly to allow auto-selecting a sole served model |
| `UNITARES_MODEL_ID` | Default model ID when caller omits `model=` | None (`consult(model=...)` picks explicitly, else uses default or sole model at an explicit endpoint, else `MODEL_NOT_CONFIGURED`) |

Tested with Ollama; vLLM, LM Studio, and llama.cpp work the same way (bare URLs
append `/v1`; API-key-protected servers are not supported yet). Run the
interactive picker once a model server is up:

```bash
./scripts/unitares model
```

It queries `GET {base}/models`, updates `.env`, rebuilds, and verifies
reachability (`--base-url` targets another server; `--no-docker` prints
settings for Homebrew's `$(brew --prefix)/etc/unitares/native.env` or source
installs). With local inference configured,
`consult(effort='thorough', allow_degraded=True)` falls back to local standard
advice when the thorough lane is unavailable (`allow_degraded` defaults to
false and never grants cloud access).

Manual Docker configuration against host Ollama:

```bash
ollama pull <your-model>
cat >> .env <<'EOF'
UNITARES_MODEL_BASE_URL=http://host.docker.internal:11434/v1
UNITARES_MODEL_ID=<your-model>
EOF
docker compose up -d --build governance-mcp
```

Containers reach the host via `host.docker.internal` (on Linux, set
`OLLAMA_HOST=0.0.0.0` and restrict port `11434` to the Docker bridge). Always
pass `--build` when enabling a model on an existing stack. Legacy
`UNITARES_OLLAMA_BASE`, `UNITARES_OLLAMA_BASE_URL`, and `UNITARES_LLM_MODEL`
were removed in v3.3.0 and are silently ignored — rename them in `.env` or your
LaunchAgent plist (`./scripts/unitares model` updates `.env` only).

**Where the prompt goes.** `consult` (and deprecated `call_model`, kept at
least through 2026-12-02) default to `privacy='local'`; the in-process
reviewer, check-in coaching, and knowledge synthesis are always local. Local
classification checks the URL only, never DNS:

- **IPs:** loopback, RFC 1918 private ranges, or `UNITARES_TRUSTED_NETWORKS`
  (e.g. `100.64.0.0/10` for Tailscale or IPv6 ULA; on source installs this also
  exempts that CIDR from REST auth, whereas under Compose callers traverse the
  Docker bridge so it affects only model locality).
- **Hostnames:** `localhost`, `host.docker.internal`, or entries in
  `UNITARES_MODEL_LOCAL_HOSTS` (comma-separated, e.g. `vllm`, `gpu-box.lan`).
- **Override:** `UNITARES_MODEL_PRIVACY=local` or `external`.

Non-local endpoints are refused before sending with `MODEL_ENDPOINT_NOT_LOCAL`.
Pass `consult(privacy='cloud_allowed')` (or deprecated
`call_model(privacy='auto')`) to permit external endpoints.

---

[← Installation](02-install.md) · [Manual index](README.md) · [Next: Integrating agents →](04-integrating-agents.md)
