"""The minimal-core matrix harness: response parsing and the summary table."""
import importlib.util
import json
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/ci/minimal_core_probe.py"
spec = importlib.util.spec_from_file_location("minimal_core_probe", SCRIPT)
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)


def test_first_finds_nested_keys():
    assert probe.first({"a": {"b": [{"uuid": "u1"}]}}, "uuid") == "u1"
    assert probe.first({"uuid": None, "x": {"uuid": "u2"}}, "uuid") == "u2"
    assert probe.first({"x": 1}, "uuid") is None


def test_failed_reads_tool_errors_and_transport_failures():
    assert probe.failed({"success": True}) is None
    assert probe.failed({"success": False, "error_code": "RATE_LIMITED"}) == "RATE_LIMITED"
    assert probe.failed({"_http": 500, "_raw": "boom"}) == "boom"


def test_summarize_renders_one_row_per_config(tmp_path):
    (tmp_path / "matrix-full").mkdir()
    (tmp_path / "matrix-full" / "full.json").write_text(json.dumps({
        "config": "full", "compose_up_rc": 0,
        "ready": {"ok": True}, "identity": {"ok": True},
        "deep_health": {"ok": True, "status": "healthy", "degraded": []},
        "database": {"ok": True, "migrations": "76 applied, max 78", "extensions": "age=1.7.0"},
    }))
    (tmp_path / "matrix-no-redis").mkdir()
    (tmp_path / "matrix-no-redis" / "no-redis.json").write_text(json.dumps({
        "config": "no-redis", "compose_up_rc": 0,
        "ready": {"ok": True}, "identity": {"ok": False, "error": "x"},
    }))
    table = probe.summarize(tmp_path)
    assert "| full | 0 | ✅ | ✅ |" in table
    assert "| no-redis | 0 | ✅ | ❌ |" in table
    assert "no-redis** identity: x" in table


def test_failed_catches_success_shaped_strict_identity_refusal():
    # The #425 refusal carries no success:false; REST wraps it with success:true.
    refusal = {"success": True, "status": "identity_required", "refused": True,
               "rollout_flag": "STRICT_IDENTITY_REQUIRED"}
    assert probe.failed(refusal) == "refused: identity_required"
    assert probe.failed({"result": {"rollout_flag": "STRICT_IDENTITY_REQUIRED"}}).startswith("refused")


def test_resolved_as_separates_unbound_from_a_different_agent():
    assert probe.resolved_as({"agent_uuid": "u"}, "u", "x") is None
    assert "unbound" in probe.resolved_as({}, "u", "x")
    assert "different agent" in probe.resolved_as({"agent_uuid": "v"}, "u", "x")


def test_summarize_marks_expected_configs_with_no_result(tmp_path):
    (tmp_path / "full.json").write_text(json.dumps({"config": "full", "compose_up_rc": 0, "ready": {"ok": True}}))
    table = probe.summarize(tmp_path, ["full", "minimal-core"])
    assert "| minimal-core | no result |" in table


def test_crash_restarts_counts_startup_crashes_too():
    # Three crashes before the first snapshot must not be subtracted away.
    r = {"containers_start": {"unitares-governance-mcp": {"restarts": 3}},
         "containers_end": {"unitares-governance-mcp": {"restarts": 3}}}
    assert probe.crash_restarts(r) == "3"
    assert probe.crash_restarts({}) == "–"


def test_crash_restarts_survive_the_probe_restart_reset():
    # `docker compose restart` resets RestartCount: 3 crashes before it, then 0.
    r = {"containers_start": {"unitares-governance-mcp": {"restarts": 3}},
         "containers_before_restart": {"unitares-governance-mcp": {"restarts": 3}},
         "containers_end": {"unitares-governance-mcp": {"restarts": 0}},
         "manual_restart": True}
    assert probe.crash_restarts(r) == "3"
    r["containers_end"]["unitares-governance-mcp"]["restarts"] = 2
    assert probe.crash_restarts(r) == "5"


def test_deep_health_rejects_a_non_report(monkeypatch):
    monkeypatch.setattr(probe, "http", lambda *a, **k: (401, {"status": "unauthorized"}))
    monkeypatch.setattr(probe.time, "sleep", lambda s: None)
    assert probe.deep_health()["ok"] is False


def test_database_failure_is_not_ok(monkeypatch):
    class Out:
        returncode, stdout, stderr = 1, "", "container is not running"
    monkeypatch.setattr(probe.subprocess, "run", lambda *a, **k: Out())
    result = probe.database()
    assert result["ok"] is False and "not running" in result["error"]


