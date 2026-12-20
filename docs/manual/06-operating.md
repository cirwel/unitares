# 6 · Operating

[← Reading the record](05-reading-the-signals.md) · [Manual index](README.md) · [Next: Troubleshooting →](07-troubleshooting.md)

This chapter is the operator's orientation. The deep, living runbook is [`../operations/OPERATOR_RUNBOOK.md`](../operations/OPERATOR_RUNBOOK.md) — this is the map and the parts most readers actually need.

## 6.1 Database ownership

**PostgreSQL + AGE is the durable system of record for governance data** —
identity records, agent state, audit events, discoveries, dialectic, calibration,
and tool usage. There is no SQLite. Redis is currently the de-facto primary
runtime store for session and identity bindings. The server can start without
it only in degraded local-only mode, which is suitable for a demo but does not
provide production continuity.

```
PostgreSQL+AGE (5432)            Redis (6379)
  durable identity rows            live session bindings
  core.agent_state                 identity continuity
  audit.events / audit.outcome_events
  knowledge.discoveries / governance_graph (AGE)
  core.dialectic_sessions / core.dialectic_messages
  core.calibration
  audit.tool_usage
  lease_plane.* (lease plane state)
```

Operational guidance: do **not** create additional PostgreSQL instances, databases, or migration layers — it's a single-Postgres / schema-isolation model ([`../operations/database_architecture.md`](../operations/database_architecture.md)). The current schema is [`db/postgres/schema.sql`](../../db/postgres/schema.sql) plus [`db/postgres/migrations/`](../../db/postgres/migrations/); the dated (2026-04-10) data dictionary of one deployment, archived at [`../operations/archive/DATA_NOTES.md`](../operations/archive/DATA_NOTES.md), omits schemas added since.

## 6.2 Resident agents

Residents are optional agents that an operator chooses to run alongside the
server. A fresh install has **no configured resident fleet**. Use the public
MCP, REST, or [`unitares-sdk`](../../agents/sdk/) contract to integrate a resident;
its identity, capabilities, and schedule are deployment configuration.

The optional [`reference implementations`](../../agents/README.md) demonstrate
health checks, event monitoring, code watching, and metrics collection. Their
presence in a checkout does not enable those services. Configure the agents you
deploy through `UNITARES_RESIDENTS` and, if needed, a progress manifest
([`../operations/resident-roster.md`](../operations/resident-roster.md)). Keep
actual names, hosts, schedules, and service-manager configuration in your
deployment repository.

## 6.3 Security posture

