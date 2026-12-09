"""scripts/ops/export_record.py: the offline AAT-shaped and OTLP/JSON export.

Most tests drive the builder from fixture rows; no database is needed. The
last test seeds governance_test and runs the exporter through psql, and skips
when that database is not reachable.
"""

from __future__ import annotations

import importlib.util
import json
import re
import stat
import struct
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("export_record", REPO_ROOT / "scripts" / "ops" / "export_record.py")
er = importlib.util.module_from_spec(SPEC)
sys.modules["export_record"] = er
SPEC.loader.exec_module(er)


AGENT = "6f1c2d4e-1111-4abc-8def-000000000001"
PARENT = "6f1c2d4e-1111-4abc-8def-000000000000"
OTHER = "0a0b0c0d-2222-4abc-8def-000000000002"

IDENTITY = {
    "agent_id": AGENT,
    "agent_label": "label-zeta ghp_abcdefghijklmnopqrstuvwxyz0123456789",
    "agent_status": "active",
    "agent_created_at": "2026-12-01T10:00:00+00:00",
    "identity_identity_id": 7,
    "identity_created_at": "2026-12-01T10:00:00.5+00:00",
    "identity_status": "active",
    "identity_parent_agent_id": PARENT,
    "identity_spawn_reason": "explicit",
}

ROWS = [
    ("checkpoint", {
        "checkpoint_id": "11111111-1111-4111-8111-111111111111", "seq": 1, "prev_checkpoint_id": None,
        "recorded_at": "2026-12-01T10:05:00+00:00",
        "report_excerpt": "Fixed the bug; key sk-ant-abcdefghijklmnop0123456789",
        "provenance": {
            "producer": "sync_state", "producer_version": "1", "epistemic_class": "agent_report",
            "identity_tier": "strong", "proof_origin": "caller_asserted", "transport": "mcp",
            "unexpected": "dropped",
        },
    }),
    ("finding", {
        "id": "2026-12-01T10:06:00.000000", "type": "bug_found", "severity": "high", "status": "resolved",
        "summary": "Race in the writer", "details": "Long details", "tags": ["race"], "response_to_id": None,
        "response_type": None, "closure_class": "fix_verified", "closure_evidence": {"observed": "ok"},
        "created_at": "2026-12-01T10:06:00+00:00", "updated_at": "2026-12-02T10:00:00+00:00",
        "resolved_at": "2026-12-02T10:00:00+00:00", "superseded_by": [], "supersedes": ["older-finding"],
    }),
    ("tool_usage", {
        "ts": "2026-12-01T10:07:00.25+00:00", "usage_id": "33333333-3333-4333-8333-333333333333",
        "session_id": "agent-6f1c2d4e", "tool_name": "knowledge", "latency_ms": 250, "success": True,
        "error_type": None, "action": "store",
    }),
    ("tool_usage", {
        "ts": "2026-12-01T10:08:00+00:00", "usage_id": "44444444-4444-4444-8444-444444444444",
        "session_id": "csid:0123456789abcdef01234567", "tool_name": "outcome_event", "latency_ms": None,
        "success": False, "error_type": "validation_error", "action": None,
    }),
    ("outcome", {
        "ts": "2026-12-01T10:09:00+00:00", "outcome_id": "55555555-5555-4555-8555-555555555555",
        "session_id": None, "outcome_type": "test_passed", "outcome_score": 1.0, "is_bad": False,
        "verification_source": "external_signal", "prediction_id": None,
    }),
    ("outcome", {
        "ts": "2026-12-01T10:10:00+00:00", "outcome_id": "66666666-6666-4666-8666-666666666666",
        "session_id": "raw-session", "outcome_type": "task_completed", "outcome_score": 0.8, "is_bad": False,
        "verification_source": "agent_reported_tool_result", "prediction_id": "pred-1",
    }),
    ("review_request", {
        "session_id": "abc123", "paused_agent_id": AGENT, "reviewer_agent_id": OTHER,
        "created_at": "2026-12-01T10:11:00+00:00", "updated_at": "2026-12-01T11:00:00+00:00",
        "status": "resolved", "phase": "resolved", "session_type": "review", "trigger_source": "manual",
        "dispute_type": None, "discovery_id": None, "reason": "please review", "topic": "the fix",
        "resolution_action": "resume", "resolution_root_cause": "race", "resolution_reasoning": "agreed",
    }),
    ("review_message", {
        "message_id": 42, "session_id": "abc123", "message_type": "thesis",
        "timestamp": "2026-12-01T10:12:00+00:00", "agrees": None, "root_cause": "race",
        "reasoning": "reasoning-omega-text", "proposed_conditions": ["add lock"], "concerns": None,
    }),
    ("review_resolution", {
        "session_id": "zzz999", "updated_at": "2026-12-01T11:00:00+00:00", "status": "resolved",
        "phase": "resolved", "resolution_action": "resume", "resolution_root_cause": "x",
        "resolution_reasoning": "agreed", "resolution_conditions": ["lock"], "named_in": "verdict_agent_id",
    }),
]

ROW_KEYS = {
    "checkpoint": ("recorded_at", "checkpoint_id"), "finding": ("created_at", "id"),
    "outcome": ("ts", "outcome_id"), "tool_usage": ("ts", "usage_id"),
    "review_request": ("created_at", "session_id"), "review_resolution": ("updated_at", "session_id"),
    "review_message": ("timestamp", "message_id"),
}


class FixtureSource:
    """Stands in for DatabaseSource: same interface, rows sorted the way the SQL sorts them."""

    notes = ["fixture"]
    orphan_agent_ids = 0

    def __init__(self, identities=None, rows=None, harness=None, counts=None):
        self.identities = identities if identities is not None else [IDENTITY]
        self.rows_by_agent = rows if rows is not None else {AGENT: ROWS}
        self.harness_by_agent = harness or {}
        self.counts = counts or {AGENT: {"audit.tool_usage.lease_plane": 3, "audit.events": {"knowledge_write": 2}}}

    def agents(self):
        return list(self.identities)

    def harness(self, agent_id):
        return self.harness_by_agent.get(agent_id)

    def rows(self, identity, counts):
        for key, value in self.counts.get(identity["agent_id"], {}).items():
            counts[key] = value
        rows = self.rows_by_agent.get(identity["agent_id"], [])

        def key(item):
            kind, row = item
            ts, rid = ROW_KEYS[kind]
            return er.parse_ts(row[ts]), kind, str(row[rid])

        yield from sorted(rows, key=key)


def export(tmp_path, name="out", source=None, scope=None, **kwargs):
    out = tmp_path / name
    scope = scope or er.Scope(agent_ids=[AGENT], since=None, until=None)
    manifest = er.export_bundle(source or FixtureSource(), scope, out, exported_at="2026-12-09T00:00:00.000000Z", **kwargs)
    return out, manifest


