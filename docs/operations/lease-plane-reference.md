# Surface Lease Plane Reference

**Status:** Current reference for the lease plane as the code in this repository
defines it.

This page says what is true now: what the lease plane does, what its API
returns, and which rules bind a change to it. Other documents cover the rest:

- [Operator runbook](lease-plane-operator-runbook.md): install, deploy, stop,
  introspection, tokens, rename orphans, deprecation recovery.
- [Plexus scope](../proposals/active/plexus-scope.md): the boundary name, what
  belongs in this layer, and the manual fallback protocol.
- [BEAM coordination kernel](../ontology/beam-coordination-kernel.md): why this
  is an OTP service, why it stays in this repository, and the extraction
  triggers.
- [Lease-plane RFC](../proposals/active/surface-lease-plane-v0.md): open items,
  and a map from the RFC section numbers that code comments cite.

It describes code, not any one install. A merged change may not be deployed, a
migration in the tree may not be applied, and a switch may be off. Check the
running build with `GET /health` (`build_sha`), the live schema for migrations,
and each caller's own environment for enforcement.

Elixir files named without a directory are under
`elixir/lease_plane/lib/unitares_lease_plane/`. SDK files named without a
directory are under `agents/sdk/src/unitares_sdk/lease_plane/`. Migrations are
in `db/postgres/migrations/` and are cited by number.

## What it is and what it is not

The lease plane is a separate Elixir application (`elixir/lease_plane`) that
records who currently holds a shared mutable surface: a file, a dialectic
session, a resident's cycle, a maintenance job. A lease has one holder and a
time limit. Postgres holds the durable record.

Boundaries that no change may cross without reopening the design:

- **BEAM owns live coordination, Python owns governance truth, Postgres owns
  durable truth.** No BEAM component may silently become the source of truth for
  identity, EISV, the knowledge graph or calibration. The plane verifies
  identity proofs and stores the verified principal, but does not issue
  identity. A proposal to move identity issuance, EISV maths, knowledge-graph
  writes or calibration into BEAM must reopen the threat model and justify the
  cost of a second language again.
- **This boundary is a code rule, not a database privilege.** The repository
  creates no restricted BEAM role, and the plane itself writes to
  `audit.tool_usage` and `audit.events`.
- **One node.** No distributed Erlang clustering, Horde or libcluster.
  Cross-host coordination uses the Postgres heartbeat path. The node may be
  named and given a cookie for loopback-only shell and hot reload;
  `elixir/lease_plane/scripts/start.sh` pins epmd and distribution to `127.0.0.1`.
- **Same database as governance.** Lease tables live in the `lease_plane` schema
  of the governance database, so a lease change and its event commit together.
- **UNITARES may use lease evidence but must not need the BEAM runtime** to
  resolve core identity.
- **Plexus is only the product name for this boundary.** It does not redefine
  schema, API or surface ids. Do not start a separate Plexus repository or
  service while this one is active.
- No secrets, continuity tokens or opaque credentials in events. No
  knowledge-graph entry per lease, and none as a side effect of a lease. No
  wildcard surfaces, and no arbitrary metadata on leases.

Postgres advisory or row locks are not a substitute: they carry no surface id,
holder, intent or audit link.

`SurfaceRegistry`, `LeaseProcess` and `CoordinationPayloads` are in the tree but
not in the lease path. `SurfaceRegistry` is started under supervision and nothing
calls it, so never read it as live lease state.

## Process, listeners and health

| Setting | Default | Notes |
|---|---|---|
| `UNITARES_LEASE_PLANE_HTTP_IP` / `_HTTP_PORT` | `127.0.0.1` / `8788` | Invalid values stop boot. Use the dotted quad: `localhost` can resolve to `::1`, which is not bound |
| `UNITARES_LEASE_PLANE_UNIX_SOCKET` | unset | Adds a Unix socket beside TCP |
| `UNITARES_LEASE_PLANE_DISABLE_TCP` | off | Accepts 1/true/yes/on and 0/false/no/off; anything else, or no socket configured, refuses to boot |
| `UNITARES_LEASE_PLANE_DATABASE_URL` | local governance database | Must include credentials; percent-encoded passwords are decoded |
| `LEASE_PLANE_DB_POOL_SIZE` | 8 | An invalid value warns and falls back |
| `UNITARES_GOVERNANCE_URL`, then `GOVERNANCE_URL` | `http://127.0.0.1:8767` | For identity checks and the effect veto |
| `UNITARES_MCP_BEARER_TOKEN`, then `UNITARES_HTTP_API_TOKEN` | unset | Bearer for calls to governance |
| `UNITARES_BUILD_SHA` | unset | Fallback for `build_sha` when git is unavailable |
| `UNITARES_SECRETS_ENV` | unset | Read by `elixir/lease_plane/scripts/start.sh`: absolute path to a readable regular file. A bad path stops the launch, and there is no default location. Lines need `export` |
| `LEASE_PLANE_NODE_COOKIE`, `LEASE_PLANE_NODE_SNAME` | unset, `unitares-lease-plane` | Without the cookie the node is unnamed and hot reload is unavailable. Never put the cookie on a command line: node access is arbitrary code execution |

`elixir/lease_plane/scripts/start.sh` runs `mix deps.get` before boot and defaults `MIX_ENV` to
`prod`. Compose binds `0.0.0.0` inside the container and publishes only on host
`127.0.0.1`. Off-host exposure is deliberately not a built-in option, because the
bearer model assumes one trust boundary on the host.

**Unix socket.** The path must be absolute, at most 103 bytes, with no NUL, no
`.` or `..` segment and no trailing slash; the target, lockfile and parent must
not be symlinks. Missing parents are created `0700` and the socket appears at
`0600`. The process holds an exclusive lock on `<socket>.lock` for its lifetime,
and that file stays on disk after shutdown on purpose. The lock needs `perl` or
`python3` on `PATH` (otherwise `:flock_helper_unavailable`). A live listener or
held lock gives `:eaddrinuse`; a stale socket is removed only under the lock
(`unix_socket.ex`).

**Supervision.** `application.ex` `start_full/0` starts the database pool,
identity metrics, key cache, holder registry, `LeaseSupervisor`, `HandoffServer`,
`SurfaceRegistry`, the dialectic liveness processes, `EffectRecovery`, seven
periodic workers and then the listeners. `EffectRecovery` must stay after the
database pool and before the listeners. Workers run in memory: a failed run is
logged and waits for the next tick. SQL goes through Postgrex, not Ecto, and
there is no job queue and no metrics exporter.

| Worker | Interval | Batch |
|---|---|---|
| Lease `Reaper` | 30 s (first after 1 s) | 100 rows |
| `AuditOutboxForwarder` | 30 s (first after 2 s) | 100 events |
| `HandoffTimeout` | 5 s | |
| `IdentityNonceReaper`, `TopicMessageReaper` | 60 s | 1,000 rows |
| `DialecticSagaReaper` | 60 s | |
| `DialecticLivenessReconciler` | 30 s | |

These intervals have no environment variable; those that can change do so
through application config only.