def test_crash_restarts_not_doubled_when_the_restart_was_skipped():
    r = {"containers_before_restart": {"unitares-governance-mcp": {"restarts": 3}},
         "containers_end": {"unitares-governance-mcp": {"restarts": 3}},
         "manual_restart": False}
    assert probe.crash_restarts(r) == "3"


def test_restart_evidence_survives_a_later_exception(monkeypatch):
    # The restart ran, then a request raised: the flag is set in state first.
    state = {"csid": "c", "uuid": "u"}
    monkeypatch.setattr(probe.subprocess, "run", lambda *a, **k: None)
    monkeypatch.setattr(probe, "wait_ready", lambda s: {"ok": True})
    def boom(*a, **k):
        raise ConnectionError("reset")
    monkeypatch.setattr(probe, "call", boom)
    results = {}
    probe.probe("restart_resume", results, lambda: probe.restart_resume(state, ["docker", "compose"]))
    assert results["restart_resume"]["ok"] is False and state["manual_restart"] is True


_CHECKPOINT = "4f8a1b2c-0000-4000-8000-000000000001"


def _core_record(monkeypatch, *, assessor, receipt, counts, services, export_items=None):
    """Run core_record against canned responses; counts maps table -> (before, after)."""
    reads = {table: list(pair) for table, pair in counts.items()}
    env = {"UNITARES_CHECKIN_ASSESSOR": assessor} if assessor else {}
    monkeypatch.setattr(probe, "compose_environment", lambda compose: env)
    monkeypatch.setattr(probe, "onboard", lambda name: ("u", "c", {}))
    monkeypatch.setattr(probe, "pg_count", lambda table: reads[table].pop(0))
    monkeypatch.setattr(probe, "running_services", lambda compose: services)
    responses = {
        "sync_state": receipt,
        "record_result": {"success": True, "outcome_id": "o1", "prediction_binding": "registry"},
        "export": {"success": True, "file_path": "/app/data/exports/matrix-core-record_complete.json"},
    }
    calls = []

    def call(tool, args):
        calls.append((tool, args))
        return responses[tool]

    monkeypatch.setattr(probe, "call", call)
    package = {"layers": {"record": {"checkpoints": {"items": export_items if export_items is not None
                                                         else [{"checkpoint_id": _CHECKPOINT}]}}}}

    class Out:
        returncode, stdout, stderr = 0, json.dumps(package), ""

    monkeypatch.setattr(probe.subprocess, "run", lambda *a, **k: Out())
    return probe.core_record(["docker", "compose"]), calls


_NONE_RECEIPT = {"success": True, "tool": "sync_state", "schema": "sync_state.receipt.v1", "assessor": "none",
                 "checkpoint": {"checkpoint_id": _CHECKPOINT, "seq": 1, "status": "accepted"},
                 "prediction_id": "p1"}
_NONE_COUNTS = {"core.checkpoints": (3, 4), "core.agent_state": (0, 0), "assessment.checkpoint_deliveries": (0, 0)}


def test_core_record_passes_a_no_assessor_server(monkeypatch):
    result, calls = _core_record(monkeypatch, assessor="none", receipt=_NONE_RECEIPT, counts=_NONE_COUNTS,
                                 services=["governance-mcp", "postgres-age"])
    assert result["ok"] is True, result
    assert result["assessor"] == "none" and result["assessment_fields"] == []
    assert result["grew"] == {"core.checkpoints": 1, "core.agent_state": 0, "assessment.checkpoint_deliveries": 0}
    # The outcome is bound to the check-in's prediction id.
    assert ("record_result", {"client_session_id": "c", "outcome_type": "task_completed",
                              "prediction_id": "p1"}) in calls


def test_core_record_flags_an_assessment_on_a_no_assessor_server(monkeypatch):
    receipt = {**_NONE_RECEIPT, "action": "proceed", "risk_score": 0.2}
    counts = {**_NONE_COUNTS, "core.agent_state": (5, 6)}
    result, _ = _core_record(monkeypatch, assessor="none", receipt=receipt, counts=counts,
                             services=["governance-mcp", "postgres-age", "redis"], export_items=[])
    assert result["ok"] is False
    for expected in ("receipt carries ['action', 'risk_score']", "core.agent_state grew by 1",
                     "running services", "checkpoint not in the complete package"):
        assert expected in result["error"], expected