UNITARES has run in production since November 2025 on a **single-operator fleet**. The deployment defaults assume a single trusted operator network; multi-tenant and internet-facing use needs a harder auth posture. See [`SCOPE_AND_THREAT_MODEL.md`](../SCOPE_AND_THREAT_MODEL.md#scope-and-threat-model) for the adversarial boundaries and the open gap in sustained adversarial testing.

- All services bind `127.0.0.1` by default; public exposure is an env-var-gated operator decision ([§3.5](03-running-the-server.md#35-exposing-beyond-loopback)).
- The lease plane **fails closed** if `LEASE_PLANE_BEARER_TOKEN` is unset. The Docker stack supplies a fixed, well-known default token; set your own before exposing port 8788.
- Agent identity uses keyed session bindings (`client_session_id`) and HMAC-signed `continuity_token` proofs (symmetric stack retained intentionally; lease-plane mutations use Ed25519 attestations), separate from transport bearer auth (`UNITARES_MCP_BEARER_TOKENS`).
- The dashboard is served by the governance server at `/dashboard` and reads through its REST API, not PostgreSQL directly; browsers authenticate with the REST token or passkey sign-in ([§3.4](03-running-the-server.md)).

**Multi-tenant or public-facing deployment needs a harder auth posture than the defaults.** Set bearer/OAuth gates and host allowlists before exposing anything. Vulnerability reports: [`../../SECURITY.md`](../../.github/SECURITY.md). Full scope and threat model: [`../SCOPE_AND_THREAT_MODEL.md`](../SCOPE_AND_THREAT_MODEL.md).

## 6.4 Tuning governance thresholds

Read thresholds with `config(action="get")`; change them with `config(action="set", thresholds={...})` (writes require a bound session whose agent carries the operator-granted `admin` tag; overrides are held in process memory and reset when the server restarts). Defaults and margin computation live in [`config/governance_config.py`](../../config/governance_config.py). Prefer leaving defaults in place until the falsifiability harness ([chapter 5](05-reading-the-signals.md#reading-the-instrument-and-evaluating-its-uses)) tells you a change helps on *your* fleet.

## 6.5 The operations doc map

Most readers can skip these; reach for them when the need is specific.

| Doc | When you need it |
|---|---|
| [`README.md`](../operations/README.md) | Full index of the operations docs |
| [`OPERATOR_RUNBOOK.md`](../operations/OPERATOR_RUNBOOK.md) | The primary production runbook |
| [`deployment-env-overlay.md`](../operations/deployment-env-overlay.md) | Keeping deployment-specific settings outside the checkout |
| [`cloud-deploy-runbook.md`](../operations/cloud-deploy-runbook.md) | Running the server on a cloud host |
| [`RELEASE_PROCESS.md`](../operations/RELEASE_PROCESS.md) | How releases are cut and promoted |
| [`DEFINITIVE_PORTS.md`](../operations/DEFINITIVE_PORTS.md) | Port assignments across services |
| [`database_architecture.md`](../operations/database_architecture.md) | Single-Postgres / schema-isolation model |
| [`schema.sql`](../../db/postgres/schema.sql) | The current database schema; [`database_architecture.md`](../operations/database_architecture.md) gives ownership. The dated 2026-04-10 data dictionary is archived at [`archive/DATA_NOTES.md`](../operations/archive/DATA_NOTES.md) |
| [`DEPLOYMENT_DATA_CAVEAT.md`](../operations/DEPLOYMENT_DATA_CAVEAT.md) | What the cited deployment numbers do and don't mean |
| [`resident-roster.md`](../operations/resident-roster.md) | Configuring the resident set |
| [`branch-hygiene-runbook.md`](../operations/branch-hygiene-runbook.md) | Resident branch-hygiene sweep |
| [`lease-plane-operator-runbook.md`](../operations/lease-plane-operator-runbook.md) | Elixir lease-plane operations |
| [`github-workflow-conventions.md`](../operations/github-workflow-conventions.md) | Branch naming + draft-PR delivery contract |

## 6.6 Multi-agent coordination (advanced)

For fleets that coordinate, the **CIRS protocol** ([`../guides/CIRS_PROTOCOL.md`](../guides/CIRS_PROTOCOL.md)) defines the message types agents use to hand off and synchronize. The **lease plane** (port `8788`) is the Elixir/OTP coordination layer for single-writer surfaces. Both are specialized — you don't need them for a basic governed fleet.

## 6.7 Updates and backups

On a Docker install, `./scripts/unitares update --check` reports whether a newer release is published, and `./scripts/unitares update` moves to it. Before it applies any migration it stops the writers and dumps the database to `~/.unitares/backups/` (or `UNITARES_BACKUP_DIR`); a failed migration or rebuild puts the previous release's code back, unless the attempt advanced the protected dialectic schema (or the schema afterwards cannot be read), in which case it leaves the new release checked out with the writers stopped for you to repair forward. A rollback restores code only, never the database: the script reports which release the code is at and which schema the database is at. [Updating](02-install.md#updating) has the full behavior, and the one-time step for installs made before the command existed.

These dumps are taken only when a release brings migrations. They are gzipped plain SQL, readable only by your account, and nothing prunes them, so clear old ones yourself. They are not a backup schedule; for one, run `pg_dump` on a timer yourself.

## 6.8 Exporting the record for offline reading

`unitares export` writes the record to files that someone can read without this server or its tooling. It reads PostgreSQL directly through `psql`, inside read-only transactions, so it works while the server is stopped and changes nothing in the database. It writes two standard shapes. Both are for legibility: neither adds a mechanism, and neither makes a claim about what the record shows.

- **Audit chains in the shape of the IETF draft `draft-sharif-agent-audit-trail-11`** (posted 2026-11-21). This is an individual Internet-Draft. It is not a standard, no IETF working group has adopted it, and the IETF 127 session on agent audit (2026-11-17) did not charter a working group. The draft changes often, so the export pins revision 11. Its author has filed IPR disclosures against it; see the draft's [datatracker page](https://datatracker.ietf.org/doc/draft-sharif-agent-audit-trail/).
- **OTLP/JSON traces under the OpenTelemetry GenAI semantic conventions v0.1.0** ([`open-telemetry/semantic-conventions-genai`](https://github.com/open-telemetry/semantic-conventions-genai), released 2026-11-21, built on core conventions v1.45.0). Their status is Development, so attribute names may still change.

```bash
./scripts/unitares export --agent <uuid> --out ./record-export
./scripts/unitares export --all --since 2026-12-01 --until 2026-12-08 --out ./week-export
./scripts/unitares export verify ./record-export
```

A Homebrew install runs the same commands as `unitares export`. Name one or more identities with `--agent` (repeatable), or export every identity with rows in a window with `--all --since` (and optionally `--until`). Times are UTC; a bare date means midnight UTC. A run with no scope, `--all` without `--since`, or an `--until` in the future is refused. The output directory must be new or empty; `--force` removes the files the previous export's `MANIFEST.json` lists and leaves anything else alone. Before removing anything, it refuses a `MANIFEST.json` this exporter did not write, and a file where the new bundle writes one that the previous manifest does not list. The export needs Python 3.11 or later, because it loads the repository's credential scrubber; `export verify` runs on older versions too.

**Which database it reads.** A Homebrew install reads `DB_POSTGRES_URL` from its `native.env`. A Docker Compose install reads through its `postgres-age` container, since Compose does not publish PostgreSQL. A source install uses `DB_POSTGRES_URL`, then `GOVERNANCE_DATABASE_URL`, then the local default. `--dsn` and `--psql` override all of these. The password is taken out of the DSN and passed to `psql` in `PGPASSWORD`, never on a command line, where other local users could read it in the process list; this holds for a wrapper named by `--psql` too, which must forward `PGPASSWORD` if it crosses into a container or another host. A DSN that would still carry a password after that (a `key=value` string with `password=`) is refused. The Docker Compose path forwards the password into the `postgres-age` container with `docker compose exec -e PGPASSWORD`, which names the variable without its value. A password typed after `--dsn` is on the exporter's own command line, so prefer `PGPASSWORD`, `~/.pgpass`, or `DB_POSTGRES_URL` for it.

**The bundle.**

| Path | Contents |
|---|---|
| `aat/<agent-uuid>.jsonl` | One hash-chained session per identity (an identity is one process instance), one record per line in RFC 8785 (JCS) form |
| `content.jsonl` | The scrubbed text the records only hash, keyed by `record_id` |
| `otel/traces.jsonl`, `otel/logs.jsonl` | One OTLP `TracesData` or `LogsData` object per line |
| `otel/collector-replay.yaml` | A sample OpenTelemetry Collector configuration that replays the two OTLP files |
| `MANIFEST.json` | Exporter version, export time (UTC), scope, spec pins, per-file sha256 and line counts, row counts per source, the rows and event types not mapped, the declared deviations, and the trust policy |

Files are created `0600` and directories `0700`. Treat a bundle with the same care as the database it came from.

**What is read.** For each identity: its allowlisted identity and declared lineage columns; neutral check-ins (`core.checkpoints`); the findings it authored, with closure fields and supersession links; its outcome events with their `verification_source`; review sessions it asked for, and the review messages it wrote; and its tool usage (tool name, time, latency, success, error type). The export never selects credential columns (`api_key`, `api_key_hash`) or the identity metadata blob that holds session keys. It reads no EISV values: no `eisv_*` column, no outcome detail beyond the `prediction_id`, no paused-agent state. It therefore works with the estimator off. Tool arguments are not stored by UNITARES, so they are not exported. `trajectory_validated` and `cirs_resonance` outcomes are the server scoring its own estimate; they are left out unless `--include-self-referential-outcomes` is given, and labelled when included. Lease-plane rows in `audit.tool_usage` are substrate heartbeats, not tool calls; they are counted in the manifest and not mapped. `audit.events` rows are counted by event type and not mapped.

**How rows map.**

| Row | Audit record | OTLP |
|---|---|---|
| Identity | `lifecycle` / `session_start` genesis, phase `concurrent`, with the declared parent (lineage grants no authority) | INTERNAL `invoke_agent` root span |
| Check-in | `tool_call` named by the recorded producer (`sync_state`) | none |
| Finding the agent stored | `tool_call` `store_finding`; status, closure and supersession as an export-time snapshot | none |
| Outcome event | `tool_call` `record_result` when the agent reported it, `outcome_event` when the server or an external channel recorded it | `gen_ai.evaluation.result` log record and root-span event (`unitares.outcome`) |
| Review the agent asked for | `escalation`, reason `review_requested` (`review_triggered` when the system opened it), target `urn:unitares:dialectic:<id>` | `gen_ai.evaluation.result` (`unitares.review`) once the session ended (resolved or failed; an escalated session is still open) |
| Review message the agent wrote | `decision` `review_position` with `reasoning_hash` | none |
| Tool usage | `tool_call`; outcome `failure` when the call failed | SERVER span `tools/call {tool}` |
| End of the export | `lifecycle` / `session_end`, trigger `export`, with `session_hash` and `record_count` | none |

The audit `outcome` field says whether the recorded action happened (`success`, or `failure` for a failed tool call). It never carries a work outcome: a failed test is a successful recording whose `unitares_outcome` says `test_failed`, with its `verification_source`. An outcome the agent reported about itself is a claim. UNITARES-specific fields sit in `action_detail` under `unitares_*` keys.

A review session's resolution is not exported as anyone's decision. The server writes it, from the reviewers' converged positions or when its sweeper or a timeout closes the session, so it appears only as the state of the subject's review request (`resolution_recorded_by: server`) and as that subject's `unitares.review` evaluation. Each reviewer's own position is its `review_position` record.

One call can appear as two records. Each call the server dispatches normally writes a tool-usage row, exported as a `tool_call` with `unitares_record_kind: invocation`. A call that stores something (a check-in, a finding, an outcome, a review request or message) also leaves that stored row, exported as its own record with `unitares_record_kind: stored_row`. The two are not linked, because the tool-usage row keeps no reference to the row the call stored. Count calls from the `invocation` records only.

**Declared deviations.** The genesis record of every chain and the manifest carry the full list. In short:

- `record_id` and `session_id` are UUIDv4-shaped values derived from SHA-256 of the source row, not freshly generated, so re-exporting unchanged rows gives byte-identical chains. The export time is kept in `MANIFEST.json` only, for the same reason.
- Records are reconstructed after the fact, so every record after the genesis has phase `post_execution`.
- `trust_level` is `L0`, nothing is signed, `principal.authority_ref` is null (the principal is `urn:unitares:operator` unless `--principal-id` says otherwise), and `recording_mode` is declared `self` as the weaker evidentiary class. The server and the exporter wrote these records, and neither is an independent recorder in the draft's sense.
- The draft (Section 5.3) defaults consequential actions, such as deleting data, to `L2` or above unless a `trust_assignment` records a downgrade. The export classifies only from the stored tool name and action, with a small fixed policy carried in each genesis record (`unitares_trust_policy`): a call that deletes data, such as `agent` with action `delete`, keeps `L0` and carries `trust_assignment` with `downgraded: true` and the policy's digest. Tool arguments and call destinations are not stored, so other consequential actions, for example data sent to an outside model host, cannot be recognized and stay `L0` without a `trust_assignment`.
- One call can appear as two records (an `invocation` and a `stored_row`), as described above.
- `agent_version` is `0.0.0` unless a valid SemVer harness version was recorded.
- `parameters_hash` covers the stored fields for check-ins, findings and outcomes, and a fixed marker for tool usage, whose arguments are not stored.
- Findings and review sessions change in place; their state fields are a snapshot at export time.
- A windowed export leaves out rows outside the window, and the closing `session_end` marks the end of the export, not the end of the process.

On the OTLP side, every span carries `org.cirwel.unitares.provenance = reconstructed_from_record`: UNITARES does not run the agent, so spans are derived from the record, not observed. Tool spans end at the stored usage time, which the server writes after the call returns, and start `latency_ms` earlier. `gen_ai.conversation.id` is never set, because a UNITARES session id is a governance binding, not a conversation. `gen_ai.agent.name` is not set either: the only name recorded is the harness type (for example `claude`), a product type name that the conventions advise against for that attribute, so it goes in `org.cirwel.unitares.harness.type` and the root span is named `invoke_agent`. A review evaluation is timed at the review session's last update and carries its state at export time, so in a windowed export it can fall after `--until`; the root span is widened to cover it. No `schemaUrl` is written, because the GenAI conventions have no published schema yet; the scope attributes record the convention versions instead.

**Text and privacy.** The draft (Section 12.1) keeps raw input and output out of audit records, so the records carry hashes and metadata only. The text they hash (check-in excerpts, finding summaries and details, review messages, identity labels) goes to `content.jsonl`, keyed by `record_id`, after the same best-effort credential scrubbing applied to check-in excerpts. `unitares_content_sha256` in a record is the SHA-256 of the JCS form of that record's content entry; a review message carries the same value as its `reasoning_hash`, and a review request as its `context_hash`. Finding tags stay in the record, scrubbed the same way. `--no-content` leaves `content.jsonl` out; the hashes stay. The OTLP files carry no text unless `--otel-content` is given, which adds scrubbed review explanations, cut to a bounded length, to evaluation events. Session ids appear only as `csid:` digests.

**Checking a bundle.** `./scripts/unitares export verify DIR` recomputes every chain (record links, hashes, genesis and close rules, required fields and vocabularies, `trust_assignment`, `session_hash` and `record_count`), checks each file against the manifest's sha256 and line count, checks that `content.jsonl` holds exactly one entry for each record that hashes content and that each entry matches its record's hash (a `--no-content` bundle has no `content.jsonl`, and its manifest says so), checks the OTLP encoding rules (hex ids, non-zero ids, string-encoded 64-bit integers, one signal per file), and checks that the OTLP files agree with the chains: every span and evaluation names a record in a chain, tool names, failures, outcome labels and scores match, and every tool-usage record, outcome and ended review has its span or evaluation. It reports malformed input instead of failing on it. It exits 0 when everything checks out and 1 otherwise, naming the record where a chain breaks. It is a reading tool, not a gate.

A passing check shows only that the files match `MANIFEST.json` and that each chain is internally consistent. Nothing is signed, so anyone who edits a file can recompute every hash and digest, and the edited bundle passes too. An edit made after export shows only when the sha256 of `MANIFEST.json`, or a chain's `session_hash`, is compared with a copy kept elsewhere since the export. `unitares export` prints the `MANIFEST.json` sha256 when it finishes, and `verify` prints it again for that comparison. Neither shows that the database rows were complete or accurate, because the server's audit writes are best effort.

**Replaying the traces.** Each line of `otel/traces.jsonl` and `otel/logs.jsonl` is one complete OTLP/JSON request body. `otel/collector-replay.yaml` reads both files with the Collector's `otlp_json_file` receiver (alpha) and sends them to an OTLP endpoint you set. Which backend shows what:

- **Jaeger and Grafana Tempo** take OTLP over gRPC (4317) or HTTP (4318). They store traces, not logs, so the evaluation results show up as events on each root span.
- **Langfuse** takes OTLP over HTTP only and ingests traces, not logs.
- **Arize Phoenix** takes OTLP over gRPC; its HTTP endpoint accepts protobuf only, so send it through the Collector. Phoenix converts `gen_ai.*` attributes to its own model at ingest using the names of an earlier convention release (v1.41.1), so some v0.1.0 attributes may not map.

---

[← Reading the record](05-reading-the-signals.md) · [Manual index](README.md) · [Next: Troubleshooting →](07-troubleshooting.md)