**Health.** Neither route touches the database, so a 200 does not show that
acquires work. Only a real acquire and release does (see [Monitoring](#monitoring)).

- `GET /health` needs no token and always returns 200 with `ok`, `status`,
  `service`, `build_sha` and `protocol_version`. `build_sha` is the commit the
  node booted from; a hot reload does not change it.
- `GET /v1/health` needs the bearer. It returns `identity_binding` with `mode`,
  `bound_surface_kinds`, `warning`, `proof_format` and `metrics`. `warning` is
  null only when the mode is `enforce` on every kind. The metrics are counters
  since boot: `total`; `outcomes` (`verified`, `invalid`, `unavailable`,
  `replayed`); `proof_types` (`attestation`, `legacy`, `missing`); and `latency`
  (`count`, `total_us`, `max_us`).

## Surface ids and kinds

A surface id is `scheme:/path`, except that `file://` needs an absolute path and
so reads `file:///path`. The kind is the text before the first colon.

| Scheme | Used for | Lifecycle over HTTP |
|---|---|---|
| `file://` | File edits | `remote_heartbeat` |
| `maintenance:/` | Cleanup and repair jobs; must not imply a resident identity | `remote_heartbeat` |
| `agent:/<id>` | Presence of one ephemeral agent; not a mutex | `remote_heartbeat` |
| `resident:/<name>` | Resident cycle, lifecycle or presence, and ship locks | `local_beam` |
| `dialectic:/<session>` | Dialectic sessions, including reviewer dispatch | `local_beam` |
| `capture:/A,B,C` | Calibration captures | `local_beam` |
| `td:/` | Reserved for TouchDesigner. Accepted and stored, but no bridge exists | `local_beam` |
| `topic:/<key>` | Coordination topics and message mailboxes. Leasable, but nothing depends on a topic lease. Needs migration 069 | `local_beam` |

- Any other scheme is refused with 422. That includes `repo://`, which is a
  manual alias in the Plexus fallback, and `migration:/`, which a router comment
  mentions but no list contains.
- Names in use: `resident:/sentinel_cycle`; `resident:/sentinel_fleet_emit`, kept
  separate from the cycle on purpose; and `resident:/ship_sh_<branch>`, where
  slashes in the branch are kept and a detached HEAD becomes
  `detached-<short sha>`.
- Never use `td:/test/`, `td:/force-release-contract-test-`,
  `dialectic:/test_elixir_` or `resident:/test_elixir_` for real surfaces.
  Sentinel drops forced-release and conflict alarms for those prefixes.
- `surface_kind` is a stored generated column, `split_part(surface_id, ':', 1)`.
  No INSERT may supply it. It stays in the database because
  `src/lease_plane/file_claims.py` also writes these rows.
- The grammar is checked in three places: the `surface_id_grammar` CHECK
  (current text in migration 069), `canonicalize.ex` `@canonical_schemes`, and
  the SDK's `CANONICAL_SCHEMES` through `AcquireRequest`. `LeaseRecord` checks
  only that the id is not empty.
- `lease_plane.surface_kind_catalog` lists every kind except `agent`, which was
  never added.
- **Renames are not followed.** If a surface's id changes, the holder must
  release the old id and acquire the new one. Until then both can be held and no
  error reports it. Orphans on `remote_heartbeat` kinds end within their TTL (at
  most one hour) once nobody renews them; orphans on `local_beam` kinds do not.
  See [Lease lifecycle](#lease-lifecycle-ttl-and-heartbeats) and the runbook's
  "Renames and orphan leases".

## Canonicalization

The server canonicalizes `surface_id` on acquire and status, and canonicalizes
message topics. The canonical form in the response is the lease key, so read it
back instead of assuming your spelling was kept. Client-side canonicalization is
a convenience: `AcquireRequest` applies it silently, while
`LeasePlaneClient.status` sends the raw string. The release and renew routes take
a `lease_id`, so they have nothing to canonicalize.

| Input | Rule |
|---|---|
| Any | Reject NUL, anything over 4,096 (bytes on the server, characters in Python), and any `?` |
| `file://` | Resolve symlinks twice, strip a trailing `/` except for root, then lowercase the whole path if the filesystem ignores case |
| `resident:/`, `maintenance:/`, `agent:/` | Case-sensitive. Strip a trailing `/`. Reject space, tab, newline, `#` and `&` |
| `topic:/` | Same reserved characters, lowercased, must not be empty |
| `dialectic:/` | Lowercased. Not checked for UUID shape |
| `capture:/` | Split on commas, trim, drop empties, sort. A member name must not contain a comma: there is no escape, so it would silently split |
| `td:/` | Unchanged |

For `file://`:

- Always send an absolute path. The server does not refuse a relative one: it
  resolves it against its own working directory, and `AcquireRequest` resolves it
  against the client's.
- A missing path is accepted. Its existing prefix is resolved and the missing
  tail is appended.
- The server refuses a missing tail that contains a dangling symlink
  (`dangling_symlink`), because a write would create the link's target, which the
  lease does not name. The SDK helper resolves the link to its target instead.
  The server is the authority.
- Symlinked paths to one file are one lease. The same file in two git worktrees
  is two surfaces by design; do not collapse worktree paths.
- The server resolves paths on its own filesystem, so a caller on a
  case-sensitive host is still lowercased by a case-insensitive server. Several
  servers would all need the same rules.
- Case sensitivity is probed once per process with a temporary file in the
  system temp directory, on first use, and applied to every path. A host that
  mixes filesystem types can get a wrong answer.
- Keep the double resolution and the temporary-file probe: the first makes
  `/var` and `/private/var` agree on macOS, and Python on macOS has no
  `pathconf` name for case sensitivity.

Failures return 422 `schema_invalid` with detail
`surface_id canonicalization failed: <reason>`, where the reason is `nul_byte`,
`path_too_long`, `invalid_scheme`, `reserved_query_string`, `symlink_loop` or
`dangling_symlink`. Permission-denied and similar errors become `invalid_scheme`.
Python's labels can differ on rejected input, and on macOS it reports an
over-long path name from the OS as `invalid_scheme`. Python callers must catch
`CanonicalizeError` as well as `ValidationError` when building an
`AcquireRequest`, because it is not a `ValueError` and Pydantic does not wrap it.

Rules for changing canonicalization:

- **Python and Elixir must produce the same canonical string.** Change both
  together. Do not use regex `\s` in Elixir, which rejects more than Python does.
- The storage CHECK must not ban `?`. The routes and SDK refuse it, but the
  storage layer stays permissive so both content-addressing options stay open.
- In `resolve_realpath`, keep the `./` prefix for paths that start with `-`,
  keep `LC_ALL=C`, and keep resolving the `realpath` binary at compile time with
  a build failure if it is absent. Without these, GNU `realpath` reads a path as
  a flag, error matching breaks in other locales, or a sparse launchd `PATH`
  turns every file acquire into `invalid_scheme`. The binary path and its flags
  are fixed at compile time, so build and deploy hosts must match.
- For `file://`, a rule may change only if it is strictly stronger: every old
  canonical form maps to one new form, and no two old forms collide. Otherwise
  one file could hold two active leases. Unicode NFC normalization or deeper
  symlink resolution qualifies; inode addressing does not. The change still needs
  a 30-day drain: mark the old form, sweep leases keyed on it, then deploy.
  `deprecated_schemes` is keyed by kind and cannot mark only an old form.
- For `dialectic:/`, `resident:/`, `capture:/` and `td:/`, changing what an
  identifier means is forbidden. Introduce a new kind and run both during a
  30-day drain. Nothing enforces this, and no decision places `maintenance:/`,
  `agent:/` or `topic:/` in either group.

## HTTP API

### Authentication

Every route except exactly `GET /health` needs `Authorization: Bearer <token>`.
The expected token is `LEASE_PLANE_BEARER_TOKEN`, except on
`/v1/lease/force-release` and anything below it, which needs
`LEASE_FORCE_RELEASE_TOKEN`. Neither token works in the other's place. Auth fails
closed: an unset expected token gives 503, and a missing or wrong token gives
401 `permission_denied`. Auth runs before body parsing, so an unauthenticated
caller cannot probe for routes with malformed JSON.

Compose publishes a default `LEASE_PLANE_BEARER_TOKEN` that suits only a
single-user local evaluation. Set your own, identical in the plane and the
governance server. The plane warns at boot when the default is in use, and warns
again when it is bound beyond loopback outside a container, but does not refuse
to start.

### Envelope and error handling

Responses are JSON with `ok` and, on failure, `error`. `protocol_version` is
`v1.0` on every response except the 422 and 415 bodies sent by the body parser
(`safe_parsers.ex`). Bump it when a response shape change needs a coordinated
deploy. The SDK logs a mismatch once per path and version, and never fails on it.

**Read the body on every status.** Do not raise on an HTTP error first: the
discriminant is `error`, and two policy refusals come back as 200 with
`ok: false`.

| Status | `error` | When |
|---|---|---|
| 200 | `permission_denied` | `holder_class: "role"` (reason `role_holders_unsupported`), or `release_reason: "forced"` on the ordinary release route (reason `forced_release_requires_force_release_endpoint`) |
| 401 | `permission_denied` | Missing or wrong bearer |
| 403 | `permission_denied` | `identity_proof_invalid` or `identity_proof_replayed` |
| 404 | `not_found` | Unknown route, or an unknown or already released lease or handoff |
| 409 | `held_by_other` | Another holder has the surface |
| 409 | `effect_in_progress` | A governed effect has reserved the lease |
| 409 | `expired` | Handoff accept only |
| 415 | `schema_invalid` | Body is not JSON media |
| 422 | `schema_invalid` | Malformed JSON, bad fields, canonicalization failure, or a database CHECK violation (`detail` is the constraint name) |
| 503 | `service_unavailable` | Token not configured, database or internal failure, or `identity_verification_unavailable` |

No route returns `not_holder` or `already_released`, although the SDK types
accept them. UUIDs are not shape-checked on lease routes, so a malformed one
returns 503, not 422 (see the RFC's open items). A malformed `handoff_id` is an
ordinary 404.

### Acquire

`POST /v1/lease/acquire`

| Field | Required | Meaning |
|---|---|---|
| `surface_id` | yes | Canonicalized by the server |
| `holder_agent_uuid` | yes | The holder |
| `holder_kind` | yes | Must be present, but **its value is ignored**: the server picks the lifecycle from the scheme |
| `ttl_s` | yes | Integer, 1 to 3600. There is no default |
| `holder_class` | no | `process_instance` (server default) or `substrate_earned`. The SDK requires it |
| `holder_subject` | no | 1 to 256 bytes, no whitespace or control characters |
| `intent`, `audit_session`, `holder_pid` | no | Text. `holder_pid` is never used for ownership or liveness |
| `substrate_state`, `substrate_state_observed_at` | no | Both or neither, `resident:/` only |

A `surface_kind` in the body is silently ignored by the server. The SDK model
forbids extra fields, so it fails there.

Success is `{ok, lease, idempotent, drift_warning}`. The lease object carries
`lease_id`, `surface_id`, `surface_kind`, `holder_agent_uuid`, `holder_issuer`,
`holder_subject`, `holder_class`, `holder_kind`, `holder_pid`,
`heartbeat_required`, `intent`, `acquired_at`, `expires_at`, `last_heartbeat_at`,
`released_at`, `release_reason`, `active_effect_id`, `audit_session`,
`original_ttl_s`, `earned_status`, `substrate_state` and
`substrate_state_observed_at`. Read `holder_kind` and `heartbeat_required` from
it, not from your request.

**Acquire is idempotent for the same holder.** A repeat with the same
`surface_id` and `holder_agent_uuid`, and the same verified principal, returns
the stored lease with `idempotent: true`, so retrying a lost response is safe. The
repeat does not extend `expires_at`, and the stored `ttl_s`, `intent` and
`holder_pid` win. Only supplied substrate fields are written. `drift_warning` is
always `[]`, so discarded values are silent: compare the returned lease yourself.

The same UUID with a different verified `(issuer, subject)` gets
`held_by_other`. Two exceptions count as the same principal: a request with no
verified principal on a kind where identity is not enforced; and a lease stored
without a principal, re-acquired with an attested subject equal to the holder
UUID while at most one issuer is trusted.

### Conflicts and retry

The plane never waits or queues. A different holder gets 409 `held_by_other` at
once for every kind, with `surface_id`, `blocking_lease_id`, `held_by_uuid`,
`expires_at` and `retry_after_hint_ms` (remaining time, between 0 and 5000).
All five must be sent. `AcquireHeldByOther` defaults only the hint, and a missing
field makes the SDK report `schema_invalid` and stop retrying. The hint is
advisory, and for an auto-renewed lease it does not predict when the surface will
be free.

`effect_in_progress` can outlast the lease's TTL. Treat it as final, not as
something to retry quickly.

`LeasePlaneClient.acquire` is single-shot and must stay so, because interactive
callers want an immediate answer. `acquire_with_retry` retries only
`held_by_other`: 5 attempts in total, full-jitter exponential backoff, floor
0.1 s, ceiling 5 s, with the hint as the minimum wait. It raises `ValueError` if
`max_attempts` is below 1, the floor exceeds the ceiling, both `identity_proof`
and `identity_proof_factory` are set, or a single-use `lat.v1` proof is passed
without a factory when more than one attempt is allowed. If you write your own
loop, treat the hint as a lower bound and add jitter: without it, sessions that
lose the same lease retry together.

### Status

`GET /v1/lease/status?surface_id=...` returns 200 with `lease` or `lease: null`,
422 for a missing or bad id, or 503. It needs no identity proof. It filters only
on "not released", so it can return a lease that has expired but is not yet
closed. Compare `expires_at` with the current time yourself. Server-side Python
should use `src/lease_plane/queries.py` (`fetch_live_surface_lease`,
`has_live_surface_lease`), which checks both, rather than embed SQL.

### Renew and heartbeat

`POST /v1/lease/renew` and `POST /v1/lease/heartbeat` are one handler. The body
is `lease_id` plus the optional substrate pair; success is `{ok: true}`. A
`ttl_s` is ignored by the server and rejected by the SDK.

### Release

`POST /v1/lease/release` takes `lease_id` and an optional `release_reason`
(default `normal`). See [Release reasons](#release-reasons).

### Handoff

Handoff is release and re-acquire in one transaction.

- `POST /v1/lease/handoff/offer` takes `lease_id`, `to_holder_agent_uuid`,
  `ttl_s`, and optional `to_holder_issuer` and `to_holder_subject`. It returns
  `handoff_id`. `ttl_s` (1 to 3600) is the **new lease's** TTL, not the offer
  window. `to_holder_issuer` is required when more than one issuer is trusted.
- `POST /v1/lease/handoff/accept` takes `handoff_id` and returns only
  `{ok: true}`. Read the new `lease_id` through status.
- The offer window is 30 s (application config `handoff_offer_window_s`). Offers
  live only in `HandoffServer` memory, so a restart loses them, and no event
  records an expiry. An expired offer returns 409 `expired`, or 404 once swept.
- The new lease is **always** `remote_heartbeat`, whatever the scheme, so the
  recipient must heartbeat. `holder_class`, `intent` and `audit_session` carry
  over; `holder_pid` and substrate state do not.
- **Do not re-acquire a handed-off lease on a `local_beam` scheme.** That starts an
  auto-renewing holder on a row still marked `remote_heartbeat`, so the lease no
  longer ends with the client, and the `immortal_lease` check skips it.
- Sessions that do not take part in handoff (Hermes, Claude Code, Codex and most
  short-lived holders) ignore offers. Handing off to them is undefined.

Holder and handoff calls time out inside the plane at 20 s and 35 s and return
503. The recipient lookup at the start of an accept is the exception: it times out
at 5 s, also as 503.

## Holders and identity

Each lease stores `holder_agent_uuid`, `holder_class`, `holder_kind`, and, when a
proof was verified, `holder_issuer` and `holder_subject` (both set or both null).
Roles cannot hold leases. Keep `holder_class`, and do not treat a bare UUID as
proof: for a short-lived agent a UUID is only a claim, and a lease can outlive
the process that made it.

A holder may have any number of leases at once, because edits across several files
need them. The threat model is authenticated callers, so runaway acquisition is a
holder bug.

A long-lived resident that keeps one lease must acquire with its stable UUID,
never one minted per process. A new UUID gets `held_by_other` and locks the
resident out of its own surface. Resident UUIDs are deployment configuration and
are not recorded in this repository.

**Identity binding** is a second gate after the bearer, for lease mutations. The
proof travels in `X-Unitares-Identity-Proof` and does not depend on
`holder_class`. The RFC requires proof from every `process_instance` holder at
acquire; the default setting does not (see its open items).

| Variable | Values | Unset |
|---|---|---|
| `UNITARES_LEASE_IDENTITY_BINDING` | `off`, `log` (verify, count, warn, allow), `enforce` | `log` |
| `UNITARES_LEASE_IDENTITY_BOUND_SURFACE_KINDS` | Comma list, or `all`. Unlisted kinds behave as `off` | all kinds |
| `UNITARES_LEASE_IDENTITY_PROOF_FORMAT` | `legacy`, `hybrid`, `attestation` | `hybrid` |
| `UNITARES_LEASE_ATTESTATION_AUDIENCE` | This plane's name | every `lat.v1` proof is refused as unavailable |
| `UNITARES_LEASE_TRUSTED_ISSUERS` | JSON object of issuer to key-set URL, at most 32 | none |
| `UNITARES_LEASE_TRUST_INSECURE_HTTP_URLS` | At most 8 exact `http` URLs | plain `http` key URLs refused |

An invalid mode or format stops boot. Compose defaults to `enforce`,
`attestation`, and only the kinds `maintenance` and `dialectic_beam`.

- **Where binding is not enforced, anyone with the shared bearer who knows a
  `lease_id` can renew, release or hand off that lease.**
- Acquire proves the future holder; renew, heartbeat, release and offer prove the
  stored holder; accept proves the recipient. Status and force-release take no
  proof.
- Where binding is enforced, a lease with a stored issuer needs an attestation
  from that same issuer, even in `hybrid`. In `log` mode a failure is only logged.
- Two cases need a verified attestation in every mode, or return 403: an acquire
  whose `holder_subject` differs from `holder_agent_uuid`, and an accept pinned to
  a subject that differs from the recipient UUID.
- Multi-issuer trust works only on `/v1/lease/*`. With more than one trusted
  issuer, `lat.v1` proofs on the message and dialectic routes fail as
  unavailable, and a boot warning says so. On lease routes it needs a stored or
  pinned issuer: where binding is enforced, a lease with no `holder_issuer` cannot
  be renewed, released or offered with a `lat.v1` proof while several issuers are
  trusted. Drain such leases before adding a second issuer.

An attestation is `lat.v1.<claims>.<Ed25519 signature>`, base64url, at most
8,192 bytes. Its claims bind the audience, issuer, key id, subject, HTTP method,
path and SHA-256 of the exact body (`v`, `typ`, `alg`, `aud`, `iss`, `kid`,
`sub`, `mth`, `pth`, `bsha`, `iat`, `nbf`, `exp`, `jti`). It lives at most 60 s
with 5 s of clock skew. Each `(issuer, jti)` is used once: it is recorded in
`lease_plane.consumed_identity_attestations` before the mutation and purged only
60 s after expiry, so skew cannot reopen replay. If that store is down the
request is refused. Key sets are at most 65,536 bytes and 64 keys, and are cached
300 s per issuer; an unknown key id is refused until the cache expires.
`federated_identity_verifier.ex` holds the full checks. Legacy proofs are checked
by governance at `POST /v1/lease-holder/verify` (5 s timeout) and are never
logged or stored.

## Lease lifecycle, TTL and heartbeats

There are two storage modes. Over HTTP the server chooses by scheme (table above,
`acquire_for_surface` in `http_router.ex`).

| | `remote_heartbeat` | `local_beam` |
|---|---|---|
| Who renews | The client | A `LeaseHolder` process in the plane, every `original_ttl_s / 3` (minimum 1 s) |
| Client dies | The lease ends after its TTL | **The lease keeps renewing.** It ends only by release, force-release, accepted handoff, or the plane stopping |
| `heartbeat_required` | true | false, so `last_heartbeat_at` does not move |
| Graceful plane stop | Unaffected | Released with `down_local` |
| Plane crash | Unaffected | The surface stays blocked until the TTL runs out and a running plane's reaper closes the row: normally up to the TTL plus one 30 s tick, longer if more than 100 leases expired together (100 rows per tick) or the database is slow |

The process death the plane detects is its own `LeaseHolder`'s, not the HTTP
caller's. The holder writes `down_local` from its own `terminate/2`; the
supervisor does not monitor it. Holders are not rebuilt at boot; a repeat acquire
by the same holder starts one again.

Do not move `file://`, `maintenance:/` or `agent:/` back to `local_beam`:
auto-renewed file leases once stayed locked for hours or days after the editing
session died. Residents stay `local_beam` for continuity.

**TTL.** Every renew sets `expires_at = now() + original_ttl_s`. A caller can
never supply a new TTL, because that would let one call extend a lease without
limit. For a different TTL, release and re-acquire. A heartbeat must move
`expires_at`, not only `last_heartbeat_at`, or the reaper would close live
leases.

**Expiry is not instant.** Until an expired row is closed, status returns it, and
renew and release still succeed. The next acquire on that surface closes an
expired `remote_heartbeat` row in the same transaction. Expired `local_beam` rows
wait for the reaper. The reaper takes rows that are unreleased, expired and not
reserved by an effect, and re-checks expiry when it updates, so a renew that
landed first wins.

Choosing a TTL for a `remote_heartbeat` caller: measure the real gap between
heartbeats from existing audit traces over at least 7 steady-state days, not a
window that includes a pause. Set TTL to the p99 gap times 1.5, and heartbeat
every third of the TTL. Do this before fixing defaults for any such surface that
will be enforced. Nothing in code checks it.

| Caller | TTL |
|---|---|
| Resident substrate heartbeat (SDK) | 1000 s, from a measured p99 of 621 s |
| `scripts/dev/file_lease.py`; worktree and branch maintenance jobs | 900 s |
| Agent presence | 600 s |
| Sentinel cycle; `scripts/dev/ship.sh` | 300 s |
| Governed-effect execute | at least 120 s on every required lease |

**Orphans.** An acquire can commit while its response is lost, which leaves an
auto-renewing lease that nobody knows how to release. The SDK and Sentinel
recognise their own lost holder UUIDs and reclaim them (see
[Python client](#python-client)). `unitares_doctor`'s `immortal_lease` check
warns on an active lease that is not `remote_heartbeat`, spans more than 35
minutes from `acquired_at` to `expires_at`, and has no substrate observation in
the last 35 minutes. Before force-releasing one, confirm the holder is really
gone. A fresh `substrate_state_observed_at`, or renew events off the TTL/3 grid,
mean a live client: do not release it.

## Release and force-release

### Release reasons

| Reason | Set by | Event type |
|---|---|---|
| `normal` | A live holder returning its own lease | `release` |
| `reclaimed_lost_acquire` | A holder freeing its own lease stranded by a lost response | `release` |
| `handoff` | An accepted handoff | `handoff_accept`, on the new lease |
| `down_local` | A `LeaseHolder` going down | `down_local` |
| `reaped_remote_ttl` | Reaper or next acquire, on an expired remote row | `reaped_remote_ttl` |
| `reaped_local_ttl` | Reaper, when the holder process still exists | `reaped_local_ttl` |
| `reaped_after_supervisor_failed` | Reaper, when no holder process exists, or the holder failed to start | `release` |
| `forced` | Force-release only | `forced` |

- The ordinary release route accepts every reason except `forced`; an unknown
  reason is 422. An already released lease is 404.
- Reasons that log as `release` can be told apart only by `release_reason` in the
  payload.
- `normal` must keep meaning that a live holder gave back a lease it had in hand.
  A client may fall back from `reclaimed_lost_acquire` to `normal` only on 422
  `schema_invalid`, never on a 503 or a transport error.
- A new reason goes in both the router list and the database CHECK, and the
  migration is applied before the router is deployed. Otherwise releases fail.

### Force-release

`POST /v1/lease/force-release` with body `{lease_id}` closes any holder's lease
with reason `forced`.

- It is operator-only and needs `LEASE_FORCE_RELEASE_TOKEN`. Keep this token
  separate: whoever can force-release can take another agent's lease. The
  ordinary bearer, `GOVERNANCE_TOKEN` and every other token must be refused at
  the auth layer.
- It returns 404 if the lease is not active, 409 `effect_in_progress` if a
  governed effect has reserved it, and 503 if the token is not configured. Even
  the operator cannot force past an effect reservation.
- Compose does not pass the token, so force-release answers 503 there.
- No in-BEAM code may call `UnitaresLeasePlane.force_release/1`. Only the HTTP
  route does. A new in-process caller needs an RFC amendment.
- It works on the local host only. From elsewhere, use SSH. Waiting for the TTL
  helps only with `remote_heartbeat` leases.
- The event records the lease's own holder. Nothing records who forced it; see the
  RFC's open items.
- The SDK refuses `forced` on `release()`, and `force_release()` returns
  `permission_denied` without sending when its token is unset.
- The token is read at application start, so rotation needs a restart. The
  runbook covers provisioning, rotation and leak response.

`tests/test_lease_plane_force_release_contract.py` skips when no router listens
on the port, so remote CI does not run it. The Elixir router tests cover the
refusals.

### Effect reservations

`effect_fence` (`active_effect_id` in responses) reserves a lease for a governed
file write. While it is set, a database trigger refuses release, force-release,
handoff, reaping and deletion, even after `expires_at`. **Never clear it on a
timer, on expiry, after a reconnect, or in bulk**: a disconnected writer may
still write. [File-write custody](effect-custody-recheck.md) has the recovery
procedure and the upgrade order for migration 076.

## Substrate state

`substrate_state` (JSON) and `substrate_state_observed_at` hold a resident's
latest observation of a system. They have their own columns because sensor
observations once went through the decision gate built for an agent's own
disposition, and paused the agent that reported them.

**The test is the act, not the subject.** A datum is substrate state if the
writer is observing: sampling, measuring or instrumenting a system at a chosen
moment, including its own internals such as queue depth, sync error rate, scan
latency or dropped events. It is agent state if it describes the writer's
disposition: what it decided, intends or is deliberating, or the readiness it
reports ("I am about to pause", "I cannot accept more work"). Dispositions go
through `process_agent_update` and are read by `monitor_decision`.

**No automated decision class that can pause an agent may read
`substrate_state`.** That covers `monitor_decision`, any later
`monitor_*_decision` module, any handler that returns a pause based on its
inputs, any Sentinel rule that escalates to a pause by itself, and any module of
the same shape. Adding such a reader requires an amendment to RFC section 7.13;
without one, a reviewer must block the change. Review is the only enforcement.
Humans are exempt: an operator may read it for a pause decision the operator
personally makes. Telemetry, dashboards, non-pausing alarms, debugging,
retroactive analysis and a writer's own inspection are also allowed.

Shape and storage:

- Set both fields or neither, only on `resident:/` surfaces. The state must be an
  object whose `sensor.status` is `healthy`, `degraded` or `failed`.
- Four CHECKs enforce this: `substrate_state_observed_pair_coherent`,
  `substrate_state_only_on_resident_kind`, `substrate_state_must_be_object` and
  `substrate_state_has_sensor_status`. A violation returns 422 with one of those
  names. When several apply, any may be reported, so callers and tests must
  accept any of the four. A state that is not an object, or a timestamp that is
  not ISO-8601, is refused earlier with prose in `detail`.
- Sensor health (a NaN reading, a probe timeout) belongs under
  `substrate_state.sensor`. `sensor.reason` and `sensor.last_healthy_observed_at`
  are recommended when the status is not `healthy`; readers must cope without
  them.
- Nothing more is enforced. Writers of EISV-like telemetry should put `E`, `I`,
  `S` and `V` at the top level. Extra keys and other shapes are valid.
- Do not put telemetry in `intent`, which is a human-readable purpose, or in a
  generic payload column.
- Always send both fields. Omitted fields keep their stored values, so a client
  cannot clear them, and sending one over a stored pair leaves the other stale
  without an error.
- A call that carries substrate fields must write the row. Renew must go straight
  to `Repo.renew/3`, not the in-process holder, and a repeat acquire must update
  the row. Both paths once returned 200 and dropped the sample.
- `substrate_state_observed_at` is when the writer sampled;
  `last_heartbeat_at` is when the lease was refreshed. They can diverge. Judging
  staleness is the reader's job, using the resident's cadence plus a tolerance.
- Only the latest sample is kept. Substrate state is deliberately not copied into
  lease events or `audit.tool_usage`. The partial index
  `idx_surface_leases_substrate_freshness` serves staleness queries.
- Keep the `IS NOT NULL` guards in the `sensor.status` CHECK. Without them a
  missing key evaluates to NULL and passes. Copy the SQL from migration 061.

**What the SDK emits.** After each successful check-in, `_substrate.py` writes
`resident:/<lowercased name>` if the agent's name is in `UNITARES_RESIDENTS`
(comma-separated, case-sensitive, empty by default), the holder UUID is known and
the check-in returned metrics. A replayed or recorded-only check-in, or a missing
bearer, emits nothing. It uses `holder_class` `substrate_earned` and a 2 s
timeout. **It copies E, I, S and V from the check-in response, writes 0.0 for
missing keys, and always reports `healthy`**, so `healthy` on such a row is not
evidence of a working sensor. Emission is an extra write: residents still check
in, write `core.agent_state` and pass through `monitor_decision`. That is an
interim state; taking them out of that path is in the RFC's open items. For other
agents `core.agent_state` is the canonical store for EISV. A lease-plane failure must never fail a check-in;
errors are logged at debug level and the next check-in acquires again.

**Void threshold safety net.** Agent classes `embodied` and
`resident_persistent` use a fixed void threshold of 0.30 (`get_void_threshold`,
`VOID_THRESHOLD_BY_CLASS`). An agent named in `UNITARES_RESIDENTS` is classified
by its own label, so it keeps the standard threshold unless the deployment sets
one in the `UNITARES_CLASS_CALIBRATION` overlay's `void_threshold` section. Its
removal condition is in the RFC's open items.

## Storage and audit events

### Lease rows

`lease_plane.surface_leases` holds one row per lease. These rules are in the
database:

- At most one active lease per surface: the partial unique index
  `surface_leases_active_unique`. It holds in advisory mode too. Advisory means a
  caller may skip leasing, not that storage permits a double acquire.
- `original_ttl_s` is from 1 to 3600; `heartbeat_required` is true exactly for
  `remote_heartbeat`; and `holder_class`, `holder_kind`, `earned_status` and
  `release_reason` have fixed vocabularies.
- Immutable for a given `lease_id`: `surface_id`, `holder_agent_uuid`,
  `holder_issuer`, `holder_subject`, `holder_kind`, `holder_class`,
  `original_ttl_s`, `acquired_at`, `earned_status`. To change one, release and
  re-acquire.
- Every new lease is `provisional`. Moving to `earned` needs an explicit
  migration that changes new acquisitions, never an UPDATE of existing rows.
- The plane has no identity of its own. Rows and events carry the holder's UUID,
  or the requester's for a conflict. The plane must not take leases for its own
  outbox writes, which would deadlock at startup.

Released rows are never deleted, and neither are events. The forced-release check
in `src/http_routes/findings.py` relies on the lease row still existing.

### Audit events

Each lease change and its row in `lease_plane.lease_plane_events` commit in one
transaction. If the event cannot be written, the lease change rolls back.

| Event | Written when |
|---|---|
| `acquire`, `release` | As named. A repeat acquire by the same holder writes nothing |
| `renew` | Any renew or heartbeat, including each automatic holder tick |
| `conflict_held_by_other` | An acquire refused with `held_by_other`. The payload's `audit_session` is the blocked requester's |
| `handoff_offer`, `handoff_accept` | Offer made; offer accepted |
| `reaped_remote_ttl`, `reaped_local_ttl`, `down_local`, `forced` | See [Release reasons](#release-reasons) |
| `lease.deprecation_marked`, `_swept`, `_migrated`, `_aborted` | The deprecation CLI |

The CHECK also allows `heartbeat` and `service_unavailable`; the plane writes
neither. The plane writes `advisory_mode = true` on every event, even for
enforced kinds, because enforcement lives in the callers. Do not use that column
to tell enforced traffic from advisory traffic.

`audit_session` links events to audit rows. A keyed client session id
authenticates its agent, so it is stored only as a `csid:` digest
(`session_ref.ex`). Any other value is stored as given, and anyone with the
bearer can read it through status.

`AuditOutboxForwarder` copies events into `audit.tool_usage` with `tool_name`
`lease.<event_type>`, `agent_id` set to the holder and `latency_ms` null, and
marks `forwarded_at` in the same transaction. It takes rows by `forward_attempts`,
then `ts`. Keep that order: under plain time order, rows that could not be
inserted once blocked all forwarding for 11 days. A failed row is retried behind
fresh ones, with no dead-letter state.

**Payload contract.** The projected payload must keep these top-level keys:
`surface_id`, `surface_kind`, `lease_id`, `lease_event_id`, `holder_agent_uuid`,
`holder_class`, `advisory_mode`, `earned_status`, `audit_session` (may be null)
and `lease_payload` (the full event payload). `surface_id` is canonical and never
percent-encoded. No renames and no outer envelope: promotion queries match
`payload->>'surface_id' LIKE '<kind>:%'`. The code is `tool_usage_payload/1` in
`repo/messaging.ex`, and a test in `unitares_lease_plane_test.exs` pins it.

`lease_plane_events` is the canonical record for any governance decision about
leases, such as counting conflicts for promotion. Never use operational metrics
for that. The promotion evaluator departs from this for criterion 5 (below).

## Enforcement per surface kind

Leases are advisory by default for every kind. An integrated caller that cannot
get an advisory lease logs the outcome and carries on; it is never blocked by a
conflict, an outage or a missing token.

Enforcement is caller-side configuration. A caller enforces a kind when
`LEASE_PLANE_ENFORCED_SURFACE_KINDS` in **its own** environment lists it. The
variable is comma-separated; use `*` only for local testing. The plane does not
read it, so set it for every caller, and restart long-lived callers to pick up a
change. For an enforced kind, **any** outcome without a lease stops the work:
conflict, effect reservation, outage, refusal, bad request or missing token. The
table shows the exceptions. Enforcement therefore makes the plane a dependency for those writers.

| Caller | When its kind is enforced |
|---|---|
| Code using `lease_advisory_scope` (Python Sentinel cycle, worktree reaper, branch hygiene) | Raises `LeaseEnforcementBlocked` |
| Elixir Sentinel (`lease_advisory.ex`) | Skips the tick with `enforcement_blocked` |
| `scripts/dev/ship.sh` | Exits 1 when its helper reports `blocked`. Its surface is `resident:/ship_sh_<branch>`, so enforcing `resident` also gates shipping. If the helper itself fails, it logs `client_error` and **ships anyway**: an import error does this, and so does a branch name containing `#` or `&`, which `resident:/` rejects |
| SDK substrate heartbeat | Never blocks |
| `scripts/dev/file_lease.py` | Ignores the variable. `acquire` blocks only with `--enforce`, `guard` blocks unless `--advisory`, and `hold` always blocks |

`resident` is the only kind with a recorded promotion (PR #476, merged
2026-05-20, on controlled drill evidence). The default is still empty, so a merge
does not mean a given install enforces it.

**Promotion rules.** Promote one kind at a time, only after its own log shows it
is safe. Promotion and demotion must both stay configuration changes, never code
changes. All six criteria must be `PASS` or `NOT_APPLICABLE`:

| # | Criterion | What the evaluator checks |
|---|---|---|
| 1 | At least 14 days of advisory telemetry | The kind's first advisory event is at least 14 days old. It does not check that traffic was continuous or recent |
| 2 | No availability incident on the plane in the window (intended as at least 99.5% uptime) | No `lease_plane_down` or `service_down` audit event. Nothing in this repository writes those events, so it passes without measuring uptime |
| 3 | Conflicts on at least 3 distinct surfaces in 14 days | Organic conflicts only. Synthetic and unlabelled sessions do not count |
| 4 | At least one of those conflicts tied to a real collision | The blocked caller's `audit_session` joins a knowledge-graph entry within one hour that describes a concrete symptom |
| 5 | At least 95% of writes to the kind went through the plane | `lease.acquire` rows against `write.*` rows in `audit.tool_usage` |
| 6 | No unleased write found by comparing file changes with lease windows | Always `NOT_YET_EVALUABLE` for write kinds |

Criteria 5 and 6 do not apply to `dialectic` and `resident`. They exist because
the conflict log sees only callers that ask for a lease: zero conflicts does not
mean zero collisions. They cannot pass today for `file`, `capture` or `td`; the
RFC's open items say what is missing. Criterion 5 counts the copies in
`audit.tool_usage`, not `lease_plane_events`, so a forwarding backlog understates
coverage.

Evaluate with `scripts/lease_plane/evaluate_phase_b_promotion.py <kind>`
(`--window-days`, `--json`, `--accept-drill-evidence`, `--db-url`). Exit codes: 0
promotable, 1 not, 2 database error, 3 unknown kind. The governance server
answers the same at `GET /v1/lease-plane/phase-b/{surface_kind}`. Only
`dialectic`, `resident`, `file`, `capture` and `td` can be evaluated. The result
is evidence; it changes no setting. With `--accept-drill-evidence`, controlled
drill conflicts on at least 3 surfaces stand in for criteria 3 and 4.
`scripts/lease_plane/run_phase_b_drill.py <kind>` produces them against the live
plane, labelled `phase-b-drill:` (exit 0 ok, 1 failed, 2 cannot run).

## Python client

`unitares_sdk.lease_plane` is the client. `src/lease_plane` is an alias of it plus
two server-only modules, `queries` and `file_claims`; new code should import the
SDK. Agents must use the SDK, not raw HTTP: it carries the lost-response recovery,
the retry jitter and the `forced` guard. Services may call the HTTP API directly;
the Elixir services and the governance server's agent-presence lease do.

- It is synchronous. Do not call it on an MCP handler path.
- `LEASE_PLANE_BASE_URL` defaults to `http://127.0.0.1:8788`, and
  `UNITARES_LEASE_PLANE_UNIX_SOCKET` overrides it. The SDK's factories
  (`LeasePlaneClientConfig.from_env`, `make_advisory_client` and the substrate
  heartbeat's own) read these variables. A `LeasePlaneClient` built with no config
  does not: it uses the default URL and no bearer. The timeout is 1 s, or 2 s
  through `make_advisory_client`.
- With no `LEASE_PLANE_BEARER_TOKEN`, `make_advisory_client` returns a disabled
  client whose every call is `service_unavailable`.
- `transport_exception` means the request may still have committed.
- With no usable error body, 401 and 403 become `permission_denied` and other
  errors `service_unavailable`. A 2xx with an unusable body becomes
  `schema_invalid`. An unknown error name becomes `service_unavailable`, with the
  original in `reason`. `status()` and `health_check()` have no
  `permission_denied` result, so a wrong or missing bearer comes back from them as
  `service_unavailable`; read `reason` before calling it an outage.
- A Unix socket must be an absolute path, not a symlink, owned by the current
  user with no group or other access, in a safe directory, with a peer of the
  same user id. Otherwise the client refuses to connect.
- The client exchanges a continuity proof for a `lat.v1` token at governance
  (`/v1/lease-holder/attest`) and does not forward the raw credential.
  `identity_legacy_fallback=True` allows forwarding, only for a deliberate
  migration window. Credentials cross plain HTTP only to loopback or hosts in
  `UNITARES_LEASE_INSECURE_GOVERNANCE_HOSTS` or the client config. A failed
  exchange returns `identity_attestation_unavailable` without contacting the
  plane.

**Lost responses.** `acquire_advisory` retries once with the same body after a
transport failure, and remembers each holder UUID it sent (per surface, in
memory, at most 4,096, dropped 15 minutes after proven absent). If a later
`held_by_other` names one of them, it releases that lease with
`reclaimed_lost_acquire` and acquires once more with a fresh UUID. Release also
retries once. A process restart loses this memory.

Because that memory is the only proof that a lease is one's own, holder UUIDs for
this path must be random per attempt, never reused across processes and never
copied from a `held_by_other` response, and the memory must not be saved or
shared between processes.

## Deprecating a surface kind

Use `python3 scripts/dev/lease_plane_deprecate.py`. The runbook has the sequence,
recovery steps and audit queries. An operator runs every phase in person; it is
never scheduled. No kind may be deprecated in production until the gate in the
RFC's open items is met.

1. `deprecate <kind> [--days N]` marks the kind (default 30, at most 90).
2. Wait out the drain. During it, run `unitares_doctor`'s
   `elixir_deprecated_scheme_lint` nightly. If it reports a real reference, stop:
   do not sweep or finalize until that reference is gone. Nothing schedules the
   lint, and the tool does not check it.
3. `deprecate-and-finalize <kind>` sweeps and finalizes under one `run_id`.
   `deprecation-sweep` and `deprecation-finalize` are for partial recovery only;
   `deprecation-status` reports.

What the tool does and does not do:

- **Marking a kind does not stop new acquires.** Nothing on the acquire path
  reads `lease_plane.deprecated_schemes`, and the CLI's advisory lock only orders
  CLI runs.
- **The tool does not check that the drain has elapsed.** Waiting is up to the
  operator.
- **Finalizing does not change the grammar CHECK.** It only records
  `check_migrated_at`. The operator must remove the scheme from
  `surface_id_grammar` by migration in the same session; until then storage still
  accepts it.
- Only kinds in `surface_kind_catalog` can be marked, so `agent` cannot.
- The sweep needs `LEASE_FORCE_RELEASE_TOKEN`; `GOVERNANCE_TOKEN` never
  authorizes it. Export it in the shell: the CLI also reads the file named by
  `UNITARES_SECRETS_ENV`, but does not match lines that start with `export`.
- The plane must be running at `http://127.0.0.1:8788`: the sweep always calls that
  address and ignores the client's URL and socket variables. The sweep selects every unreleased lease of the kind
  by `acquired_at`, with no time filter and no row locks, and force-releases each
  over HTTP. Keep that predicate: it makes re-runs safe and catches leases taken
  around the mark.
- It stops at the first release that fails, including 404 and
  `effect_in_progress`. Earlier releases stand, and a re-run continues. A lease
  released just before a crash may never get its swept event.
- Two `deprecate-and-finalize` runs on one kind are refused. Standalone
  `deprecation-sweep` has no such guard, so only one operator may run it. Never
  derive the lock key from Python's `hash()`, which is salted per process.
- Exit codes of `deprecate-and-finalize`: 0 done; 1 token missing or kind not
  marked; 2 sweep failed; 3 finalize failed after the sweep (re-run
  `deprecation-finalize`); 4 another run holds the lock. A failed standalone
  `deprecation-sweep` exits 1 with a traceback.
- Swept leases use `release_reason` `forced`. Do not add a deprecation reason;
  consumers use `event_type`. Marked, migrated and aborted events use the surface
  `<kind>:/__deprecation_marker__`, so filter it out of per-surface queries. In
  `audit.tool_usage` these events appear with a doubled prefix,
  `lease.lease.deprecation_*`.
- State lives in `deprecated_schemes`, never in application config: resumable
  when `sweep_started_at` is set and `sweep_completed_at` is not; swept but not
  finalized when `check_migrated_at` is still null; finalized when it is set.
  Re-runs keep the first timestamps. `deprecation_id` links the events, and rows
  are never removed.
- Each swept lease also writes a `forced` event, so by code reading a sweep
  raises one high alarm per lease as well as the summary alarm.

## Monitoring

The runbook's "Health check" section describes the probes. The parts that matter
for reading the plane's state:

- A synthetic acquire job
  (`elixir/lease_plane/scripts/ops/lease_plane_acquire_healthcheck.sh`) does a
  real acquire and release every 300 s and alerts after 2 failures in a row.
  Restart on failure is opt-in (`LEASE_PLANE_HEALTHCHECK_AUTORESTART=1`), once
  per outage after 3 failures. It exists because acquires once failed for about
  four days while the process looked healthy, and file-lease callers carry on
  without a lease.
- Governance deep health probes `/v1/health`.
- **Sentinel**, if one runs, raises one high alarm per `forced` event, one medium
  alarm per completed deprecation sweep, and medium alarms for surfaces with
  conflicts. The Python Sentinel raises one per contended surface on every poll.
  The Elixir Sentinel raises one on the first conflict, then backs off 1 h, 2 h,
  4 h and so on up to 24 h while the surface stays contended. Without a Sentinel, nothing alarms on forced releases. The
  Python Sentinel reads `GET /v1/lease-plane/alarm-events` on governance (`since`
  must carry a UTC offset) and must not open its own database connection; after 3
  failed polls it reports `poller_blind`. The Elixir Sentinel queries Postgres
  by default, or the same route when its `query_transport` config is `http`, and
  also reports itself when its own ticks keep being refused a lease.
- The two Sentinels must keep identical alarm fingerprints and suppressed test
  prefixes. The alarm cursor advances only on event timestamps, never on
  `sweep_completed_at`.
- `unitares_doctor` checks: `elixir_scheme_grammar_lint` fails if
  `canonicalize.ex` names a scheme the live CHECK lacks.
  `elixir_deprecated_scheme_lint` only warns, also matches comments, and keeps
  warning after finalize. `immortal_lease` warns. `forced_release_transform` fails
  when a real forced release produced no finding. `constraint_drift` finds
  declared constraints missing from a live database, which tests cannot see. The
  scheme lints skip when the database cannot be read.

**Nothing alarms on** a lagging reaper, a growing event backlog
(`forwarded_at IS NULL`), acquire success per kind, or one holder with very many
leases. Check these by hand, and leave out rows with `effect_fence` set when
looking for stale leases: they are kept on purpose.

## Rules for changing it

**Schema**

- Merged migrations are not applied migrations. Check the live schema.
  `scripts/ops/deploy-lease-plane.sh` refuses to restart over a gap.
- Adding a scheme changes four things together: the grammar CHECK, the catalog,
  `canonicalize.ex` and the SDK list. Apply the migration before deploying the
  BEAM code. It is a minor SDK version bump, because older servers refuse the
  scheme.
- A tighter validator and the migration of its callers must land together.
  Otherwise callers crash on first acquire, or ids are silently inconsistent.
- Widen `surface_id_grammar` with `ADD CONSTRAINT ... NOT VALID`, then `VALIDATE`
  outside that transaction, with a `lock_timeout`. A validating `ADD` blocks
  every lease operation while it scans the table.
- `enforce_immutable_lease_fields` is replaced whole each time, so carry every
  guard forward from migration 084. Never guard `surface_kind`: a generated
  column reads NULL in a BEFORE trigger, and every UPDATE then fails. Never guard
  the substrate columns.
- Migration 026 aborts if `surface_leases` has rows and `surface_kind` is not yet
  generated. Migration 061 restores a substrate CHECK that one production
  database lacked.

**Elixir**

- Match CHECK violations on Postgrex's `:constraint` key, not
  `:constraint_name`, and keep that clause in the router ahead of the generic
  error arm. Otherwise a writer's bug returns 503 and looks like an outage.
- Bind pre-encoded JSON as `($N::text)::jsonb`, never `$N::jsonb`, or it is
  stored as a JSON string.
- Hot reload (`elixir/lease_plane/scripts/ops/hot-reload.sh`) is safe for
  stateless modules only. `LeaseHolder`, `HandoffServer` and the periodic workers
  need a full restart if their state shape changed, because no `code_change/3`
  exists and reloading a holder can kill it and lose the lease. Never hot-reload a
  change to the supervision tree or one that needs a migration. The script
  refuses a node running from another checkout or `MIX_ENV`.
- **Never run the Elixir tests against the live governance database.** They
  perform real forced releases. `elixir/lease_plane/config/test.exs` defaults to `governance_test`,
  but `UNITARES_LEASE_PLANE_DATABASE_URL` overrides it.

**Deployment**

- Run the service from a dedicated deploy worktree at `origin/master`, never a
  development checkout.
- `deploy-lease-plane.sh` has no default paths: set `UNITARES_REPO` and
  `UNITARES_LEASE_PLANE_DEPLOY`. The launchd template sets `KeepAlive` but not
  `UNITARES_SECRETS_ENV`; add it to the installed plist, or the service answers
  503 and the deploy script refuses.
- The runbook has the quiescence order for the dialectic migrations. Code older
  than migration 078 must not serve traffic.

**Documents.** This page, the RFC, `plexus-scope.md` and
`beam-coordination-kernel.md` describe one contract. The last three are listed as
single-writer files in the
[workflow conventions](github-workflow-conventions.md): check open pull requests
and run `git surface claim` before editing them. Keep the RFC at its path, because
migration 026's error text and the application moduledoc point to it.

## Other services on the same port

### File claims without BEAM

On a single install with the embedded private database, the Python governance
server answers on `127.0.0.1:8788` itself, for file claims only
(`src/lease_plane/file_claims.py`). It starts only if the port is free and
differs from the main port. `UNITARES_FILE_LEASES_ENABLED` set to `0`, `false` or
`off` turns it off. It uses the same tables, replies and bearer variable, plus a
published default bearer. It serves acquire, heartbeat, renew, release, status
and `/v1/health`. Differences from the BEAM plane:

- It accepts only `file:///` absolute paths, and does not reject `?`. It must
  produce the same file names as the SDK helper.
- Renew and release refuse an expired claim with 404, and status hides it.
- The only `release_reason` is `normal`, and `retry_after_hint_ms` is always
  5000.
- The lease object omits `active_effect_id` and both substrate fields, and a
  malformed UUID is 422.
- `/v1/health` returns only `ok` and `status`. There is no `GET /health`,
  identity binding, handoff, force-release, presence, effects or outbox
  forwarder, and `audit_session` is stored as given.

### Messages

`/v1/msg/send` and `/v1/msg/inbox` have their own contract:
[agent message transport](../proposals/active/agent-message-transport-v0.md).
Messages carry no authority, and reading marks them delivered. Limits: `ttl_s` 1
to 604800, envelope 64,000 bytes, inbox `limit` 1 to 100 (default 20), reply
depth 16 (409 `reply_depth_exceeded`), no message to oneself. Both routes always
require an identity proof. Keep `authorize_strict` there: gating them on the
binding mode would tie a confidentiality boundary to a rollout setting.

### Governed effects

`POST /v1/effects` records or executes a governed effect. The design is in the
[governed-effect plane](../proposals/active/governed-effect-plane-v0.md) and the
custody rules in [File-write custody](effect-custody-recheck.md). The code's
behaviour now:

- Required: `idempotency_key`, `custody_mode` (`record_only` or `execute`),
  `effect_type`, `surface`. Optional: `required_leases`, `payload`, `proposer`,
  `provenance`, `promotion`. Success is 202. It needs the bearer and does not read
  the identity-proof header.
- Top-level payload keys that look like credentials are refused with 422.
- `record_only` takes no lease. It reports what each surface would do and stores
  the proposal in `audit.events`, without raw payload bytes. The same key and
  digest replays; a different digest is 409. This is best effort, because
  `audit.events` has no unique key.
- Execute is off unless a variable is exactly `1`:
  `UNITARES_GOVERNED_EFFECT_EXECUTE_AGENT_SPAWN` (which also needs
  `AGENT_ORCHESTRATOR_BEARER_TOKEN`),
  `UNITARES_GOVERNED_EFFECT_EXECUTE_FILE_WRITE` (a dry run alone),
  `UNITARES_GOVERNED_EFFECT_EXECUTE_FILE_WRITE_COMMIT` (real writes; boot is
  refused without the previous one) and `UNITARES_GOVERNED_EFFECT_PROMOTION`.
  Every other effect type is 501. Real file writes need migration 052. Its header
  says to apply it by hand, but `scripts/dev/apply_migrations.py` makes no
  exception for it, so check the live schema for `effects.payloads`.
- Execute of either type needs governance to clear it affirmatively
  (`/v1/effect-veto`, 5 s). Any error blocks.
- `file_write` needs `surface`, `file://` plus `payload.path`, and its single
  required lease to be the same surface; a valid `proposer.agent_uuid`; and at
  most 1,048,576 bytes of content (`encoding: base64` is optional). It must open a
  fresh lease: a surface already held, even by the proposer, is `lease_held`. The
  writer needs `perl`, refuses symlinks anywhere in the path, hard-linked and
  non-regular files, and times out at 60 s.
- A failed write is rolled back. **Retry it with a new `idempotency_key`.** For
  `file_write`, a retry with the same key and content replays the stored record as
  202 with `ok: true` and writes nothing, whether its `status` is `committed`,
  `rejected`, `governance_blocked`, `persist_failed` or `dry_run`. A key used for a
  dry run therefore stays a dry run after commits are switched on. Only `revoked`,
  `custody_expired`, `custody_unavailable` and `effect_in_progress` run again.
  Check `status`, not only `ok`. The effect design intends a rolled-back write to
  re-execute; see the RFC's open items.
- A failed rollback is quarantined and keeps custody. A success that carries
  `mark_deferred` or `custody_retained` means the bytes were written but the lease
  is still reserved.
- `agent_spawn` goes to `AGENT_ORCHESTRATOR_URL` (default
  `http://127.0.0.1:8789`, 10 s) and cannot be undone. Only a committed spawn
  replays. A payload that names a launch profile may carry only `profile`, `vars`
  and `context_sha256`.
- Promotion from `record_only` to `execute` is for `file_write` only. It needs
  `record_only_effect_id`, `decision_standard_ref`, `approval_ref` and 1 to 16
  `evidence_refs` (each at most 512 bytes, no whitespace or credential-like
  text). The earlier effect must match in type, surface and payload hash, have a
  re-verified `medium` or `strong` identity tier, and can be used once.
- Crash recovery runs at boot and every 60 s
  (`effect_recovery_sweep_ms`; 0 disables the sweep). It writes only database
  marks and must never restore file bytes. It skips effects that still hold a
  fence. A file matching the payload is committed, one matching the pre-image is
  tombstoned, and anything else is quarantined.

| Status | `error` on `/v1/effects` |
|---|---|
| 403 | `governance_blocked` |
| 409 | `idempotency_conflict`, `promotion_mismatch`, `promotion_already_consumed`, `lease_held`, `revoked`, `custody_expired`, `effect_in_progress` |
| 422 | `schema_invalid`, `promotion_predecessor_not_found`, `promotion_predecessor_unverifiable`, `proposer_invalid`, `lease_ttl_too_short`, `path_required`, `surface_path_mismatch`, `content_required`, `bad_base64`, `payload_too_large`, `effect_write_failed` |
| 500 | `rollback_failed` (operator review needed), `internal` |
| 501 | `not_implemented`, `promotion_not_enabled`, `promotion_effect_type_not_supported` |
| 502 | `spawn_failed` |
| 503 | `persist_failed`, `promotion_lookup_failed`, `lease_acquire_failed`, `idempotency_lookup_failed`, `custody_unavailable` |

### Dialectic sessions

The plane serves `POST /v1/dialectic/session` (201 created, 200 exists),
`/phase`, `/reviewer`, `/reviewer/claim`, `/resolve`, `/resolve-with-effect`,
`POST /v2/dialectic/resolve-with-effect`, and `GET /v1/dialectic/presence`
(`limit` 1 to 500, default 100). Their identity kind is `dialectic_beam`.

- New callers must use the v2 resolve route, which requires
  `expected_transcript_revision` and `expected_awaiting_facilitation`.
  Migrations 075, 077 and 078 are prerequisites.
- Participant role checks on phase, reviewer and resolve apply in every binding
  mode.
- Refusals: 404 `session_not_found`; 422; 403 or 503 for identity; 503; and 409
  with a reason: `reviewer_recused`, `invalid_review_authorship`,
  `session_terminal`, `reviewer_write_refused`, `saga_in_flight`,
  `session_identity_mismatch`, `self_review_not_authorizing`,
  `session_phase_mismatch`, `session_revision_mismatch`,
  `session_facilitation_mismatch`, `session_activity_mismatch`,
  `saga_claim_lost` or `session_write_refused`.
- A resolution reserved for more than 120 s is treated as orphaned and reverted.
- `UNITARES_DIALECTIC_BEAM_RESOLUTION` on the Python side routes resolutions here
  and is off by default. `UNITARES_DIALECTIC_BEAM_LIVENESS=1` lets the plane fail
  a session with an assigned reviewer after 4 inactive hours; without it the
  watchers never write.

[Dialectic resolution effects](dialectic-resolution-effects.md) covers recovery.