def chain_records(out, agent=AGENT):
    return [json.loads(line) for line in (out / "aat" / f"{agent}.jsonl").read_text().splitlines()]


# --- JCS (RFC 8785) -------------------------------------------------------------

# RFC 8785 Appendix B, Table 1: IEEE 754 bit patterns and their JSON form.
RFC8785_NUMBERS = [
    ("0000000000000000", "0"), ("8000000000000000", "0"), ("0000000000000001", "5e-324"),
    ("8000000000000001", "-5e-324"), ("7fefffffffffffff", "1.7976931348623157e+308"),
    ("ffefffffffffffff", "-1.7976931348623157e+308"), ("4340000000000000", "9007199254740992"),
    ("c340000000000000", "-9007199254740992"), ("4430000000000000", "295147905179352830000"),
    ("44b52d02c7e14af5", "9.999999999999997e+22"), ("44b52d02c7e14af6", "1e+23"),
    ("44b52d02c7e14af7", "1.0000000000000001e+23"), ("444b1ae4d6e2ef4e", "999999999999999700000"),
    ("444b1ae4d6e2ef4f", "999999999999999900000"), ("444b1ae4d6e2ef50", "1e+21"),
    ("3eb0c6f7a0b5ed8c", "9.999999999999997e-7"), ("3eb0c6f7a0b5ed8d", "0.000001"),
    ("41b3de4355555553", "333333333.3333332"), ("41b3de4355555554", "333333333.33333325"),
    ("41b3de4355555555", "333333333.3333333"), ("41b3de4355555556", "333333333.3333334"),
    ("41b3de4355555557", "333333333.33333343"), ("becbf647612f3696", "-0.0000033333333333333333"),
    ("43143ff3c1cb0959", "1424953923781206.2"),
]


@pytest.mark.parametrize("bits,expected", RFC8785_NUMBERS)
def test_jcs_number_vectors_rfc8785_appendix_b(bits, expected):
    value = struct.unpack(">d", bytes.fromhex(bits))[0]
    assert er.es_number(value) == expected


@pytest.mark.parametrize("bits", ["7fffffffffffffff", "7ff0000000000000"])
def test_jcs_rejects_nan_and_infinity(bits):
    with pytest.raises(ValueError):
        er.jcs({"n": struct.unpack(">d", bytes.fromhex(bits))[0]})


def test_jcs_integers_and_minus_zero():
    assert er.jcs([1, -0.0, 1.0, 500.00, 2 ** 53, True, None]) == b"[1,0,1,500,9007199254740992,true,null]"
    assert er.es_number(2 ** 68) == "295147905179352830000"


def test_jcs_rfc8785_section_3_2_sample_bytes():
    # Section 3.2.2 input, parsed; Section 3.2.4 expected UTF-8 bytes. The JSON
    # text is assembled with BS so its escape sequences reach json.loads intact.
    BS = chr(92)
    string_literal = (
        '"' + BS + "u20ac$" + BS + "u000F" + BS + "u000aA'" + BS + "u0042" + BS + "u0022"
        + BS + "u005c" + BS + BS + BS + '"' + BS + '/"'
    )
    parsed = json.loads(
        '{"numbers": [333333333.33333329, 1E30, 4.50, 2e-3, 0.000000000000000000000000001], '
        '"string": ' + string_literal + ', "literals": [null, true, false]}'
    )
    expected = bytes.fromhex("""
        7b 22 6c 69 74 65 72 61 6c 73 22 3a 5b 6e 75 6c 6c 2c 74 72
        75 65 2c 66 61 6c 73 65 5d 2c 22 6e 75 6d 62 65 72 73 22 3a
        5b 33 33 33 33 33 33 33 33 33 2e 33 33 33 33 33 33 33 2c 31
        65 2b 33 30 2c 34 2e 35 2c 30 2e 30 30 32 2c 31 65 2d 32 37
        5d 2c 22 73 74 72 69 6e 67 22 3a 22 e2 82 ac 24 5c 75 30 30
        30 66 5c 6e 41 27 42 5c 22 5c 5c 5c 5c 5c 22 2f 22 7d
    """)
    assert er.jcs(parsed) == expected


def test_jcs_key_order_is_utf16_code_units():
    # RFC 8785 Section 3.2.3 sorting test data and expected value order.
    data = {
        chr(0x20AC): "Euro Sign", chr(0x0D): "Carriage Return", chr(0xFB33): "Hebrew Letter Dalet With Dagesh",
        "1": "One", chr(0x1F600): "Emoji: Grinning Face", chr(0x80): "Control",
        chr(0xF6): "Latin Small Letter O With Diaeresis",
    }
    values = re.findall(r':"([^"]*)"', er.jcs(data).decode("utf-8"))
    assert values == [
        "Carriage Return", "One", "Control", "Latin Small Letter O With Diaeresis", "Euro Sign",
        "Emoji: Grinning Face", "Hebrew Letter Dalet With Dagesh",
    ]


def test_jcs_rejects_lone_surrogates_and_escapes_controls():
    with pytest.raises(ValueError):
        er.jcs(chr(0xD800))
    BS = chr(92)
    text = "a" + chr(1) + chr(0x1F) + chr(8) + chr(9) + chr(10) + chr(12) + chr(13) + '"' + BS + chr(0x2028)
    expected = (
        '"a' + BS + "u0001" + BS + "u001f" + BS + "b" + BS + "t" + BS + "n" + BS + "f" + BS + "r"
        + BS + '"' + BS + BS + chr(0x2028) + '"'
    )
    assert er.jcs(text) == expected.encode("utf-8")


def test_jcs_matches_aps_conformance_chain_fixture():
    """aps-conformance-suite interop/sharif-aat-03/corpus/AAT-CHAIN-01.json (Apache-2.0).

    Record 2's prev_hash is SHA-256 over the JCS form of record 1, signature
    included (draft Section 6.1 and the Section 6.2 note).
    """
    record_1 = {
        "action_detail": {"event": "session_start", "new_state": "active", "recording_mode": "self", "trigger": "fixture"},
        "action_type": "lifecycle",
        "agent_id": "urn:agent:fixture-bot.lab.example",
        "agent_version": "1.0.0",
        "outcome": "success",
        "parent_record_id": None,
        "prev_hash": None,
        "record_id": "a1000000-0000-4000-8000-000000000001",
        "record_phase": "concurrent",
        "session_id": "a1b2c3d4-e5f6-4890-abcd-ef1234567890",
        "signature": "qWS8XuVB3wAOC19ly1fjCP8kIXuX_eJ2bqzOI_dBa6z9rA_3Tt4Z5xk4Aw4x3t0y-k27jpguuYnMoRg0GuFOZw==",
        "timestamp": "2026-09-11T20:00:00.000Z",
        "trust_level": "L1",
    }
    assert er.jcs_sha256(record_1) == "5fabd7efe04589652cc7955aea2e8369c9798189e93f0e3f45c49d69bfdab428"