def test_core_record_expects_a_state_row_with_the_default_assessor(monkeypatch):
    receipt = {"success": True, "action": "proceed", "risk_score": 0.2,
               "checkpoint": {"checkpoint_id": _CHECKPOINT, "seq": 1, "status": "accepted"}}
    counts = {"core.checkpoints": (3, 4), "core.agent_state": (7, 8), "assessment.checkpoint_deliveries": (3, 4)}
    result, _ = _core_record(monkeypatch, assessor=None, receipt=receipt, counts=counts,
                             services=["governance-mcp", "lease-plane", "postgres-age", "redis"])
    assert result["ok"] is True, result
    assert result["assessor"] == "eisv"
    counts["core.agent_state"] = (7, 7)
    result, _ = _core_record(monkeypatch, assessor=None, receipt=receipt, counts=counts,
                             services=["governance-mcp", "postgres-age"])
    assert result["ok"] is False and "core.agent_state grew by 0" in result["error"]
    # The default check-in also claims its assessment.
    counts["core.agent_state"] = (7, 8)
    counts["assessment.checkpoint_deliveries"] = (3, 3)
    result, _ = _core_record(monkeypatch, assessor=None, receipt=receipt, counts=counts,
                             services=["governance-mcp", "postgres-age"])
    assert result["ok"] is False
    assert "assessment.checkpoint_deliveries grew by 0" in result["error"]


def test_summary_table_has_the_core_record_column(tmp_path):
    (tmp_path / "minimal-core.json").write_text(json.dumps({
        "config": "minimal-core", "compose_up_rc": 0, "ready": {"ok": True}, "identity": {"ok": True},
        "knowledge": {"ok": True}, "core_record": {"ok": False, "error": "core.agent_state grew by 1"},
    }))
    table = probe.summarize(tmp_path)
    assert "| core_record |" in table.splitlines()[0]
    assert "| minimal-core | 0 | ✅ | ✅ | ✅ | ❌ |" in table
    assert "minimal-core** core_record: core.agent_state grew by 1" in table


def test_lineage_graph_verifies_relational_core_identities(monkeypatch):
    seen_sql = []
    monkeypatch.setattr(
        probe,
        "call",
        lambda tool, args: {"success": True, "uuid": "child-uuid-1"} if tool == "start_session" else {},
    )

    class Out:
        returncode = 0
        stdout = json.dumps({"parent_agent_id": "parent-uuid-1", "spawn_reason": "subagent"}) + "\n"
        stderr = ""

    def fake_run(cmd, **kwargs):
        seen_sql.append(cmd[-1])
        return Out()

    monkeypatch.setattr(probe.subprocess, "run", fake_run)
    res = probe.lineage_graph({"uuid": "parent-uuid-1"})
    assert res == {
        "ok": True,
        "child_uuid": "child-uuid-1",
        "parent_agent_id": "parent-uuid-1",
        "spawn_reason": "subagent",
    }
    assert seen_sql and "core.identities" in seen_sql[0] and "child-uuid-1" in seen_sql[0]


def test_lineage_graph_fails_on_mismatch_or_missing_row(monkeypatch):
    monkeypatch.setattr(
        probe,
        "call",
        lambda tool, args: {"success": True, "uuid": "child-uuid-2"},
    )

    class MismatchOut:
        returncode = 0
        stdout = json.dumps({"parent_agent_id": "wrong-parent", "spawn_reason": "subagent"})
        stderr = ""

    monkeypatch.setattr(probe.subprocess, "run", lambda *a, **k: MismatchOut())
    res = probe.lineage_graph({"uuid": "parent-uuid-1"})
    assert res["ok"] is False and "lineage mismatch" in res["error"]

    class EmptyOut:
        returncode = 0
        stdout = ""
        stderr = ""

    monkeypatch.setattr(probe.subprocess, "run", lambda *a, **k: EmptyOut())
    res = probe.lineage_graph({"uuid": "parent-uuid-1"})
    assert res["ok"] is False and "missing from core.identities" in res["error"]

    class ErrOut:
        returncode = 1
        stdout = ""
        stderr = "psql: connection refused"

    monkeypatch.setattr(probe.subprocess, "run", lambda *a, **k: ErrOut())
    res = probe.lineage_graph({"uuid": "parent-uuid-1"})
    assert res["ok"] is False and "connection refused" in res["error"]

    assert probe.lineage_graph({})["ok"] is False
