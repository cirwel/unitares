# 3 · Running the server

[← Installation](02-install.md) · [Manual index](README.md) · [Next: Integrating agents →](04-integrating-agents.md)

## 3.1 Starting it

```bash
python src/mcp_server.py --port 8767
```

Within a few seconds you should see a log line ending like `Uvicorn running on http://127.0.0.1:8767`. Under Docker, `docker compose up -d --wait` starts it for you.

From a Docker checkout, `./scripts/unitares` wraps the same steps: `start` and `stop` start and stop the stack's containers (`stop` does not remove them), and `logs [service]` follows a service's log (the governance server by default). `status`, `health` and `diag` are read-only checks; `./scripts/unitares help` lists the rest. The same script picks the model (`model`, see [Choose a model](02-install.md#choose-a-model-optional)) and moves the install to a new release (`update`, see [Updates and backups](06-operating.md#67-updates-and-backups)).

**The server binds to `127.0.0.1` only by default** — it is not reachable from your LAN until you opt in (see [§3.5](#35-exposing-beyond-loopback)). That default is intentional: it assumes a single trusted operator network, and multi-tenant or internet-facing use needs a harder auth posture (see [`SCOPE_AND_THREAT_MODEL.md`](../SCOPE_AND_THREAT_MODEL.md#scope-and-threat-model)).

## 3.2 Ports and services

A full UNITARES deployment is several bound services. All bind loopback by default.

| Service | Port | Endpoint(s) | Purpose |
|---|---|---|---|
| Governance MCP | `8767` | `/mcp/` (Streamable HTTP), `/v1/tools/call` (REST), `/dashboard`, `/health` | Primary agent surface — check-ins, queries, verdicts |
| Gateway MCP | `8768` | `/mcp/` | Reduced surface for weak external clients (optional; not started by Compose) |
| Lease plane | `8788` | `/v1/lease/*`, `/v1/effects`, `/v1/dialectic/*`, `/v1/msg/*` (bearer-auth, fail-closed); open `GET /health` | Elixir/OTP coordination for single-writer surfaces and governed effects |
| PostgreSQL | `5432` | `postgresql://…/governance` | Canonical durable store — source of truth for identities, session bindings, onboard pins, identity anchors, OAuth state, cooldowns, findings, dialectic, and check-ins |
| Redis | `6379` | `redis://…/0` | Optional opt-in acceleration cache (off by default; Compose: set `REDIS_URL=redis://redis:6379/0` in `.env` and start with `docker compose --profile redis up -d` or `COMPOSE_PROFILES=redis`; native/Homebrew: set `REDIS_URL=redis://127.0.0.1:6379/0` or `REDIS_ENABLED=1`) |

**Upgrading an existing Compose deployment:** `./scripts/unitares update` automatically quiesces writers, applies migrations, and runs a two-phase migration (`scripts/migration/migrate_redis_to_postgres.py`) against any pre-existing `redis` container — copying live keys into PostgreSQL before cutover so pre-start and image-build failures revert those PostgreSQL copies and roll back cleanly leaving Redis intact (while post-start failures after the upgraded server launches fence automatic rollback to avoid resurrecting consumed OAuth tokens and require forward recovery), then pruning migrated keys and stopping optional Redis once the upgraded stack is healthy (or reconciling without pruning if Redis stays attached). If you upgrade manually (`git pull && docker compose up -d`), **stop `governance-mcp` first** (keeping PostgreSQL and Redis up so OAuth refresh rotations cannot race the scan), apply migrations, and run `docker compose run --rm --no-deps -v "$PWD/scripts/migration/migrate_redis_to_postgres.py:/tmp/migrate_redis_to_postgres.py:ro" -e REDIS_URL=redis://redis:6379/0 governance-mcp python3 /tmp/migrate_redis_to_postgres.py --delete-migrated`, then stop/remove the retired `redis` container (`docker compose --profile redis stop redis && docker compose --profile redis rm -f redis`) and remove its emptied `redis-data` volume (check via `docker volume ls --filter name=redis-data`, then `docker volume rm <project>_redis-data` — `./scripts/unitares start`/`update` intentionally fails closed if an unretired `redis-data` volume remains without a `redis-retired` stamp) before starting the upgraded server. Even if keeping Redis attached during a rolling cutover (`REDIS_URL=redis://redis:6379/0` in `.env` + `docker compose --profile redis up -d`), manual Compose upgraders must **still** quiesce writers, apply migrations, and run that pre-start reconciliation pass **without** `--delete-migrated` (adding `--prefer-redis` if pre-cutover `SHADOW=1` divergence is reported) before starting the PostgreSQL-primary server so stale PG shadow rows cannot outrank Redis on restart.

**Upgrading an existing native / Homebrew install with Redis:** **stop all UNITARES server writers first** (`brew services stop unitares` — plus `unitares-lease-plane` if running — or `launchctl bootout`) while keeping PostgreSQL and Redis up, apply database migrations, run `python3 scripts/migration/migrate_redis_to_postgres.py --redis-url redis://127.0.0.1:6379/0 --database-url "$DB_POSTGRES_URL" --delete-migrated`, then start the upgraded server (`brew services start unitares`) and stop/retire Redis. If keeping `REDIS_URL=redis://127.0.0.1:6379/0` in `native.env`/`.env` during a rolling cutover, **still** quiesce writers, apply migrations, and run that pre-start reconciliation pass **without** `--delete-migrated` (adding `--prefer-redis` if pre-cutover `SHADOW=1` divergence is reported) before starting the PostgreSQL-primary server.

Full port map: [`../operations/DEFINITIVE_PORTS.md`](../operations/DEFINITIVE_PORTS.md).

## 3.3 Transports — three ways to call it

| Endpoint | Transport | Use case |
|---|---|---|
| `/mcp/` | Streamable HTTP | MCP clients (Claude Code, Codex, Hermes, any Streamable HTTP client; stdio-only clients via bridge) |
| `/v1/tools/call` | REST POST | CLI, scripts, non-MCP clients |
| `/dashboard` | HTTP | The web dashboard |
| `/health`, `/health/live`, `/health/ready` | HTTP | Health checks (the Compose healthcheck uses `/health/ready`) |
| `/health/deep` | HTTP | Component-level health; gated like a data route, and what `update` reports |

REST call shape (any tool):

```bash
curl -s -X POST http://127.0.0.1:8767/v1/tools/call \
  -H 'Content-Type: application/json' \
  -d '{"name":"<tool_name>","arguments":{ ... }}'
```

Client-specific configuration (Claude Code, Codex, Claude Desktop, others) lives
in one place: [Connecting a client](../integration/MCP_CLIENTS.md).

## 3.4 The dashboard

Open `http://127.0.0.1:8767/dashboard` (or `/` ). It reads the server's REST endpoints (and `/v1/tools/call`) with the REST auth model (a passkey session or `UNITARES_HTTP_API_TOKEN`), shows a bundled snapshot when the server does not answer, and gives operators a human view of the fleet:

- **Overview** — agent-first cards (Agents checked in within the hour, Check-ins by verdict, Dialectic, Discoveries, System Health), then the latest check-in with its risk and EISV readout and a feed over any agent. A resident strip appears only when the deployment configures residents.
- **EISV** — fleet and per-agent time-series charts.
- **Agents** — searchable table, filterable by lifecycle, with status, metrics, trust-tier and lineage/supersession badges. The governance views are read-only; archive, resume and review requests go through the MCP tools or CLI.
- **Discoveries / Dialectic / Activity** — knowledge-graph entries, peer-review sessions, and a live timeline of check-ins, verdicts, and lifecycle events.
- **Risk / Security** — the risk trend over time, and passkey and dashboard-session management.
- **Extensions** — a deployment adds its own tabs (residents, automations and the like) from `UNITARES_DASHBOARD_EXT_DIR`; see [`dashboard/EXTENSIONS.md`](../../dashboard/EXTENSIONS.md).
- **Phase space** at `/phase` — E/I particles, basin contours, flow field, live updates.

Live updates stream over a WebSocket at `/ws/eisv`, falling back to 10-second polling of the active monitor view while the stream reconnects. If `UNITARES_HTTP_API_TOKEN` is configured and you are not signed in with a passkey, set `localStorage.unitares_api_token` in the browser console; the dashboard sends it as an `Authorization` header on REST calls and as a `Sec-WebSocket-Protocol` entry on the socket, never in a URL. The socket does not read a `?token=` query (the server logs request lines, and a tunnel or proxy sees the URL). Opening the dashboard once with `?token=<token>` still works as a handoff — the page stores it and scrubs it from the address bar — but that first request line has already carried it. Minting a passkey enrollment code on the Security tab needs an operator token (`UNITARES_OPERATOR_TOKENS`, sent as `X-Unitares-Operator`). Implementation detail: [`dashboard/README.md`](../../dashboard/README.md).

## 3.5 Exposing beyond loopback

Anything past `127.0.0.1` is an explicit operator decision. Two gates must be set or the connection fails before any tool runs.

### LAN

```bash
export UNITARES_BIND_ALL_INTERFACES=1
export UNITARES_MCP_ALLOWED_HOSTS="<your-lan-ip>:*,<your-hostname>.local"
export UNITARES_MCP_ALLOWED_ORIGINS="http://<your-lan-ip>:*"
python src/mcp_server.py --port 8767
```

### Public host / remote connector (Claude.ai, Perplexity, …)

1. **Host/Origin allowlist (DNS-rebinding protection, on by default).** A request with an un-allowlisted `Host` is rejected with **HTTP 421**, and only *after* auth: `make_streamable_mcp_asgi` in `src/services/mcp_transport_service.py` runs `authorize_mcp_request` before handing the request to the SDK session manager that validates the `Host`, so an uncredentialed client stops at 401 and learns nothing about the allowlist. (403 is an Origin rejection, not a Host one.) List both the bare host and the `:*` form:

   ```bash
   export UNITARES_BIND_ALL_INTERFACES=1
   export UNITARES_MCP_ALLOWED_HOSTS="gov.example.org,gov.example.org:*"
   export UNITARES_MCP_ALLOWED_ORIGINS="https://gov.example.org"
   ```

2. **Authentication** — a public endpoint must not run the connector's "none" option:

   ```bash
   # Simplest: a bearer token you mint yourself, then paste into the client's API-key field
   export UNITARES_MCP_BEARER_TOKENS="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
   ```

   Comma-separated values let an old and a new token overlap during a rotation; the server reads the list from its environment, so a changed list takes effect on restart. For OAuth 2.1, set `UNITARES_OAUTH_ISSUER_URL` instead (see [`../integration/REMOTE_CONNECTORS.md`](../integration/REMOTE_CONNECTORS.md#remote-connectors-hosted-claudeai-perplexity-etc) and `src/oauth_provider.py`). OAuth protects the `/mcp` resource by default; use `UNITARES_OAUTH_RESOURCE_URL` only if a proxy exposes it at a different public URL. OAuth gates `/mcp` on every request, which locks out local clients that do not speak OAuth; set `UNITARES_OAUTH_PUBLIC_PORT` to give the tunnel its own OAuth-gated loopback listener. Dynamic registration and automatic approval are closed by default. Configure a static client for ordinary use, or deliberately set both `UNITARES_OAUTH_DYNAMIC_REGISTRATION=true` and `UNITARES_OAUTH_AUTO_APPROVE=true` during a bounded enrollment window, then close them and restart.

After changing any of these, restart and sanity-check from outside:

```bash
curl -i https://gov.example.org/mcp/ -H 'Accept: text/event-stream'
# 401 → auth gate on (expected here: this request carries no bearer/OAuth access token, so the Host check never runs).
# With a valid credential: 421 → Host not allowlisted, 403 → Origin rejected.
```

## 3.6 Key environment variables

| Variable | Effect |
|---|---|
| `DB_POSTGRES_URL` | PostgreSQL DSN (PostgreSQL is the only database backend) |
| `UNITARES_KNOWLEDGE_BACKEND` | `postgres` (the sole canonical backend across Compose, Homebrew, Glama, and source installs; stores findings, SQL discovery edges, full-text search, semantic search, and `superseded_by`). Legacy `age` is accepted as a deprecated 1-release alias for `postgres` |
| `UNITARES_EMBEDDING_RUNTIME` | `numpy` (default across Compose, Homebrew, Glama, and `uvx` installs: pure-NumPy `all-MiniLM-L6-v2` semantic search with no PyTorch or `pgvector`), `none` (FTS-only), or unset (uses `sentence-transformers` + optional `pgvector` when installed, e.g. `docker-compose.full.yml` with `bge-m3`) |
| `UNITARES_BIND_ALL_INTERFACES` / `UNITARES_MCP_HOST` | Bind beyond loopback |
| `UNITARES_MCP_ALLOWED_HOSTS` / `UNITARES_MCP_ALLOWED_ORIGINS` | Host/Origin allowlists |
| `UNITARES_MCP_BEARER_TOKENS` | Bearer auth (comma-separated, so old and new tokens can overlap during a rotation) |
| `UNITARES_OAUTH_ISSUER_URL` | Enable OAuth 2.1 / DCR |
| `UNITARES_OAUTH_RESOURCE_URL` | Optional OAuth protected-resource URL override (defaults to `<issuer>/mcp`) |
| `UNITARES_OAUTH_PUBLIC_PORT` | Confine OAuth to a separate loopback listener, so local non-OAuth clients keep `/mcp` |
| `UNITARES_OAUTH_DYNAMIC_REGISTRATION` | Open dynamic client registration deliberately (`false` by default) |
| `UNITARES_OAUTH_AUTO_APPROVE` | Approve newly registered dynamic clients during a bounded enrollment window (`false` by default) |
| `UNITARES_TRUSTED_NETWORKS` | Extra CIDRs whose callers skip REST auth, added to the built-in loopback and private RFC1918 ranges |
| `REDIS_URL` | Optional Redis URL (setting it opts into the Redis acceleration cache unless `REDIS_ENABLED=0`; under Compose use `redis://redis:6379/0` together with `--profile redis` / `COMPOSE_PROFILES=redis`, and natively use `redis://127.0.0.1:6379/0` or `REDIS_ENABLED=1`) |
| `UNITARES_TOOL_ADVERTISEMENT` | `progressive` (default, small initial `tools/list`) or `full` |
| `UNITARES_HTTP_API_TOKEN` / `UNITARES_OPERATOR_TOKENS` | Dashboard read / operator-write tokens |
| `UNITARES_HTTP_AGENT_TOKENS` | Per-agent scoped tokens for a remote client on `/v1/tools/call` and `/api/findings`: `<agent_uuid>:sha256:<hex digest>[:<scope1+scope2>]` entries, comma-separated. Omitted scopes default to `checkin` (`process_agent_update`); optional scopes add `outcome` (`outcome_event`), `knowledge_store` (append-only non-permanent single `knowledge(action='store')` with low/medium severity), and `findings` (`POST /api/findings`, stamping server-verified `provenance_verified=true` and `verified_actor_agent_uuid`), with strict argument allowlists on `outcome` and `knowledge_store`. Tool calls require flat top-level arguments with explicit body `client_session_id` (wrapper keys and `X-Session-ID`-only injection are refused), and `findings`-only tokens cannot invoke `/v1/tools/call`. The server stores digests, never tokens; a malformed entry disables all of them ([`src/http_agent_tokens.py`](../../src/http_agent_tokens.py)) |
| `UNITARES_RESIDENTS` | The named resident agent set (config, not hardcoded) |
| `UNITARES_MODEL_BASE_URL` / `UNITARES_MODEL_ID` | OpenAI-compatible base URL (`/v1` included) and model id for `consult` and the local reviewer; the older `UNITARES_OLLAMA_BASE`, `UNITARES_OLLAMA_BASE_URL` and `UNITARES_LLM_MODEL` were removed in v3.3.0 and are ignored, so rename them ([Choose a model](02-install.md#choose-a-model-optional)) |

### Search and retrieval flags

All install surfaces (`uvx unitares`, Docker Compose, Homebrew, and Glama) use
the unified `postgres` knowledge backend and default to
`UNITARES_EMBEDDING_RUNTIME=numpy` for pure-NumPy `all-MiniLM-L6-v2` semantic
search plus PostgreSQL full-text search (pass `search_mode="fts"` to force
full-text, or set `UNITARES_EMBEDDING_RUNTIME=none` to disable embeddings).
For larger multilingual embeddings (`bge-m3`) with `pgvector` HNSW and hybrid
fusion, overlay `docker-compose.full.yml` or install
`pip install -e ".[embeddings]"`. Hybrid fusion, reranking and related-finding
expansion are opt-in.

| Variable | Effect |
|---|---|
| `UNITARES_KNOWLEDGE_BACKEND` | `postgres` (canonical default everywhere; legacy `age` is a deprecated 1-release alias routed to `postgres`). Stores findings, tags, and relational discovery edges (`related`, `responds_to`, `supersedes`) in PostgreSQL tables (`knowledge.discoveries`, `knowledge.discovery_tags`, `knowledge.discovery_edges`), serving full-text search, semantic search, response chains, and `superseded_by` without Apache AGE. |
| `UNITARES_EMBEDDING_RUNTIME` | `numpy` enables pure-NumPy local MiniLM embeddings over plain PostgreSQL; `none` forces FTS-only; unset delegates to `sentence-transformers` + optional `pgvector` when installed. |
| `UNITARES_EMBEDDING_MODEL` | Picks the `sentence-transformers` embedding model when `UNITARES_EMBEDDING_RUNTIME` is unset (for example `bge-m3`). Unset means `minilm` (all-MiniLM-L6-v2); it does not turn semantic search off. |
| `UNITARES_ENABLE_HYBRID` | `1` fuses semantic and full-text results with reciprocal rank fusion. Off by default; needs semantic search. |
| `UNITARES_ENABLE_RERANKER` | `1` re-scores the top candidates with a cross-encoder (`UNITARES_RERANKER_MODEL`). Off by default; needs `sentence-transformers`. |
| `UNITARES_ENABLE_RELATED_EXPANSION` | Off by default; leave it off. When on, it adds the findings each top result lists in its stored `related_to` column (its tag-overlap links), and it lets a finding's retrievability grow with its own link count. The docstring of `related_expansion_enabled` in `src/retrieval.py` explains the feedback loop. The old name, `UNITARES_ENABLE_GRAPH_EXPANSION`, is still read, with a deprecation warning, when this one is unset. |

The graph records who wrote what and what replaced it. It is not an entity or
fact graph, and search does not traverse its edges.

## 3.7 Run at login (macOS LaunchAgent)

The repo ships a plist template that renders with your paths and generated secrets:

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

The template sets `UNITARES_BIND_ALL_INTERFACES=0` and passes no `--host`, so the rendered plist binds `127.0.0.1` — set that key to `1`, or set `UNITARES_MCP_HOST`, only when LAN clients connect directly; a tunnel or reverse proxy on the same host does not need it (`default_listen_host` in `src/mcp_listen_config.py`). Its `DB_POSTGRES_URL` names the `postgres` role and password rather than the user/password-free trust-auth DSN. Other tunables are inline at the top of the rendered plist.

## 3.8 Parts you can switch on or off

The Docker quickstart runs the server, PostgreSQL (with `pgcrypto` and `pg_trgm`
required, plus optional `pgvector`; Apache AGE is retired), Redis and the lease
plane. Pure-NumPy local MiniLM semantic search is on by default
(`UNITARES_EMBEDDING_RUNTIME=numpy`). Several heavier or opt-in capabilities
are off in it, either because they need something the stack does not start (a
model server, the agent orchestrator, `sentence-transformers` / `bge-m3`) or
because they change live decisions and wait on an operator. Each row names what
the quickstart does, how to turn the capability on, and what is missing while it
is off.

Compose reads `.env` only to fill in variables that `docker-compose.yml` already
names in the `governance-mcp` environment block: the knowledge backend, the
`consult` model and the lease attestation settings. Any other variable in the
table needs an environment entry of its own. Put it in
`docker-compose.override.yml`, which Compose reads automatically:

```yaml
services:
  governance-mcp:
    environment:
      UNITARES_ENABLE_RERANKER: "1"
```

Then recreate the service (`docker compose up -d governance-mcp`), with
`--build` where the row says the image changes. Naming files with `-f` or
`COMPOSE_FILE` turns the automatic override off, so with the full override
below list all three:
`COMPOSE_FILE=docker-compose.yml:docker-compose.full.yml:docker-compose.override.yml`.

Semantic search and hybrid ranking come together in an override file, which
builds a local image with the embeddings package and sets both flags:

```bash
docker compose -f docker-compose.yml -f docker-compose.full.yml up -d --wait --build
```

Pass both files on every later `docker compose` command, or set
`COMPOSE_FILE=docker-compose.yml:docker-compose.full.yml` in `.env`. The file's
header lists what it changes and the one-time re-embed for findings stored
before it.

The search flags are in [§3.6](#search-and-retrieval-flags).

| Capability | Quickstart default | How to enable | Without it | Source |
|---|---|---|---|---|
| Semantic search (`bge-m3` + hybrid) | Pure-NumPy local `all-MiniLM-L6-v2` is on by default (`UNITARES_EMBEDDING_RUNTIME=numpy`); `sentence-transformers` / `bge-m3` and hybrid RRF are off | `docker-compose.full.yml` (above): it builds with `INSTALL_EMBEDDINGS=1`, unsets `UNITARES_EMBEDDING_RUNTIME`, and sets `UNITARES_EMBEDDING_MODEL=bge-m3` + `UNITARES_ENABLE_HYBRID=1` (uses optional `pgvector` HNSW). Findings stored before switching models can be backfilled with `scripts/migration/reembed_corpus.py --only-missing` | Pure-NumPy MiniLM still provides semantic search; upgrading to `bge-m3` + hybrid adds multilingual embeddings and RRF fusion | `requirements/docker.txt`; `src/local_embedding_model.py`; `src/embeddings.py`; `src/storage/knowledge_graph_postgres.py`; `UNITARES_EMBEDDING_RUNTIME`, `UNITARES_EMBEDDING_MODEL` |
| Model for `consult` and the local reviewer | None named | `UNITARES_MODEL_BASE_URL` and `UNITARES_MODEL_ID` ([Choose a model](02-install.md#choose-a-model-optional)), or `./scripts/unitares model` | `consult` answers `MODEL_NOT_CONFIGURED` (no model chosen and no explicitly configured endpoint with a sole served model); `request_review` records the thesis and waits for a peer or the operator | `docker-compose.yml`; `UNITARES_MODEL_BASE_URL`, `UNITARES_MODEL_ID` |
| CLI hosts for `consult(effort='thorough')` and `delegate_inference` | Not available: the image has none of the command-line tools, and no Compose service starts the agent orchestrator | Not from this stack: it needs a source install ([steps](../guides/CONSULT.md#turn-it-on)). There, run the agent orchestrator, then set `UNITARES_HOST_ADAPTER_ENABLED=1`, `AGENT_ORCHESTRATOR_BEARER_TOKEN`, and an authenticated Codex, Claude or Antigravity CLI | Those calls fail and say the extension is not configured; `list_inference_hosts` reports it under `extensions.agent_orchestrator` | `src/mcp_handlers/support/inference_registry.py`; `UNITARES_HOST_ADAPTER_ENABLED` |
| Orchestrated and cross-family dialectic review | Off: reviews run in-process | `UNITARES_DIALECTIC_ORCHESTRATED_REVIEW=1` with the agent orchestrator reachable at `AGENT_ORCHESTRATOR_URL`; `UNITARES_DIALECTIC_REVIEWER_HOST` (or `_HOSTS`) picks the reviewer backend | Reviews come from the in-process reviewer (with a model) or a peer; no separately identified reviewer process from another model family. Any dispatch failure falls back to in-process | `src/mcp_handlers/dialectic/orchestrator_dispatch.py` (`orchestrated_review_enabled`); `UNITARES_DIALECTIC_ORCHESTRATED_REVIEW` |
| Lease-holder attestations (Ed25519) | On, signed with a published development seed and issuer `unitares-local` | Set your own `UNITARES_LEASE_ATTESTATION_SIGNING_KEY`, a stable `UNITARES_LEASE_ATTESTATION_ISSUER`, and `UNITARES_LEASE_TRUSTED_ISSUERS` (see [§6.3](06-operating.md#63-security-posture)) | With the published seed, anyone holding the compose file can sign an attestation the stack accepts; it is for a loopback install only | `docker-compose.yml`; `docs/DEPLOYMENT_SECURITY.md`; `UNITARES_LEASE_ATTESTATION_SIGNING_KEY` |
| Grounded E/I/S shadow | Off | `UNITARES_GROUNDING_SHADOW=1` | No `grounding_shadow` audit events comparing grounded values with the heuristic ones | `config/governance_config.py`; `UNITARES_GROUNDING_SHADOW` |
| Grounded E/I/S apply | Off | `UNITARES_GROUNDING_APPLY=1`. It changes coherence, E, I and S for every agent; its wake condition is in the [dormant-capability registry](../operations/dormant-capability-registry.md), Theme 6 | Canonical metrics come from the heuristic and ODE path | `config/governance_config.py` (`grounding_apply_enabled`); `UNITARES_GROUNDING_APPLY` |
| Cold-start risk confirmation actuation | Shadow on, actuation off | `GOVERNANCE_COLD_START_RISK_CONFIRMATION_ACTUATION=true`; the flag alone does not actuate until the registry's Theme 6 conditions are met (`actuation_ready=false`) | A fallback-owned `risk_pause` actuates without waiting for adjacent evidence; the shadow still counts what would have been deferred | `config/governance_config.py`; `GOVERNANCE_COLD_START_RISK_CONFIRMATION_*` |
| Verification floor | Shadow on, floor off | `GOVERNANCE_VERIFICATION_FLOOR=true`; council-gated, see `docs/proposals/active/verification-weighted-verdict-v0.md` | The independent verification signal is recorded in shadow and does not change verdicts | `config/governance_config.py`; `src/verification_floor_shadow.py`; `GOVERNANCE_VERIFICATION_FLOOR` |

Two related flags are on by default and need nothing: `UNITARES_PHI_TELEMETRY_ONLY`
(the behavioral verdict is authoritative and Φ is telemetry) and
`GOVERNANCE_NON_AUTHORED_COLD_START_GUARD`. Turning either off is a rollback, not
a setup step; the registry's Theme 6 says what each does. The generated
[flag catalog](../FLAGS.md) lists the variables the Python code reads, grouped by
who each one is for.

<a id="a-smaller-stack-the-core-profile"></a>

### Running with fewer parts

Short on resources, or only trying the server out? You can run it without
Redis, leases and EISV. It is the same server and the same database, with those
parts switched off:

```bash
docker compose -f docker-compose.yml -f docker-compose.core.yml up -d --wait
```

On a `master` checkout, add `--build`. Without it Compose uses the last
published image, which can predate the settings in this file. Releases up to and
including v5.0.0 switch off Redis and leases only: EISV stays on there, and
review requests are refused.

You give up three things:

- **Leases and agent messages.** Agents cannot claim a file or message each
  other through the server.
- **EISV.** A check-in is recorded and returns a receipt, with no score, verdict
  or recommendation.
- **Some continuity.** An agent that passes its `client_session_id` keeps its
  identity across a restart. One that does not starts over.

Identity, findings and search, reviews, outcomes and the complete export work.

To keep later commands on this setup, including `./scripts/unitares update`,
add this line to `.env` instead of passing `-f`:

```bash
COMPOSE_FILE=docker-compose.yml:docker-compose.core.yml
```

If your `.env` already has that line, updating past v5.0.0 switches EISV off:
check-ins stop returning scores, and the EISV history you have stays in the
database but stops growing.

To switch everything back on, remove the `COMPOSE_FILE` line and run
`docker compose up -d --wait`; the database is the same. Do that for a
deployment that runs for long, serves several clients or uses leases. Check-ins
recorded with EISV off keep their checkpoints and are not assessed later.

#### Reference

Other documents call this setup the core profile, after the file name. It sets
`UNITARES_CHECKIN_ASSESSOR=none` ([flag catalog](../FLAGS.md)). A check-in then
records its checkpoint (identity, sequence and a bounded, credential-scrubbed
report excerpt) and computes no verdict, risk, margin, E/I/S/V or policy action.
The server refuses to start with `none` under `UNITARES_POLICY_ACTUATION=enforce`.
Dialectic sessions are written directly to PostgreSQL, because the lease plane
that verifies identity for the BEAM writer is not running.

| | With fewer parts |
|---|---|
| Onboard, identity resumption by a keyed `client_session_id` (stored in PostgreSQL, survives a restart), lineage declaration | Work |
| Check-ins (`sync_state`) | Record a checkpoint; the receipt carries no assessment |
| `record_result`, knowledge store and search, `request_review` and dialectic, `export(action='file', complete_package=true)` | Work. An outcome carries no EISV snapshot; the export carries checkpoints, findings and outcomes, with no estimator history |
| `check_working_state` | Reports identity, lifecycle, the write gate and the latest checkpoint |
| `self_recovery` | Works. It reads and reports no risk or stability reading, so ownership and status decide |
| EISV-only tools (`simulate_update`, `get_thresholds`, `set_thresholds`, `config`, `cirs_protocol`, `get_trajectory_status`, `verify_trajectory_identity`, `outcome_correlation`, `calibration`, `observe` with `agent`, `compare`, `similar` or `anomalies`) and the history-only export | Answer `ASSESSOR_DISABLED` |
| Prediction ids (minted when a check-in states a confidence) | Stored in PostgreSQL (`core.tactical_predictions`): one minted before a restart still binds its outcome after it within its TTL |
| Non-keyed session keys (`X-Session-ID`, `Mcp-Session-Id`, fingerprint pins), OAuth state, provider cooldowns | Kept in process memory, lost on restart |
| Onboard pins (the continuity a client gets when it does not pass its `client_session_id`) | Not available: the pin has no fallback without Redis, so pass `client_session_id` |
| Surface leases, agent messages and coordination (the lease plane) | Not available |
| Background tasks that read EISV state (automatic calibration, class promotion, lineage scoring, stuck-agent recovery) | Do not start |

The Minimal Core Matrix workflow runs this setup on every change to
`docker-compose.core.yml` or its probe. It checks the check-in receipt and
stored rows, `record_result`, dialectic, a restart, the complete export and the
running services.

Residents, orchestrated review, governed spawn, the GitHub outcome observer,
the Discord bridge, dashboard extensions and route packs are off in the
default stack too, and this setup turns none of them on. On the client side,
an agent using the governance plugin against it sets
`UNITARES_FILE_LEASES_ENABLED=0` in the plugin's environment, since there is
no lease plane, and needs none of the dev-fleet hooks; the plugin needs no
code change.

Not yet available: the same single-process, PostgreSQL-only choice under
Homebrew (the formula depends on Redis and the lease plane, and its service
script starts all four services). Plain PostgreSQL without Apache AGE is the
standard database setup across Compose, Homebrew, and source installs.

## 3.9 Model settings

Naming one turns on two things: `consult` answers
from it, and a `request_review` that no peer has claimed can be taken by the
in-process local reviewer, which drafts the antithesis and a proposed
synthesis. Without a model, `consult` answers "Standard advisory
consultation is unavailable", with `MODEL_NOT_CONFIGURED` when none is named and
`MODEL_PROVIDER_UNAVAILABLE` when the named server does not answer, and
`request_review` records the thesis and leaves the review
waiting for a peer or the operator. That also happens with a model when the
thesis is about the review system itself (recusal), when the model runs past
the review time budget, or when its synthesis does not approve.

This model is the only one a default install uses. The stronger CLI lane
(`consult(effort='thorough')` and `delegate_inference`, reported under
`extensions.agent_orchestrator` by `list_inference_hosts`) requires the separate
BEAM agent orchestrator service, which no Compose service starts (see
[§3.8](#38-parts-you-can-switch-on-or-off)). It also needs the command-line
tools on the server's own machine, so it runs from a source install, not the
Docker image; the steps are in [Ask another model](../guides/CONSULT.md#turn-it-on).

The model is reached through one OpenAI-compatible endpoint, named by two
settings:

| Setting | Meaning | Default |
|---|---|---|
| `UNITARES_MODEL_BASE_URL` | Base URL of the model server, including `/v1` | Explicit model requests use `http://localhost:11434/v1` when unset. Set this explicitly to enable automatic selection of the endpoint's sole served model. |
| `UNITARES_MODEL_ID` | The default model, used when an agent names none | None. An agent can pick with `consult(model=...)`. Otherwise use this configured default, or the sole model at an explicitly configured endpoint; without either, return `MODEL_NOT_CONFIGURED`. |

Ollama is the server these steps are tested with; other OpenAI-compatible
servers (vLLM, LM Studio, llama.cpp's server) can be named the same way (a URL
with no path gets `/v1` added; API-key-protected servers are not supported yet).
From the checkout, once your model server is running and has a model:

```bash
./scripts/unitares model
```

It lists the models the server offers (`GET {base}/models`), writes your choice
to `.env`, rebuilds the server, and checks that the server can reach the model
(`--base-url` points at another server; `--no-docker` prints the settings for
Homebrew or source installs, where Homebrew uses
`$(brew --prefix)/etc/unitares/native.env`; link `./scripts/unitares` to
`~/.local/bin/unitares` to run it as `unitares`). After configuring local
inference, `consult(effort='thorough', allow_degraded=True)` permits standard
local advice when the thorough lane is unavailable (`allow_degraded` is false by
default and never grants cloud-provider access).

To configure Ollama on the Docker host manually:

```bash
ollama pull <your-model>
cat >> .env <<'EOF'
UNITARES_MODEL_BASE_URL=http://host.docker.internal:11434/v1
UNITARES_MODEL_ID=<your-model>
EOF
docker compose up -d --build governance-mcp
```

Inside the container, the Docker host is reached as `host.docker.internal` (on
Linux, set `OLLAMA_HOST=0.0.0.0` for Ollama and allow port 11434 from the Docker
bridge only). Pass `--build` when enabling a model on an existing install. The
legacy `UNITARES_OLLAMA_BASE`, `UNITARES_OLLAMA_BASE_URL`, and
`UNITARES_LLM_MODEL` names were removed in v3.3.0; nothing reads or warns about
them, so rename them to `UNITARES_MODEL_BASE_URL` and `UNITARES_MODEL_ID` in
`.env` or in the LaunchAgent plist (`./scripts/unitares model` rewrites `.env`
only).

**Where the prompt goes.** `consult` (and the deprecated `call_model`, removed
no earlier than 2026-12-02) default to `privacy='local'`, and the in-process reviewer, check-in coaching and
knowledge synthesis always count as local. The server classifies an endpoint as
local from the URL alone, never from DNS:

- an IP address is local when it is loopback, in a private RFC 1918 range, or
  in a network listed in `UNITARES_TRUSTED_NETWORKS` (add `100.64.0.0/10` there
  for a Tailscale peer, or an IPv6 unique-local range; note that on a source
  install, adding a range to `UNITARES_TRUSTED_NETWORKS` also lets callers from
  that network reach the REST API without a token, whereas under Compose callers
  arrive through the Docker bridge so it changes only which model endpoints count
  as local);
- a hostname is local only when it is `localhost`, `host.docker.internal`, or
  listed in `UNITARES_MODEL_LOCAL_HOSTS` (comma-separated, e.g. `vllm` or
  `gpu-box.lan`);
- `UNITARES_MODEL_PRIVACY=local` or `external` overrides both.

Anything else is refused for local requests with `MODEL_ENDPOINT_NOT_LOCAL`
before anything is sent. `consult(privacy='cloud_allowed')` (or the deprecated
`call_model(privacy='auto')`) may use an external endpoint.

---

[← Installation](02-install.md) · [Manual index](README.md) · [Next: Integrating agents →](04-integrating-agents.md)