# --- ids and time --------------------------------------------------------------


def test_derived_ids_are_uuid4_shaped_and_stable():
    a = er.derived_uuid4("row", "audit.tool_usage", "x")
    assert er.UUID4_RE.match(a)
    assert a == er.derived_uuid4("row", "audit.tool_usage", "x")
    assert a != er.derived_uuid4("row", "audit.tool_usage", "y")


def test_timestamps_parse_and_format_utc_microseconds():
    assert er.format_ts(er.parse_ts("2026-12-01T10:07:00.25+00:00")) == "2026-12-01T10:07:00.250000Z"
    assert er.parse_ts("2026-12-01T03:00:00-07:00") == er.parse_ts("2026-12-01T10:00:00Z")
    with pytest.raises(ValueError):
        er.parse_ts("2026-12-01 10:00")


def test_session_ref_digests_every_raw_session_id():
    assert er.session_ref("raw-session").startswith("csid:")
    assert len(er.session_ref("raw-session")) == len("csid:") + 24
    assert er.session_ref("csid:0123456789abcdef01234567") == "csid:0123456789abcdef01234567"
    assert er.session_ref(None) is None


# --- SQL: what is selected ---------------------------------------------------------

ALL_PRESENT = {
    "core.agents": frozenset({"id", "api_key", "label", "status", "created_at", "archived_at", "parent_agent_id",
                              "spawn_reason", "notes", "purpose", "tags"}),
    "core.identities": frozenset({"identity_id", "agent_id", "api_key_hash", "created_at", "status", "metadata",
                                  "metadata_tsv", "parent_agent_id", "spawn_reason", "lineage_declared_at",
                                  "provisional_lineage", "disabled_at"}),
    "core.checkpoints": frozenset({"checkpoint_id", "identity_id", "seq", "prev_checkpoint_id", "recorded_at",
                                   "report_excerpt", "provenance", "idempotency_key_digest", "request_digest",
                                   "accepted_attempt_id"}),
    "knowledge.discoveries": frozenset(er.STREAM_COLUMNS["knowledge.discoveries"]) | {"provenance", "provenance_chain", "search_vector"},
    "knowledge.discovery_edges": frozenset({"src_id", "dst_id", "edge_type", "created_at"}),
    "audit.outcome_events": frozenset(er.STREAM_COLUMNS["audit.outcome_events"]) | {
        "agent_id", "detail", "eisv_e", "eisv_i", "eisv_s", "eisv_v", "eisv_phi", "eisv_verdict",
        "eisv_coherence", "eisv_regime"},
    "audit.tool_usage": frozenset(er.STREAM_COLUMNS["audit.tool_usage"]) | {"agent_id", "payload"},
    "core.dialectic_sessions": frozenset(er.STREAM_COLUMNS["core.dialectic_sessions"]) | {
        "paused_agent_state_json", "resolution_json", "quorum_result", "quorum_reviewer_ids"},
    "core.dialectic_messages": frozenset(er.STREAM_COLUMNS["core.dialectic_messages"]) | {"agent_id", "signature", "observed_metrics"},
    "audit.events": frozenset({"ts", "agent_id", "event_type", "payload"}),
}


def all_sql():
    return "\n".join([
        er.present_columns_sql(),
        er.identities_sql(ALL_PRESENT, [AGENT]),
        er.activity_sql(ALL_PRESENT, "2026-12-01T00:00:00.000000Z", None, False),
        er.harness_sql(ALL_PRESENT, [AGENT], "2026-12-09T00:00:00.000000Z"),
        er.stream_sql(ALL_PRESENT, AGENT, 7, "2026-12-01T00:00:00.000000Z", None, False),
        er.stream_sql(ALL_PRESENT, AGENT, 7, None, None, True),
    ])


@pytest.mark.parametrize("column", sorted(er.FORBIDDEN_COLUMNS))
def test_credential_and_estimator_columns_are_never_selected(column):
    sql = all_sql()
    assert not re.search(rf"(?<![A-Za-z0-9_']){re.escape(column)}(?![A-Za-z0-9_])", sql), column


def test_json_columns_are_read_one_key_at_a_time():
    sql = all_sql()
    assert re.findall(r"\bdetail\b[^,)\s]*", sql) == ["detail->>'prediction_id'"] * 2
    assert set(re.findall(r"\bt\.payload\S*", sql)) == {"t.payload->>'action'"}
    assert "resolution_json->'signature" not in sql
    for statement in (er.identities_sql(ALL_PRESENT, [AGENT]), er.stream_sql(ALL_PRESENT, AGENT, 7, None, None, False)):
        assert "SET default_transaction_read_only = on" in statement
        assert "READ ONLY" in statement
        assert not re.search(r"\b(INSERT|UPDATE|DELETE|TRUNCATE|DROP|ALTER|CREATE)\b", statement)


def test_lease_rows_and_self_referential_outcomes_are_counted_not_streamed():
    sql = er.stream_sql(ALL_PRESENT, AGENT, 7, None, None, False)
    assert "t.tool_name NOT LIKE 'lease.%'" in sql
    assert "o.outcome_type NOT IN ('trajectory_validated', 'cirs_resonance')" in sql
    assert "audit.outcome_events.self_referential" in sql
    included = er.stream_sql(ALL_PRESENT, AGENT, 7, None, None, True)
    assert "NOT IN ('trajectory_validated'" not in included


def test_missing_tables_shrink_the_query_instead_of_failing():
    present = {"core.agents": ALL_PRESENT["core.agents"], "audit.tool_usage": ALL_PRESENT["audit.tool_usage"]}
    sql = er.stream_sql(present, AGENT, None, None, None, False)
    assert "core.checkpoints" not in sql and "knowledge.discoveries" not in sql
    assert "audit.tool_usage" in sql


def test_query_values_are_quoted():
    assert er.sql_literal("o'brien") == "'o''brien'"


# --- mapping -----------------------------------------------------------------------


def by_source(records):
    return {r["action_detail"].get("unitares_source", {}).get("table", r["action_detail"].get("event")): r for r in records}


def test_every_record_has_the_mandatory_fields_and_l0_principal(tmp_path):
    out, _ = export(tmp_path)
    for record in chain_records(out):
        assert set(er.MANDATORY_FIELDS) <= set(record)
        assert record["trust_level"] == "L0"
        assert record["principal"] == {"principal_type": "human", "principal_id": "urn:unitares:operator", "authority_ref": None}
        assert record["agent_id"] == f"urn:uuid:{AGENT}"
        assert record["session_id"] == AGENT
        assert record["agent_version"] == "0.0.0"
        assert not any(k.startswith("aat_") for k in record["action_detail"])
        assert set(record) - set(er.MANDATORY_FIELDS) <= {"latency_ms"}


