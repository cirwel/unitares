# Offline Record Export Reference

**Status:** Current operational reference for `unitares export`
(`scripts/ops/export_record.py`). For the quickstart summary, see
[User Manual §6.8](../manual/06-operating.md#68-exporting-the-record-for-offline-reading).

`unitares export` writes the UNITARES record to standalone files that can be
read without this server or its tooling. It reads PostgreSQL directly through
`psql` inside read-only transactions, so it works while the server is stopped
and changes nothing in the database.

It emits two standard shapes for legibility — neither adds a mechanism and
neither makes a claim about what the record shows:

- **Audit chains (`draft-sharif-agent-audit-trail-11`, posted 2026-11-21).**
  An individual Internet-Draft, not a standard: no IETF working group has
  adopted it, and the IETF 127 session on agent audit (2026-11-17) did not
  charter a working group. The export pins revision 11 because the draft
  changes often. Its author has filed IPR disclosures; see the draft's
  [datatracker page](https://datatracker.ietf.org/doc/draft-sharif-agent-audit-trail/).
- **OTLP/JSON traces and logs (OpenTelemetry GenAI semantic conventions
  v0.1.0).** Built on [`open-telemetry/semantic-conventions-genai`](https://github.com/open-telemetry/semantic-conventions-genai)
  (released 2026-11-21, core conventions v1.45.0). Status is Development, so
  attribute names may still change.

## Command and scope

```bash
./scripts/unitares export --agent <uuid> --out ./record-export
./scripts/unitares export --all --since 2026-12-01 --until 2026-12-08 --out ./week-export
./scripts/unitares export verify ./record-export
```

Homebrew installs expose the same subcommand as `unitares export`.

- **Scope:** pass `--agent <uuid>` (repeatable) or `--all --since <time>`
  (with optional `--until <time>`). Times are UTC; bare dates mean midnight
  UTC. Runs with no scope, `--all` without `--since`, or a future `--until`
  are refused.
- **Output directory:** must be new or empty. `--force` deletes only the files
  listed in the previous export's `MANIFEST.json` and leaves other files alone;
  before deleting anything, it refuses a `MANIFEST.json` not written by this
  exporter or any destination file absent from the prior manifest.
- **Python requirement:** exporting requires Python 3.11+ (it loads the
  repository's credential scrubber); `export verify` runs on older versions.

## Database selection and credentials

| Install | Default database source |
|---|---|
| Homebrew | `DB_POSTGRES_URL` from `native.env` |
| Docker Compose | Through the `postgres-age` container (Compose does not publish PostgreSQL) |
| Source checkout | `DB_POSTGRES_URL`, then `GOVERNANCE_DATABASE_URL`, then the local default |

`--dsn` and `--psql` override these defaults.

The exporter strips any password from the DSN and passes it to `psql` via
`PGPASSWORD`, never on `psql`'s command line where local users could read it
from the process list. A wrapper passed to `--psql` must forward `PGPASSWORD`
across container or host boundaries; the Compose path uses
`docker compose exec -e PGPASSWORD` (naming the variable without its value). A
`key=value` DSN containing `password=` is refused. Because a password passed
after `--dsn` appears on the exporter's own command line, prefer `PGPASSWORD`,
`~/.pgpass`, or `DB_POSTGRES_URL`.

## Bundle layout

| Path | Contents |
|---|---|
| `aat/<agent-uuid>.jsonl` | One hash-chained session per identity (one process instance), one record per line in RFC 8785 (JCS) form |
| `content.jsonl` | Scrubbed text that records only hash, keyed by `record_id` (omitted with `--no-content`) |
| `otel/traces.jsonl`, `otel/logs.jsonl` | One OTLP `TracesData` or `LogsData` object per line |
| `otel/collector-replay.yaml` | Sample OpenTelemetry Collector config that replays both OTLP files |
| `MANIFEST.json` | Exporter version, export time (UTC), scope, spec pins, per-file sha256/line counts, row counts per source, unmapped rows/event types, declared deviations, and trust policy |

Files are created `0600` and directories `0700`. Treat a bundle with the same
care as the database it came from.

## What is read

For each identity, the exporter reads:

- allowlisted identity and declared lineage columns;
- neutral check-ins (`core.checkpoints`);
- authored findings, with closure fields and supersession links;
- outcome events with `verification_source`;
- requested review sessions and authored review messages;
- tool usage (tool name, time, latency, success, error type).

**Explicitly excluded:**

- **Credentials and session keys:** never selects `api_key`, `api_key_hash`,
  or the identity metadata blob.
- **EISV estimator state:** never selects `eisv_*` columns, outcome detail
  beyond `prediction_id`, or paused-agent state (so exports work with the
  estimator off).
- **Tool arguments:** UNITARES does not store them, so they are not exported.
- **Self-referential outcomes:** `trajectory_validated` and `cirs_resonance`
  (the server scoring its own estimate) are excluded unless
  `--include-self-referential-outcomes` is passed, and labelled when included.
- **Unmapped rows:** lease-plane rows in `audit.tool_usage` (substrate
  heartbeats) and `audit.events` rows (grouped by event type) are counted in
  `MANIFEST.json` and not mapped.

## Row mapping

| Row | Audit record | OTLP |
|---|---|---|
| Identity | `lifecycle` / `session_start` genesis, phase `concurrent`, with declared parent (lineage grants no authority) | INTERNAL `invoke_agent` root span |
| Check-in | `tool_call` named by recorded producer (`sync_state`) | none |
| Finding stored | `tool_call` `store_finding`; status, closure, and supersession as an export-time snapshot | none |
| Outcome event | `tool_call` `record_result` (agent-reported) or `outcome_event` (server/external) | `gen_ai.evaluation.result` log record and root-span event (`unitares.outcome`) |
| Review requested | `escalation`, reason `review_requested` (`review_triggered` when system-opened), target `urn:unitares:dialectic:<id>` | `gen_ai.evaluation.result` (`unitares.review`) once ended (resolved or failed; escalated stays open) |
| Review message authored | `decision` `review_position` with `reasoning_hash` | none |
| Tool usage | `tool_call`; outcome `failure` on call failure | SERVER span `tools/call {tool}` |
| End of export | `lifecycle` / `session_end`, trigger `export`, with `session_hash` and `record_count` | none |

- **Audit `outcome` vs. work outcome:** the audit `outcome` field records
  whether the action executed (`success`, or `failure` for a failed tool call),
  never work quality. A failed test is a `success` recording whose
  `unitares_outcome` is `test_failed` with its `verification_source`; an
  agent-reported outcome is a claim. UNITARES-specific fields sit in
  `action_detail` under `unitares_*` keys.
- **Review resolutions:** the server writes resolutions (from converged
  reviewer positions, the sweeper, or timeout), so resolutions are never
  exported as an agent decision — only as state on the subject's review request
  (`resolution_recorded_by: server`) and its `unitares.review` evaluation. Each
  reviewer's position appears as its `review_position` record.
- **Two records per state-writing call:** normal server dispatch writes a
  tool-usage row (`tool_call`, `unitares_record_kind: invocation`), while a
  call that persists a check-in, finding, outcome, or review row also emits
  that row (`unitares_record_kind: stored_row`). They are unlinked because
  `audit.tool_usage` stores no foreign key to the written row; count tool calls
  from `invocation` records only.

## Declared deviations

Every chain's genesis record and `MANIFEST.json` carry the full deviation list.

### Audit chains (AAT draft-11)

- **Deterministic IDs:** `record_id` and `session_id` are UUIDv4-shaped values
  derived from SHA-256 of the source row, and export time lives only in
  `MANIFEST.json`, so re-exporting unchanged rows yields byte-identical chains.
- **Reconstructed phase:** post-genesis records carry phase `post_execution`.
- **Trust level & recording mode:** `trust_level` is `L0`, nothing is signed,
  `principal.authority_ref` is null (principal `urn:unitares:operator` unless
  `--principal-id` overrides), and `recording_mode` is `self` (weaker
  evidentiary class: neither server nor exporter is an independent recorder).
- **Consequential-action downgrades (Section 5.3):** the draft defaults
  consequential actions (such as deleting data) to `L2`+ unless a
  `trust_assignment` records a downgrade. Because the exporter classifies only
  from stored tool name and action using the fixed `unitares_trust_policy` in
  each genesis record, data-deleting calls (e.g. `agent` with action `delete`)
  stay `L0` with `trust_assignment` (`downgraded: true` + policy digest). Other
  consequential actions whose arguments or destinations are not stored (such as
  sending data to an external model host) cannot be recognized and stay `L0`
  without a `trust_assignment`.
- **Dual records:** one call can appear as both an `invocation` and a
  `stored_row` (above).
- **Defaults and snapshots:** `agent_version` is `0.0.0` unless a valid SemVer
  harness version was recorded. `parameters_hash` covers stored fields for
  check-ins, findings, and outcomes, and a fixed marker for tool usage. Mutable
  findings and review sessions reflect export-time snapshots. Windowed exports
  omit rows outside the window, and `session_end` marks the export boundary,
  not process exit.

### OTLP/JSON

- **Provenance:** every span sets
  `org.cirwel.unitares.provenance = reconstructed_from_record` (UNITARES does
  not run the agent; spans are reconstructed from stored rows).
- **Span timing:** tool spans end at the stored post-call timestamp and start
  `latency_ms` earlier. Review evaluations are timed at the session's last
  update with export-time state; in a windowed export they can fall after
  `--until`, and the root span widens to cover them.
- **Omitted GenAI attributes:** `gen_ai.conversation.id` is never set (a
  UNITARES session ID is a governance binding, not a conversation).
  `gen_ai.agent.name` is never set (only harness type, e.g. `claude`, is
  recorded, which the conventions advise against for agent name; it is placed
  in `org.cirwel.unitares.harness.type` and the root span is named
  `invoke_agent`). `schemaUrl` is omitted because the GenAI v0.1.0 schema is
  unpublished; scope attributes record the convention versions instead.

## Text and privacy

Following draft Section 12.1, audit records hold hashes and metadata only.
Hashed free text (check-in excerpts, finding summaries and details, review
messages, identity labels) is written to `content.jsonl` keyed by `record_id`
after the same best-effort credential scrubbing used for check-in excerpts
(`src/report_excerpt.py`).

- `unitares_content_sha256` is the SHA-256 of the JCS form of that record's
  `content.jsonl` entry (repeated as `reasoning_hash` on review messages and
  `context_hash` on review requests). Finding tags stay in the record,
  scrubbed the same way.
- `--no-content` omits `content.jsonl` while keeping hashes.
- OTLP files carry no text unless `--otel-content` is given, which adds
  bounded, scrubbed review explanations to evaluation events.
- Session IDs appear only as `csid:` digests.

## Verification and integrity limits

`./scripts/unitares export verify DIR` is a reading tool (not a gate) that
reports malformed input instead of crashing and exits `0` on success or `1`
naming the first broken record. It verifies:

- every chain (record links, hashes, genesis/close rules, required fields and
  vocabularies, `trust_assignment`, `session_hash`, `record_count`);
- per-file sha256 digests and line counts against `MANIFEST.json`;
- `content.jsonl` 1:1 presence and hash agreement for every content-hashing
  record (or absence when the manifest records `--no-content`);
- OTLP encoding rules (hex/non-zero IDs, string-encoded 64-bit integers, one
  signal per file);
- OTLP-to-chain cross-checks (every span/evaluation references a chain record;
  tool names, failures, outcome labels, and scores match; every tool-usage
  record, outcome, and ended review has its span or evaluation).

**What a passing check does and does not prove:** a passing check shows only
that the files match `MANIFEST.json` and that each chain is internally
consistent. Nothing is signed, so anyone who edits a file can recompute every
hash and digest and pass `verify`. An edit made after export shows only when
the sha256 of `MANIFEST.json` (printed by both `unitares export` and `verify`)
or a chain's `session_hash` is compared with a copy kept elsewhere since the
export. Neither shows that the database rows were complete or accurate, because
server audit writes are best effort.

## Replaying OTLP traces

Each line of `otel/traces.jsonl` and `otel/logs.jsonl` is one complete
OTLP/JSON request body. `otel/collector-replay.yaml` reads both files with the
Collector's `otlp_json_file` receiver (alpha) and forwards them to an OTLP
endpoint you configure:

- **Jaeger and Grafana Tempo:** accept OTLP over gRPC (`4317`) or HTTP
  (`4318`). Both store traces only, so evaluations appear as events on each
  root span.
- **Langfuse:** accepts OTLP over HTTP only and ingests traces, not logs.
- **Arize Phoenix:** accepts OTLP over gRPC; its HTTP endpoint accepts protobuf
  only, so replay through the Collector. Phoenix maps `gen_ai.*` attributes
  using an earlier convention release (v1.41.1), so some v0.1.0 attributes may
  not map.