def test_genesis_and_close(tmp_path):
    out, _ = export(tmp_path)
    records = chain_records(out)
    genesis, close = records[0], records[-1]
    assert (genesis["action_type"], genesis["record_phase"]) == ("lifecycle", "concurrent")
    assert genesis["prev_hash"] is None and genesis["parent_record_id"] is None
    detail = genesis["action_detail"]
    assert detail["event"] == "session_start"
    assert detail["unitares_profile"] == "aat-11"
    assert detail["recording_mode"] == "self"
    assert detail["unitares_parent_agent_id"] == f"urn:uuid:{PARENT}"
    assert "grants no authority" in detail["unitares_lineage_note"]
    assert detail["unitares_agent_version_source"] == "unknown"
    assert detail["unitares_declared_deviations"] == list(er.DECLARED_DEVIATIONS)
    assert detail["unitares_export"]["exporter_version"] == er.EXPORTER_VERSION
    assert genesis["timestamp"] == "2026-12-01T10:00:00.500000Z"
    assert all(r["record_phase"] == "post_execution" for r in records[1:])
    end = close["action_detail"]
    assert (end["event"], end["trigger"], end["session_outcome"]) == ("session_end", "export", "unknown")
    assert end["record_count"] == len(records)
    assert end["unitares_completeness"] == er.COMPLETENESS_STATEMENT
    # Section 8.3: SHA-256 over the raw prev_hash digests of records 1..N, the close's own included.
    raw = b"".join(bytes.fromhex(r["prev_hash"]) for r in records[1:])
    assert end["session_hash"] == er.sha256_hex(raw)


def test_chain_links_and_non_decreasing_time(tmp_path):
    out, _ = export(tmp_path)
    records = chain_records(out)
    for prev, record in zip(records, records[1:]):
        assert record["parent_record_id"] == prev["record_id"]
        assert record["prev_hash"] == er.jcs_sha256(prev)
        assert er.parse_ts(record["timestamp"]) >= er.parse_ts(prev["timestamp"])


def test_checkpoint_maps_to_tool_call_over_stored_fields(tmp_path):
    out, _ = export(tmp_path)
    record = by_source(chain_records(out))["core.checkpoints"]
    detail = record["action_detail"]
    assert (record["action_type"], record["outcome"]) == ("tool_call", "success")
    assert detail["tool_name"] == "sync_state"
    assert detail["unitares_parameters_hash_basis"] == "stored_fields"
    assert "unexpected" not in detail["unitares_checkpoint"]["provenance"]
    assert "report_excerpt" not in json.dumps(detail["unitares_checkpoint"])
    content = {"report_excerpt": "Fixed the bug; key [REDACTED]"}
    assert detail["unitares_content_sha256"] == er.jcs_sha256(content)
    basis = dict(detail["unitares_checkpoint"], report_excerpt=content["report_excerpt"])
    assert detail["parameters_hash"] == er.jcs_sha256(basis)


def test_checkpoint_without_producer_names_process_agent_update():
    row = dict(ROWS[0][1], provenance={})
    assert er.map_checkpoint(row)["detail"]["tool_name"] == "process_agent_update"


def test_finding_maps_to_store_finding_with_supersession_and_snapshot_state(tmp_path):
    out, _ = export(tmp_path)
    detail = by_source(chain_records(out))["knowledge.discoveries"]["action_detail"]
    assert detail["tool_name"] == "store_finding"
    assert detail["unitares_finding_state"]["supersedes"] == ["older-finding"]
    assert detail["unitares_finding_state"]["closure_class"] == "fix_verified"
    assert detail["unitares_state_basis"] == "export_time_snapshot"
    assert "summary" not in json.dumps(detail["unitares_finding"]) and "Race" not in json.dumps(detail)


def test_outcomes_keep_work_outcome_out_of_the_aat_outcome_field(tmp_path):
    out, _ = export(tmp_path)
    records = [r for r in chain_records(out) if r["action_detail"].get("unitares_outcome")]
    assert [r["outcome"] for r in records] == ["success", "success"]
    external, claimed = (r["action_detail"] for r in records)
    assert external["tool_name"] == "outcome_event"
    assert external["unitares_outcome"]["recorded_by"] == "external_channel"
    assert external["unitares_outcome"]["verification_source"] == "external_signal"
    assert claimed["tool_name"] == "record_result"
    assert claimed["unitares_outcome"]["evidence_class"] == "agent_claim"
    assert claimed["unitares_outcome"]["prediction_id"] == "pred-1"
    assert claimed["unitares_session_ref"] == er.session_ref("raw-session")
    assert "raw-session" not in json.dumps(records)


def test_bad_outcome_is_still_a_successful_recording():
    row = dict(ROWS[4][1], outcome_type="test_failed", is_bad=True, outcome_score=0.0)
    mapped = er.map_outcome(row)
    assert mapped["outcome"] == "success"
    assert mapped["detail"]["unitares_outcome"]["is_bad"] is True


def test_self_referential_outcomes_are_labelled_when_included():
    row = dict(ROWS[4][1], outcome_type="trajectory_validated", verification_source="server_observation")
    work = er.map_outcome(row)["detail"]["unitares_outcome"]
    assert work["self_referential"] is True
    assert work["recorded_by"] == "server"


def test_tool_usage_maps_to_tool_call_with_arguments_not_stored(tmp_path):
    out, _ = export(tmp_path)
    usage = [r for r in chain_records(out) if r["action_detail"].get("unitares_source", {}).get("table") == "audit.tool_usage"]
    ok, failed = usage
    marker = er.sha256_hex(er.ARGUMENTS_NOT_STORED_MARKER)
    for record in usage:
        assert record["action_type"] == "tool_call"
        assert record["action_detail"]["parameters_hash"] == marker
        assert record["action_detail"]["unitares_parameters_hash_basis"] == "arguments_not_stored"
    assert ok["outcome"] == "success" and ok["latency_ms"] == 250
    assert failed["outcome"] == "failure" and "latency_ms" not in failed
    assert failed["action_detail"]["unitares_tool_usage"]["error_type"] == "validation_error"


def test_review_request_is_an_escalation_and_messages_are_decisions(tmp_path):
    out, _ = export(tmp_path)
    records = chain_records(out)
    escalation = by_source(records)["core.dialectic_sessions"]
    detail = escalation["action_detail"]
    assert escalation["action_type"] == "escalation"
    assert detail["escalation_reason"] == "review_requested"
    assert detail["escalation_target"] == "urn:unitares:dialectic:abc123"
    assert detail["context_hash"] == er.jcs_sha256({"reason": "please review", "topic": "the fix"})
    position = by_source(records)["core.dialectic_messages"]
    assert position["action_type"] == "decision" and position["outcome"] == "success"
    assert position["action_detail"]["decision_type"] == "review_position"
    assert re.match(r"^[0-9a-f]{64}$", position["action_detail"]["reasoning_hash"])
    resolution = by_source(records)["core.dialectic_sessions.resolution"]
    assert resolution["action_detail"]["decision_type"] == "review_resolution"
    for record in records:
        assert not (record["action_type"] in ("decision", "delegation") and record["outcome"] in ("denied", "escalated"))
        assert record["action_type"] != "delegation"


def test_system_triggered_review_is_not_called_a_request():
    row = dict(ROWS[6][1], trigger_source="loop_detection")
    assert er.map_review_request(row)["detail"]["escalation_reason"] == "review_triggered"


def test_raw_text_lives_only_in_the_content_sidecar(tmp_path):
    out, _ = export(tmp_path)
    chain = (out / "aat" / f"{AGENT}.jsonl").read_text()
    for text in ("Fixed the bug", "Race in the writer", "please review", "reasoning-omega-text", "label-zeta"):
        assert text not in chain
    content = [json.loads(line) for line in (out / "content.jsonl").read_text().splitlines()]
    blob = json.dumps(content)
    assert "Fixed the bug; key [REDACTED]" in blob
    assert "ghp_" not in blob and "sk-ant-" not in blob
    hashes = {r["record_id"]: r["action_detail"].get("unitares_content_sha256") for r in chain_records(out)}
    for item in content:
        assert hashes[item["record_id"]] == er.jcs_sha256(item["content"]) == item["content_sha256"]


def test_no_content_omits_the_sidecar_but_keeps_hashes(tmp_path):
    scope = er.Scope(agent_ids=[AGENT], since=None, until=None, content=False)
    out, manifest = export(tmp_path, scope=scope)
    assert not (out / "content.jsonl").exists()
    with_content, _ = export(tmp_path, name="with")
    assert chain_records(out) == chain_records(with_content)
    assert "content.jsonl" not in manifest["files"]
    assert er.verify_bundle(out).errors == []


def test_harness_semver_sets_agent_version_and_agent_name(tmp_path):
    harness = {AGENT: {"agent_id": AGENT, "harness_type": "claude", "harness_version": "2.1.0", "version_source": "harness_reported"}}
    out, _ = export(tmp_path, source=FixtureSource(harness=harness))
    records = chain_records(out)
    assert {r["agent_version"] for r in records} == {"2.1.0"}
    assert records[0]["action_detail"]["unitares_agent_version_source"] == "harness_reported"
    root = [s for s in spans(out) if s["kind"] == 1][0]
    assert root["name"] == "invoke_agent claude"


def test_non_semver_harness_version_is_not_invented():
    chain = er.ChainWriter(IDENTITY, {"harness_version": "1.0.123 (Claude Code)"}, er.Scope([AGENT], None, None))
    assert chain.agent_version == "0.0.0" and chain.version_source == "unknown"


def test_legacy_agent_id_gets_a_urn_and_derived_session():
    legacy = dict(IDENTITY, agent_id="legacy_agent_20251127")
    chain = er.ChainWriter(legacy, None, er.Scope(["legacy_agent_20251127"], None, None))
    assert chain.agent_urn == "urn:unitares:agent:legacy_agent_20251127"
    assert er.UUID4_RE.match(chain.session_id)
    assert er._agent_file("legacy_agent_20251127").startswith("aat/agent-")


def test_oversized_detail_is_truncated_not_dropped():
    record = {"record_id": "r", "action_detail": {"tool_name": "t", "unitares_big": "x" * 70000, "unitares_small": 1}}
    data = er._fit_record(record)
    assert len(data) <= er.RECORD_SOFT_LIMIT
    assert record["action_detail"]["unitares_big"]["unitares_truncated"] is True
    assert record["action_detail"]["unitares_truncated_fields"] == ["unitares_big"]
    assert record["action_detail"]["unitares_small"] == 1


# --- verify and tamper detection -------------------------------------------------------


def test_verify_passes_on_a_fresh_bundle(tmp_path):
    out, _ = export(tmp_path)
    report = er.verify_bundle(out)
    assert report.errors == [] and report.warnings == []
    assert er.main(["verify", str(out)]) == 0


def test_tamper_one_byte_fails_at_the_next_record(tmp_path):
    out, _ = export(tmp_path)
    path = out / "aat" / f"{AGENT}.jsonl"
    lines = path.read_bytes().split(b"\n")
    target = 3
    lines[target] = lines[target].replace(b'"knowledge"', b'"knowledgf"', 1)
    path.write_bytes(b"\n".join(lines))
    report = er.verify_bundle(out)
    messages = [(e["file"], e["record_index"], e["message"]) for e in report.errors]
    assert (f"aat/{AGENT}.jsonl", None, "sha256 does not match MANIFEST.json") in messages
    broken = [e for e in report.errors if "chain broken" in e["message"]]
    assert [e["record_index"] for e in broken] == [target + 1]
    assert er.main(["verify", str(out)]) == 1


def test_tamper_with_close_fields_is_caught(tmp_path):
    out, _ = export(tmp_path)
    path = out / "aat" / f"{AGENT}.jsonl"
    records = chain_records(out)
    records[-1]["action_detail"]["record_count"] = 99
    path.write_bytes(b"".join(er.jcs(r) + b"\n" for r in records))
    messages = [e["message"] for e in er.verify_bundle(out).errors]
    assert "record_count does not match the number of records" in messages


def test_verify_checks_content_against_record_hashes(tmp_path):
    out, _ = export(tmp_path)
    path = out / "content.jsonl"
    path.write_text(path.read_text().replace("please review", "please ignore"))
    messages = [e["message"] for e in er.verify_bundle(out).errors]
    assert "content does not match the record's unitares_content_sha256" in messages


def test_verify_reports_vocabulary_and_genesis_errors():
    report = er.Report()
    bad = {
        "record_id": "not-a-uuid", "timestamp": "yesterday", "agent_id": "nope", "agent_version": "v1",
        "session_id": "x", "action_type": "observe", "action_detail": {"aat_x": 1}, "outcome": "ok",
        "trust_level": "L9", "parent_record_id": None, "prev_hash": None, "record_phase": "later",
        "principal": {"principal_type": "robot", "principal_id": "x"},
    }
    er.verify_chain([bad], "x.jsonl", report)
    text = " | ".join(e["message"] for e in report.errors)
    for fragment in ("record_id", "session_id", "agent_id", "agent_version", "action_type", "outcome",
                     "trust_level", "record_phase", "principal_type", "principal_id", "authority_ref",
                     "aat_", "RFC 3339", "genesis must be lifecycle"):
        assert fragment in text, fragment


def test_verify_flags_an_unclosed_tail_as_inconclusive(tmp_path):
    out, _ = export(tmp_path)
    records = chain_records(out)[:-1]
    report = er.Report()
    summary = er.verify_chain(records, "x", report)
    assert summary["tail"].startswith("inconclusive")


def test_verify_flags_unlisted_chain_files(tmp_path):
    out, _ = export(tmp_path)
    (out / "aat" / "extra.jsonl").write_text("{}\n")
    assert any(e["message"] == "file is not listed in MANIFEST.json" for e in er.verify_bundle(out).errors)


# --- OTLP/JSON ------------------------------------------------------------------------


def spans(out):
    items = []
    for line in (out / "otel" / "traces.jsonl").read_text().splitlines():
        body = json.loads(line)
        assert set(body) == {"resourceSpans"}
        for resource in body["resourceSpans"]:
            for scope in resource["scopeSpans"]:
                assert "schemaUrl" not in scope
                items.extend(scope["spans"])
    return items


def log_records(out):
    items = []
    for line in (out / "otel" / "logs.jsonl").read_text().splitlines():
        body = json.loads(line)
        assert set(body) == {"resourceLogs"}
        for resource in body["resourceLogs"]:
            for scope in resource["scopeLogs"]:
                items.extend(scope["logRecords"])
    return items


def attrs(item):
    out = {}
    for a in item["attributes"]:
        (kind, value), = a["value"].items()
        out[a["key"]] = value
    return out


def test_otlp_encoding_rules(tmp_path):
    out, _ = export(tmp_path)
    found = spans(out)
    assert len(found) == 3
    for span in found:
        assert re.match(r"^[0-9a-f]{32}$", span["traceId"]) and int(span["traceId"], 16)
        assert re.match(r"^[0-9a-f]{16}$", span["spanId"]) and int(span["spanId"], 16)
        assert isinstance(span["kind"], int)
        assert isinstance(span["startTimeUnixNano"], str) and isinstance(span["endTimeUnixNano"], str)
        assert int(span["endTimeUnixNano"]) >= int(span["startTimeUnixNano"])
        assert attrs(span)["org.cirwel.unitares.provenance"] == "reconstructed_from_record"
    first = json.loads((out / "otel" / "traces.jsonl").read_text().splitlines()[0])
    resource = first["resourceSpans"][0]
    assert attrs(resource["resource"]) == {"service.name": "unitares-record-export"}
    scope = resource["scopeSpans"][0]["scope"]
    assert scope["name"] == "unitares.export"
    assert attrs(scope) == {
        "org.cirwel.unitares.semconv_genai_version": "0.1.0",
        "org.cirwel.unitares.semconv_core_version": "1.45.0",
    }
    assert er.verify_bundle(out).errors == []


def test_root_span_and_tool_spans(tmp_path):
    out, _ = export(tmp_path)
    found = spans(out)
    root = [s for s in found if s["kind"] == 1][0]
    a = attrs(root)
    assert root["name"] == "invoke_agent" and "parentSpanId" not in root
    assert a["gen_ai.operation.name"] == "invoke_agent"
    assert a["org.cirwel.unitares.agent.uuid"] == AGENT
    assert a["org.cirwel.unitares.parent_agent_uuid"] == PARENT
    for forbidden in ("gen_ai.agent.id", "gen_ai.provider.name", "gen_ai.agent.name", "gen_ai.conversation.id"):
        assert forbidden not in a
    tools = [s for s in found if s["kind"] == 2]
    assert {s["name"] for s in tools} == {"tools/call knowledge", "tools/call outcome_event"}
    for span in tools:
        ta = attrs(span)
        assert span["parentSpanId"] == root["spanId"] and span["traceId"] == root["traceId"]
        assert ta["mcp.method.name"] == "tools/call" and ta["gen_ai.operation.name"] == "execute_tool"
        assert "gen_ai.conversation.id" not in ta
    failed = [s for s in tools if s["name"].endswith("outcome_event")][0]
    assert attrs(failed)["error.type"] == "validation_error" and failed["status"]["code"] == 2
    ok = [s for s in tools if s["name"].endswith("knowledge")][0]
    assert int(ok["endTimeUnixNano"]) - int(ok["startTimeUnixNano"]) == 250_000_000
    assert ok["endTimeUnixNano"] == str(er.parse_ts("2026-12-01T10:07:00.25Z") * 1000)


def test_evaluations_are_log_records_and_root_span_events(tmp_path):
    out, _ = export(tmp_path)
    logs = log_records(out)
    names = sorted((attrs(r)["gen_ai.evaluation.name"], attrs(r)["gen_ai.evaluation.score.label"]) for r in logs)
    assert names == [("unitares.outcome", "task_completed"), ("unitares.outcome", "test_passed"), ("unitares.review", "resume")]
    root = [s for s in spans(out) if s["kind"] == 1][0]
    for record in logs:
        assert record["eventName"] == "gen_ai.evaluation.result"
        assert record["traceId"] == root["traceId"] and record["spanId"] == root["spanId"]
        assert isinstance(record["timeUnixNano"], str)
        assert "body" not in record and "gen_ai.evaluation.explanation" not in attrs(record)
    external = [r for r in logs if attrs(r)["gen_ai.evaluation.score.label"] == "test_passed"][0]
    assert attrs(external)["org.cirwel.unitares.verification_source"] == "external_signal"
    assert attrs(external)["gen_ai.evaluation.score.value"] == 1
    assert len(root["events"]) == 3 and "droppedEventsCount" not in root


def test_otel_content_opt_in_adds_scrubbed_explanation(tmp_path):
    scope = er.Scope(agent_ids=[AGENT], since=None, until=None, otel_content=True)
    out, _ = export(tmp_path, scope=scope)
    review = [r for r in log_records(out) if attrs(r)["gen_ai.evaluation.name"] == "unitares.review"][0]
    assert attrs(review)["gen_ai.evaluation.explanation"] == "race\nagreed"


def test_root_span_events_are_capped_and_counted(tmp_path, monkeypatch):
    monkeypatch.setattr(er, "OTLP_MAX_ROOT_EVENTS", 1)
    out, _ = export(tmp_path)
    root = [s for s in spans(out) if s["kind"] == 1][0]
    assert len(root["events"]) == 1 and root["droppedEventsCount"] == 2
    assert len(log_records(out)) == 3


def test_otlp_lines_are_batched(tmp_path, monkeypatch):
    monkeypatch.setattr(er, "OTLP_MAX_ITEMS_PER_LINE", 1)
    out, _ = export(tmp_path)
    assert len((out / "otel" / "traces.jsonl").read_text().splitlines()) == 3
    assert er.verify_bundle(out).errors == []


def test_otlp_verify_catches_encoding_errors():
    report = er.Report()
    bad_span = {"traceId": "0" * 32, "spanId": "xyz", "kind": "SPAN_KIND_SERVER", "startTimeUnixNano": 5,
                "endTimeUnixNano": "4", "attributes": [{"key": "a", "value": {"intValue": 3}}]}
    line = json.dumps({"resourceSpans": [{"resource": {}, "scopeSpans": [{"scope": {}, "spans": [bad_span]}]}]}).encode()
    mixed = json.dumps({"resourceSpans": [], "resourceLogs": []}).encode()
    er.verify_otlp([line, mixed], "t", "traces", report)
    text = " | ".join(e["message"] for e in report.errors)
    for fragment in ("traceId", "spanId", "decimal strings", "kind", "intValue", "exactly one"):
        assert fragment in text, fragment


# --- the bundle --------------------------------------------------------------------------


def test_reexport_is_byte_identical_except_export_time(tmp_path):
    a, _ = export(tmp_path, name="a")
    b = tmp_path / "b"
    er.export_bundle(FixtureSource(), er.Scope([AGENT], None, None), b, exported_at="2027-01-01T00:00:00.000000Z")
    files_a = sorted(p.relative_to(a) for p in a.rglob("*") if p.is_file())
    files_b = sorted(p.relative_to(b) for p in b.rglob("*") if p.is_file())
    assert files_a == files_b
    for rel in files_a:
        if rel.name == "MANIFEST.json":
            ma, mb = json.loads((a / rel).read_text()), json.loads((b / rel).read_text())
            assert ma.pop("exported_at") != mb.pop("exported_at")
            assert ma == mb
        else:
            assert (a / rel).read_bytes() == (b / rel).read_bytes(), rel


def test_manifest_contents(tmp_path):
    out, manifest = export(tmp_path)
    assert manifest["specs"]["aat"]["name"] == "draft-sharif-agent-audit-trail-11"
    assert "not a standard" in manifest["specs"]["aat"]["status"]
    assert manifest["specs"]["otel_genai"]["version"] == "0.1.0"
    assert manifest["specs"]["otel_genai"]["status"] == "Development"
    assert manifest["integrity_statement"] == er.INTEGRITY_STATEMENT
    assert manifest["declared_deviations"] == list(er.DECLARED_DEVIATIONS)
    assert manifest["rows"]["mapped_by_source"]["tool_usage"] == 2
    assert manifest["rows"]["not_mapped"]["audit.tool_usage.lease_plane"] == 3
    assert manifest["rows"]["not_mapped"]["audit.events"]["by_event_type"] == {"knowledge_write": 2}
    assert manifest["agents"][0]["record_count"] == len(chain_records(out))
    for rel, entry in manifest["files"].items():
        data = (out / rel).read_bytes()
        assert entry == {"sha256": er.sha256_hex(data), "bytes": len(data), "lines": data.count(b"\n")}
    on_disk = json.loads((out / "MANIFEST.json").read_text())
    assert on_disk == json.loads(json.dumps(manifest))


def test_bundle_permissions_are_private(tmp_path):
    out, _ = export(tmp_path)
    for path in [out, out / "aat", out / "otel"]:
        assert stat.S_IMODE(path.stat().st_mode) == 0o700
    for path in out.rglob("*"):
        if path.is_file():
            assert stat.S_IMODE(path.stat().st_mode) == 0o600, path


def test_out_dir_refusals(tmp_path):
    busy = tmp_path / "busy"
    busy.mkdir()
    (busy / "notes.txt").write_text("mine")
    with pytest.raises(er.ExportError, match="not empty"):
        er.export_bundle(FixtureSource(), er.Scope([AGENT], None, None), busy)
    er.export_bundle(FixtureSource(), er.Scope([AGENT], None, None), busy, force=True)
    assert (busy / "notes.txt").read_text() == "mine"
    er.export_bundle(FixtureSource(), er.Scope([AGENT], None, None), busy, force=True)
    assert er.verify_bundle(busy).errors == []
    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / "link"
    link.symlink_to(target)
    with pytest.raises(er.ExportError, match="symlink"):
        er.export_bundle(FixtureSource(), er.Scope([AGENT], None, None), link)


def test_collector_replay_config(tmp_path):
    out, _ = export(tmp_path)
    text = (out / "otel" / "collector-replay.yaml").read_text()
    for needle in ("otlp_json_file", "start_at: beginning", "include_file_name: false", "max_log_size: 16MiB", "localhost:4317"):
        assert needle in text


def test_multiple_identities_get_separate_chains_and_traces(tmp_path):
    second = dict(IDENTITY, agent_id=OTHER, identity_parent_agent_id=None, agent_label=None)
    source = FixtureSource(identities=[IDENTITY, second], rows={AGENT: ROWS, OTHER: []})
    out, manifest = export(tmp_path, source=source, scope=er.Scope([AGENT, OTHER], None, None))
    assert [a["unitares_agent_id"] for a in manifest["agents"]] == sorted([AGENT, OTHER])
    empty = chain_records(out, OTHER)
    assert [r["action_detail"]["event"] for r in empty] == ["session_start", "session_end"]
    assert len({s["traceId"] for s in spans(out)}) == 2
    assert er.verify_bundle(out).errors == []


def test_windowed_close_uses_the_until_bound(tmp_path):
    scope = er.Scope([AGENT], "2026-12-01T00:00:00.000000Z", "2026-12-05T00:00:00.000000Z")
    out, _ = export(tmp_path, scope=scope)
    records = chain_records(out)
    assert records[-1]["timestamp"] == "2026-12-05T00:00:00.000000Z"
    assert records[0]["action_detail"]["unitares_export"]["scope"]["until"] == "2026-12-05T00:00:00.000000Z"


# --- CLI ----------------------------------------------------------------------------------


@pytest.mark.parametrize("argv,message", [
    (["--out", "x"], "no scope given"),
    (["--all", "--out", "x"], "--all needs --since"),
    (["--all", "--agent", AGENT, "--since", "2026-12-01", "--out", "x"], "either --agent or --all"),
    (["--agent", AGENT, "--until", "2999-01-01", "--out", "x"], "in the future"),
    (["--agent", AGENT, "--since", "2026-12-05", "--until", "2026-12-01", "--out", "x"], "later than --since"),
    (["--agent", AGENT, "--since", "yesterday", "--out", "x"], "not a UTC time"),
    (["--agent", AGENT, "--principal-id", "operator", "--out", "x"], "must be a URI"),
    (["--agent", "bad id; drop", "--out", "x"], "not an identity id"),
])
def test_cli_refuses_bad_scopes(argv, message, capsys):
    with pytest.raises(SystemExit) as exc:
        er.main(argv)
    assert exc.value.code == 2
    assert message in capsys.readouterr().err


def test_cli_scope_parsing():
    parser = er.build_export_parser()
    args = parser.parse_args(["--agent", AGENT.upper(), "--agent", AGENT, "--since", "2026-12-01", "--out", "x", "--no-content"])
    scope = er.scope_from_args(args, parser)
    assert scope.agent_ids == [AGENT]
    assert scope.since == "2026-12-01T00:00:00.000000Z"
    assert scope.content is False and scope.otel_content is False


def test_cli_verify_json(tmp_path, capsys):
    out, _ = export(tmp_path)
    assert er.main(["verify", str(out), "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is True and report["errors"] == []


def test_cli_verify_missing_dir(tmp_path, capsys):
    assert er.main(["verify", str(tmp_path / "nope")]) == 1


def test_dsn_password_moves_to_the_environment(monkeypatch):
    monkeypatch.delenv("DB_POSTGRES_URL", raising=False)
    monkeypatch.delenv("GOVERNANCE_DATABASE_URL", raising=False)
    args = er.build_export_parser().parse_args(["--agent", AGENT, "--out", "x", "--dsn", "postgresql://u:p%40ss@localhost:5432/governance_test"])
    db, source = er.connect(args)
    assert db.dsn == "postgresql://u@localhost:5432/governance_test"
    assert db.env["PGPASSWORD"] == "p@ss"
    assert source == "--dsn"
    wrapped = er.build_export_parser().parse_args(["--agent", AGENT, "--out", "x", "--psql", "/tmp/shim/psql", "--dsn", "postgresql://u:p@localhost/g"])
    db, _ = er.connect(wrapped)
    assert db.dsn == "postgresql://u:p@localhost/g" and db.psql == "/tmp/shim/psql"


def test_homebrew_dsn_comes_from_native_env(tmp_path, monkeypatch):
    config = tmp_path / "etc" / "unitares" / "native.env"
    config.parent.mkdir(parents=True)
    config.write_text("DB_POSTGRES_URL=postgresql://unitares:s3cret@localhost:5432/governance\n")
    config.chmod(0o600)
    monkeypatch.setattr(er, "_brew_prefix", lambda: tmp_path)
    args = er.build_export_parser().parse_args(["--agent", AGENT, "--out", "x", "--homebrew"])
    db, source = er.connect(args)
    assert source == "Homebrew native.env"
    assert db.psql == str(tmp_path / "opt" / "postgresql@17" / "bin" / "psql")
    assert db.dsn == "postgresql://unitares@localhost:5432/governance"
    assert db.env["PGPASSWORD"] == "s3cret"
    config.chmod(0o644)
    with pytest.raises(er.ExportError, match="mode 600"):
        er.connect(args)


def test_unitares_cli_dispatches_export():
    text = (REPO_ROOT / "scripts" / "unitares").read_text()
    assert re.search(r"^\s*export\)\s+shift; cmd_export \"\$@\" ;;$", text, re.M)
    assert "scripts/ops/export_record.py" in text


# --- live: governance_test ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_export_against_seeded_governance_test(live_postgres_backend, tmp_path):
    """Seed one identity's rows in governance_test and export them through psql."""
    import shutil

    from tests.test_db_utils import TEST_DB_URL

    if shutil.which("psql") is None:
        pytest.skip("psql is not installed")
    agent = "7a7a7a7a-3333-4abc-8def-000000000003"
    async with live_postgres_backend.acquire() as conn:
        await conn.execute(
            "INSERT INTO core.agents (id, api_key, label, created_at) VALUES ($1, 'secret-api-key', 'seeded', '2026-12-01T10:00:00Z')",
            agent,
        )
        identity_id = await conn.fetchval(
            "INSERT INTO core.identities (agent_id, api_key_hash, created_at, metadata) "
            "VALUES ($1, 'hash', '2026-12-01T10:00:00Z', '{\"active_session_key\": \"sk-keyed-secret\"}') RETURNING identity_id",
            agent,
        )
        await conn.execute(
            "INSERT INTO core.checkpoint_streams (identity_id, digest_salt, last_seq) VALUES ($1, $2, 0)",
            identity_id, b"\x01" * 32,
        )
        await conn.execute(
            "INSERT INTO core.checkpoints (checkpoint_id, identity_id, seq, idempotency_key_digest, request_digest, "
            "accepted_attempt_id, recorded_at, report_excerpt, provenance) VALUES "
            "('8b8b8b8b-0000-4000-8000-000000000001', $1, 1, $2, $2, '8b8b8b8b-0000-4000-8000-0000000000aa', "
            "'2026-12-01T10:05:00Z', 'checked in', '{\"producer\": \"sync_state\"}')",
            identity_id, "a" * 64,
        )
        await conn.execute(
            "INSERT INTO audit.tool_usage (ts, agent_id, session_id, tool_name, latency_ms, success, payload) VALUES "
            "('2026-12-01T10:06:00Z', $1, 'raw-session', 'knowledge', 12, true, '{\"action\": \"search\"}'),"
            "('2026-12-01T10:06:30Z', $1, 'raw-session', 'lease.heartbeat', 1, true, '{}')",
            agent,
        )
        await conn.execute(
            "INSERT INTO audit.outcome_events (ts, agent_id, outcome_type, outcome_score, is_bad, verification_source, "
            "eisv_e, detail) VALUES "
            "('2026-12-01T10:07:00Z', $1, 'test_passed', 1.0, false, 'external_signal', 0.123, '{\"primary_eisv\": {\"E\": 0.5}}'),"
            "('2026-12-01T10:07:30Z', $1, 'trajectory_validated', 0.9, false, 'server_observation', 0.4, '{}')",
            agent,
        )
        await conn.execute(
            "INSERT INTO knowledge.discoveries (id, agent_id, type, summary, created_at) "
            "VALUES ('seeded-finding', $1, 'note', 'a seeded note', '2026-12-01T10:08:00Z')",
            agent,
        )
    out = tmp_path / "bundle"
    code = er.main(["--agent", agent, "--out", str(out), "--dsn", TEST_DB_URL, "--quiet"])
    assert code == 0
    assert er.verify_bundle(out).errors == []
    manifest = json.loads((out / "MANIFEST.json").read_text())
    assert manifest["rows"]["mapped_by_source"]["checkpoint"] == 1
    assert manifest["rows"]["mapped_by_source"]["tool_usage"] == 1
    assert manifest["rows"]["mapped_by_source"]["outcome"] == 1
    assert manifest["rows"]["mapped_by_source"]["finding"] == 1
    assert manifest["rows"]["not_mapped"]["audit.tool_usage.lease_plane"] == 1
    assert manifest["rows"]["not_mapped"]["audit.outcome_events.self_referential"] == 1
    everything = "".join(p.read_text() for p in out.rglob("*") if p.is_file())
    for secret in ("secret-api-key", "sk-keyed-secret", "raw-session", "0.123", "primary_eisv"):
        assert secret not in everything, secret
    records = chain_records(out, agent)
    assert [r["action_type"] for r in records] == ["lifecycle", "tool_call", "tool_call", "tool_call", "tool_call", "lifecycle"]
