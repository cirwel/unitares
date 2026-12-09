"""UNITARES_CHECKIN_ASSESSOR=none: check-ins record checkpoints with no assessor.

The default (``eisv``) path is covered by the existing check-in, envelope and
instrument-preservation suites, which pass unchanged; the tests here pin the
operator-selected ``none`` path and the seams it switches, plus a few direct
default-path assertions at those seams.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.checkin_assessor import (
    ASSESSOR_ONLY_CALLS,
    CheckinAssessorConfigError,
    assessor_enabled,
    assessor_startup_refusal,
    checkin_assessor,
    require_observe_posture,
)
from tests.helpers.checkpoint_backend import durable_checkpoint_backend  # noqa: F401
from tests.test_checkpoint_workflow import (
    _CheckpointLedger,
    _harness,
    _run,
)

# Keys that carry an assessment, a policy decision or an EISV value. None may
# appear anywhere in a no-assessor reply.
_ASSESSMENT_KEYS = frozenset({
    "action", "sub_action", "decision", "verdict", "risk_score", "risk",
    "margin", "nearest_edge", "metrics", "E", "I", "S", "V", "coherence",
    "phi", "eisv", "policy_evaluation", "enforcement", "state_summary",
    "risk_summary", "eisv_snapshot", "primary_eisv", "behavioral_eisv",
})


def _keys(value):
    if isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from _keys(item)
    elif isinstance(value, list):
        for item in value:
            yield from _keys(item)


def _assert_no_assessment(data):
    found = _ASSESSMENT_KEYS & set(_keys(data))
    assert not found, f"assessment fields in a no-assessor reply: {sorted(found)}"


@pytest.fixture(autouse=True)
def _restore_prediction_registries():
    """The neutral registries are process-global; leave them as found."""
    import src.monitor_prediction as registry

    saved = (dict(registry._AGENT_PREDICTIONS), dict(registry._NEUTRAL_PREDICTIONS))
    yield
    registry._AGENT_PREDICTIONS.clear()
    registry._AGENT_PREDICTIONS.update(saved[0])
    registry._NEUTRAL_PREDICTIONS.clear()
    registry._NEUTRAL_PREDICTIONS.update(saved[1])


@pytest.fixture
def no_assessor(monkeypatch):
    monkeypatch.setenv("UNITARES_CHECKIN_ASSESSOR", "none")
    monkeypatch.setenv("UNITARES_POLICY_ACTUATION", "observe")


# ---------------------------------------------------------------------------
# The setting
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("raw, expected", [
    (None, "eisv"), ("", "eisv"), ("   ", "eisv"), ("eisv", "eisv"),
    ("none", "none"), (" NONE ", "none"), ("Eisv", "eisv"),
])
def test_setting_values(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv("UNITARES_CHECKIN_ASSESSOR", raising=False)
    else:
        monkeypatch.setenv("UNITARES_CHECKIN_ASSESSOR", raw)
    assert checkin_assessor() == expected
    assert assessor_enabled() is (expected == "eisv")


@pytest.mark.parametrize("raw", ["off", "0", "false", "eisv,none", "disabled"])
def test_unknown_values_are_refused_not_guessed(monkeypatch, raw):
    monkeypatch.setenv("UNITARES_CHECKIN_ASSESSOR", raw)
    with pytest.raises(CheckinAssessorConfigError, match="must be 'eisv' or 'none'"):
        checkin_assessor()
    refusal = assessor_startup_refusal()
    assert refusal and refusal.startswith("Refusing to start") and repr(raw) in refusal


@pytest.mark.parametrize("posture", ["enforce", " ENFORCE "])
def test_startup_refuses_no_assessor_under_enforce(monkeypatch, posture):
    monkeypatch.setenv("UNITARES_CHECKIN_ASSESSOR", "none")
    monkeypatch.setenv("UNITARES_POLICY_ACTUATION", posture)
    refusal = assessor_startup_refusal()
    assert refusal and "UNITARES_POLICY_ACTUATION=enforce" in refusal


@pytest.mark.parametrize("assessor, posture", [
    (None, "enforce"), (None, "observe"), ("eisv", "enforce"), ("none", "observe"), ("none", None),
])
def test_startup_accepts_every_other_combination(monkeypatch, assessor, posture):
    for name, value in (("UNITARES_CHECKIN_ASSESSOR", assessor), ("UNITARES_POLICY_ACTUATION", posture)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    assert assessor_startup_refusal() is None


def test_request_time_posture_guard():
    require_observe_posture("observe")
    with pytest.raises(CheckinAssessorConfigError, match="requires UNITARES_POLICY_ACTUATION=observe"):
        require_observe_posture("enforce")


def test_both_server_entry_points_refuse_at_startup():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    for entry in ("src/mcp_server.py", "src/mcp_server_std.py"):
        source = (root / entry).read_text()
        assert "assessor_startup_refusal()" in source, entry


def test_request_fields_cannot_select_the_assessor(monkeypatch):
    """Only the environment selects it; the check-in schema has no such field."""
    from src.mcp_handlers.schemas.core import ProcessAgentUpdateParams

    fields = set(ProcessAgentUpdateParams.model_fields)
    assert not {name for name in fields if "assessor" in name}


# ---------------------------------------------------------------------------
# The public check-in handler
# ---------------------------------------------------------------------------


@pytest.mark.legacy_identity_defaults
@pytest.mark.asyncio
async def test_public_checkin_records_a_checkpoint_and_returns_no_assessment(
    no_assessor, durable_checkpoint_backend, monkeypatch,
):
    from src.mcp_handlers import dispatch_tool
    from src.mcp_handlers.shared import lazy_mcp_server
    from src.monitor_prediction import get_agent_predictions

    record_state = AsyncMock()
    monkeypatch.setattr("src.agent_storage.record_agent_state", record_state)
    monitors_before = set(lazy_mcp_server.monitors)

    result = await dispatch_tool("process_agent_update", {
        "complexity": 0.3, "confidence": 0.8,
        "response_text": "Recorded on a server with no assessor.",
    })
    data = json.loads(result[0].text)

    assert data["success"] is True
    assert data["assessor"] == "none"
    checkpoint = data["checkpoint"]
    assert checkpoint["status"] == "accepted" and checkpoint["seq"] == 1
    assert checkpoint["assessment"] == {
        "assessor": "none", "status": "not_requested", "automatic_replay": False,
    }
    _assert_no_assessment(data)

    # The prediction id is minted for the stated confidence, linked to the
    # checkpoint, in the neutral (monitor-free) registry.
    prediction_id = data["prediction_id"]
    registry = get_agent_predictions(data["agent_id"])
    assert registry[prediction_id]["checkpoint_id"] == checkpoint["checkpoint_id"]
    assert registry[prediction_id]["decision_action"] is None

    # Nothing EISV ran or was written.
    durable_checkpoint_backend.claim_checkpoint_assessment.assert_not_awaited()
    durable_checkpoint_backend.finish_checkpoint_assessment.assert_not_awaited()
    record_state.assert_not_awaited()
    assert set(lazy_mcp_server.monitors) == monitors_before


@pytest.mark.legacy_identity_defaults
@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [None, "compact", "standard", "mirror", "full", "receipt"])
async def test_sync_state_carries_the_receipt_and_no_assessment_in_every_mode(
    no_assessor, durable_checkpoint_backend, mode,
):
    from src.mcp_handlers import dispatch_tool

    arguments = {"response_text": "sync without an assessor", "confidence": 0.6}
    if mode:
        arguments["response_mode"] = mode
    data = json.loads((await dispatch_tool("sync_state", arguments))[0].text)

    assert data["success"] is True
    assert data["tool"] == "sync_state"
    assert data["assessor"] == "none"
    assert data["checkpoint"]["status"] == "accepted"
    assert isinstance(data["prediction_id"], str)
    if mode in (None, "receipt"):
        assert data["schema"] == "sync_state.receipt.v1"
    _assert_no_assessment(data)
    durable_checkpoint_backend.claim_checkpoint_assessment.assert_not_awaited()


@pytest.mark.legacy_identity_defaults
@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [None, "full"])
async def test_evidence_items_that_were_not_recorded_are_disclosed(
    no_assessor, durable_checkpoint_backend, mode,
):
    from src.mcp_handlers import dispatch_tool

    arguments = {
        "response_text": "ran the tests",
        "recent_tool_results": [{"tool": "pytest", "summary": "tests passed", "is_bad": False}],
    }
    if mode:
        arguments["response_mode"] = mode
    data = json.loads((await dispatch_tool("sync_state", arguments))[0].text)
    assert data["success"] is True and data["assessor"] == "none"
    assert any(
        "recent_tool_results (1 item(s)) was not scored or recorded" in w for w in data["warnings"]
    ), data
    _assert_no_assessment(data)
    durable_checkpoint_backend.record_outcome_event.assert_not_awaited()


@pytest.mark.legacy_identity_defaults
@pytest.mark.asyncio
async def test_check_working_state_reports_the_latest_checkpoint_not_a_state(
    no_assessor, durable_checkpoint_backend,
):
    from src.mcp_handlers import dispatch_tool
    from src.mcp_handlers.shared import lazy_mcp_server

    first = json.loads((await dispatch_tool("process_agent_update", {"response_text": "one"}))[0].text)
    second = json.loads((await dispatch_tool("process_agent_update", {"response_text": "two"}))[0].text)
    agent = first["agent_id"]
    monitors_before = set(lazy_mcp_server.monitors)

    for tool in ("check_working_state", "get_governance_metrics"):
        data = json.loads((await dispatch_tool(tool, {"agent_id": agent}))[0].text)
        assert data["success"] is True, data
        assert data["assessor"] == "none"
        assert data["agent_uuid"] == agent
        assert data["last_checkpoint"]["checkpoint_id"] == second["checkpoint"]["checkpoint_id"]
        assert data["last_checkpoint"]["seq"] == 2
        assert "no state estimate" in data["summary"]
        found = (_ASSESSMENT_KEYS - {"action_summary"}) & set(_keys(data))
        assert not found, (tool, sorted(found))
    assert set(lazy_mcp_server.monitors) == monitors_before


@pytest.mark.asyncio
async def test_metrics_read_before_any_checkpoint(no_assessor):
    from src.services.runtime_queries import get_governance_metrics_data

    server = SimpleNamespace(agent_metadata={}, get_or_create_monitor=MagicMock())
    data = await get_governance_metrics_data("agent-without-checkins", {}, server=server)
    assert data["assessor"] == "none"
    assert data["last_checkpoint"] is None
    assert "No checkpoint has been recorded yet." in data["summary"]
    server.get_or_create_monitor.assert_not_called()


@pytest.mark.legacy_identity_defaults
@pytest.mark.asyncio
async def test_default_path_reply_is_unchanged_at_the_new_seams(durable_checkpoint_backend, monkeypatch):
    monkeypatch.delenv("UNITARES_CHECKIN_ASSESSOR", raising=False)
    from src.mcp_handlers import dispatch_tool

    data = json.loads((await dispatch_tool("process_agent_update", {
        "complexity": 0.3, "confidence": 0.9, "response_text": "default path",
    }))[0].text)
    assert "assessor" not in data
    assert data["checkpoint"]["assessment"]["assessor"] == "eisv-sync-v1"
    assert data["checkpoint"]["assessment"]["status"] == "completed"
    durable_checkpoint_backend.claim_checkpoint_assessment.assert_awaited_once()


# ---------------------------------------------------------------------------
# Workflow: admission, posture and keyed retries
# ---------------------------------------------------------------------------


def _admission(posture="observe"):
    return AsyncMock(return_value=SimpleNamespace(agent_id="agent-real-spine", posture=posture))


@pytest.mark.asyncio
async def test_keyed_retry_returns_the_original_receipt_without_repeating_anything(no_assessor):
    from src.monitor_prediction import get_agent_predictions

    ledger = _CheckpointLedger()
    first = _harness(ledger)
    admission = _admission()
    with patch("src.agent_loop_detection.validate_update_admission_async", admission):
        accepted = await _run(first)
        retry = _harness(ledger)
        replay = await _run(retry)

    assert len(ledger.accepted) == 1
    assert ledger.claims == {}
    assert accepted["success"] is True and accepted["assessor"] == "none"
    assert accepted["checkpoint"]["assessment"]["status"] == "not_requested"
    for field in ("checkpoint_id", "seq", "recorded_at", "accepted_attempt_id"):
        assert replay["checkpoint"][field] == accepted["checkpoint"][field]
    assert replay["success"] is True
    assert replay["assessor"] == "none"
    assert replay["checkpoint"]["idempotent_replay"] is True
    assert replay["checkpoint"]["assessment"]["status"] == "not_repeated"
    # Only the fresh acceptance mints a prediction; the replay mints none.
    assert "prediction_id" in accepted and "prediction_id" not in replay
    registry = get_agent_predictions("agent-real-spine")
    assert [pid for pid, rec in registry.items()
            if rec.get("checkpoint_id") == accepted["checkpoint"]["checkpoint_id"]] == [accepted["prediction_id"]]
    # Admission ran for both requests; the assessed effects ran for neither.
    assert admission.await_count == 2
    for harness in (first, retry):
        harness.assess.assert_not_awaited()
        harness.server.process_update_authenticated_async.assert_not_awaited()
        harness.storage.record_agent_state.assert_not_awaited()
        harness.db.claim_checkpoint_assessment.assert_not_awaited()
        harness.db.finish_checkpoint_assessment.assert_not_awaited()
        harness.db.record_outcome_event.assert_not_awaited()
    _assert_no_assessment(accepted)
    _assert_no_assessment(replay)


@pytest.mark.asyncio
async def test_enforce_posture_is_refused_before_acceptance(no_assessor):
    ledger = _CheckpointLedger()
    harness = _harness(ledger)
    with patch("src.agent_loop_detection.validate_update_admission_async", _admission("enforce")):
        result = await _run(harness)
    assert result["success"] is False
    assert result["error_code"] == "CHECKIN_ASSESSOR_CONFIG_ERROR"
    assert ledger.accepted == []
    harness.assess.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_invalid_setting_refuses_the_check_in_before_anything_is_recorded(monkeypatch):
    monkeypatch.setenv("UNITARES_CHECKIN_ASSESSOR", "off")
    ledger = _CheckpointLedger()
    harness = _harness(ledger)
    result = await _run(harness)
    assert result["success"] is False
    assert result["error_code"] == "CHECKIN_ASSESSOR_CONFIG_ERROR"
    assert ledger.accepted == []
    harness.assess.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_refused_admission_records_nothing(no_assessor):
    ledger = _CheckpointLedger()
    harness = _harness(ledger)
    refused = AsyncMock(side_effect=PermissionError("Authentication failed: wrong key"))
    with patch("src.agent_loop_detection.validate_update_admission_async", refused):
        with pytest.raises(PermissionError):
            await _run(harness)
    assert ledger.accepted == []


@pytest.mark.asyncio
async def test_a_follow_up_failure_keeps_the_receipt_and_claims_no_assessment(no_assessor, monkeypatch):
    ledger = _CheckpointLedger()
    harness = _harness(ledger)

    def broken(_ctx):
        raise RuntimeError("serialization broke")

    monkeypatch.setattr("src.services.update_workflow_service.checkpoint_recorded_response", broken)
    with patch("src.agent_loop_detection.validate_update_admission_async", _admission()):
        result = await _run(harness)
    assert result["error_code"] == "CHECKPOINT_FOLLOWUP_FAILED"
    assert result["checkpoint"]["checkpoint_id"] == ledger.accepted[0].checkpoint_id
    assert "assessment did not complete" not in result["error"]
    assert ledger.claims == {}


# ---------------------------------------------------------------------------
# The record: outcomes and export
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_record_result_binds_to_the_checkpoint_without_a_monitor(no_assessor, monkeypatch):
    from src.monitor_prediction import get_agent_predictions, register_agent_prediction
    from src.outcomes import record_outcome

    agent_id = "agent-no-assessor-outcome"
    prediction_id = register_agent_prediction(agent_id, 0.7, checkpoint_id="ckpt-none-1")
    captured = {}

    async def record_bound(**kwargs):
        captured.update(kwargs)
        return {
            "status": "created", "outcome_id": "out-none-1",
            "outcome_type": kwargs["outcome_type"], "outcome_score": kwargs["outcome_score"],
            "is_bad": kwargs["is_bad"], "detail": kwargs["detail"],
            "eisv_snapshot": kwargs.get("eisv_snapshot"),
        }

    fake_db = SimpleNamespace(
        get_latest_eisv_by_agent_id=AsyncMock(return_value={"E": 0.7}),
        record_bound_outcome_event=AsyncMock(side_effect=record_bound),
    )
    runtime = SimpleNamespace(monitors={}, get_or_create_monitor=MagicMock())
    monkeypatch.setattr("src.db.get_db", lambda: fake_db)
    monkeypatch.setattr("src.outcomes._get_monitor_runtime", lambda: runtime)

    ack = await record_outcome({
        "agent_id": agent_id, "outcome_type": "task_completed", "prediction_id": prediction_id,
    })
    assert ack["outcome_id"] == "out-none-1"
    assert captured["detail"]["prediction_binding"] == "registry"
    assert captured["detail"]["checkpoint_id"] == "ckpt-none-1"
    assert captured["detail"]["snapshot_missing"] is True
    assert captured["eisv_snapshot"] is None and captured["eisv_e"] is None
    fake_db.get_latest_eisv_by_agent_id.assert_not_awaited()
    runtime.get_or_create_monitor.assert_not_called()
    assert get_agent_predictions(agent_id)[prediction_id]["consumed"] is True


@pytest.mark.asyncio
async def test_export_carries_the_record_and_no_estimator_history(no_assessor, monkeypatch, tmp_path):
    from src.mcp_handlers.introspection import export as export_module

    server = SimpleNamespace(
        agent_metadata={}, project_root=str(tmp_path),
        get_or_create_monitor=MagicMock(), load_monitor_state=MagicMock(),
    )
    record = {"checkpoints": {"items": [{"checkpoint_id": "c1", "seq": 1}]},
              "findings": {"items": []}, "outcomes": {"items": []}}
    monkeypatch.setattr(export_module, "mcp_server", server)
    monkeypatch.setattr(export_module, "require_registered_agent", lambda args: ("agent-x", None))
    monkeypatch.setattr(export_module, "_read_agent_record", AsyncMock(return_value=record))

    result = await export_module.handle_export_to_file({"complete_package": True, "filename": "core"})
    ack = json.loads(result[0].text)
    assert ack["success"] is True, ack
    package = json.loads((tmp_path / "data" / "exports" / "core_complete.json").read_text())
    assert package["assessor"] == "none"
    assert package["layers"]["record"] == record
    assert package["layers"]["history"] == {}
    assert "history_error" not in package
    server.get_or_create_monitor.assert_not_called()
    server.load_monitor_state.assert_not_called()

    history_only = json.loads((await export_module.handle_export_to_file({}))[0].text)
    assert history_only["error_code"] == "ASSESSOR_DISABLED"
    history = json.loads((await export_module.handle_get_system_history({"agent_id": "agent-x"}))[0].text)
    assert history["error_code"] == "ASSESSOR_DISABLED"
    server.get_or_create_monitor.assert_not_called()


# ---------------------------------------------------------------------------
# Assessor-only tools
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("tool, arguments", [
    *[(tool, {}) for tool in sorted(ASSESSOR_ONLY_CALLS.tools)],
    ("export", {}),
    ("export", {"action": "history"}),
    *[("observe", {"action": action}) for tool, action in sorted(ASSESSOR_ONLY_CALLS.actions)
      if tool == "observe"],
])
async def test_assessor_only_tools_say_the_assessor_is_off(no_assessor, tool, arguments):
    from src.mcp_handlers import dispatch_tool
    from src.mcp_handlers.shared import lazy_mcp_server

    monitors_before = set(lazy_mcp_server.monitors)
    data = json.loads((await dispatch_tool(tool, arguments))[0].text)
    assert data["success"] is False
    assert data["error_code"] == "ASSESSOR_DISABLED"
    assert data["error_category"] == "state_error"
    assert data["assessor"] == "none"
    assert "UNITARES_CHECKIN_ASSESSOR=none" in data["error"]
    if tool == "export":
        assert data["error"].startswith("export(action='history')")
    if tool == "observe":
        assert data["error"].startswith(f"observe(action='{arguments['action']}')")
    assert set(lazy_mcp_server.monitors) == monitors_before


def test_assessor_only_observe_actions_are_the_monitor_readers():
    """observe's anomalies and aggregate stay available: they report nothing
    rather than seed values on a server where no update is assessed."""
    observe_actions = {action for tool, action in ASSESSOR_ONLY_CALLS.actions if tool == "observe"}
    assert observe_actions == {"agent", "compare", "similar"}
    assert not ASSESSOR_ONLY_CALLS.matches("observe", {"action": "anomalies"})
    assert not ASSESSOR_ONLY_CALLS.matches("observe", {"action": "aggregate"})
    assert not ASSESSOR_ONLY_CALLS.matches("observe", {"action": "audit_events"})


@pytest.mark.asyncio
async def test_assessor_only_tools_reached_through_use_tool(no_assessor):
    from src.mcp_handlers import dispatch_tool

    data = json.loads((await dispatch_tool(
        "use_tool", {"tool_name": "get_thresholds", "arguments": {}},
    ))[0].text)
    assert "ASSESSOR_DISABLED" in json.dumps(data)


def test_default_server_does_not_refuse_assessor_only_tools(monkeypatch):
    from src.services.tool_dispatch_service import _assessor_disabled_refusal

    monkeypatch.delenv("UNITARES_CHECKIN_ASSESSOR", raising=False)
    for tool in ASSESSOR_ONLY_CALLS.tools:
        assert _assessor_disabled_refusal(tool, {}) is None
    for tool, action in ASSESSOR_ONLY_CALLS.actions:
        assert _assessor_disabled_refusal(tool, {"action": action}) is None


def test_core_record_tools_are_never_refused(no_assessor):
    from src.services.tool_dispatch_service import _assessor_disabled_refusal

    for tool, arguments in (
        ("process_agent_update", {}), ("sync_state", {}), ("get_governance_metrics", {}),
        ("check_working_state", {}), ("record_result", {}), ("outcome_event", {}),
        ("knowledge", {"action": "search"}), ("store_finding", {}),
        ("search_shared_memory", {}), ("request_review", {}), ("dialectic", {"action": "request"}),
        ("export", {"action": "file", "complete_package": True}),
        ("onboard", {}), ("start_session", {}), ("identity", {}), ("agent", {"action": "get"}),
    ):
        assert _assessor_disabled_refusal(tool, arguments) is None, tool


# ---------------------------------------------------------------------------
# Background tasks and server instructions
# ---------------------------------------------------------------------------


def _started_task_names(monkeypatch):
    import src.background_tasks as background_tasks

    names = []

    def record(coro, *, name=None):
        coro.close()
        names.append(name)

    monkeypatch.setattr(background_tasks, "_supervised_create_task", record)
    background_tasks.start_all_background_tasks(set_ready=lambda: None)
    return names


def test_no_assessor_server_skips_only_the_assessor_coupled_tasks(no_assessor, monkeypatch):
    from src.background_tasks import ASSESSOR_COUPLED_TASKS

    without = set(_started_task_names(monkeypatch))
    monkeypatch.delenv("UNITARES_CHECKIN_ASSESSOR")
    with_assessor = set(_started_task_names(monkeypatch))

    assert ASSESSOR_COUPLED_TASKS <= with_assessor
    assert not ASSESSOR_COUPLED_TASKS & without
    assert with_assessor - without == ASSESSOR_COUPLED_TASKS
    # Housekeeping and the durable outcome-to-calibration drain keep running.
    for name in ("calibration_delivery", "partition_maintenance", "session_cleanup",
                 "dialectic_auto_resolve_sweeper", "deep_health_probe", "metadata_load"):
        assert name in without, name


@pytest.mark.parametrize("mode", ["progressive", "full"])
def test_instructions_describe_a_no_assessor_server(no_assessor, mode):
    from src.tool_modes import build_server_instructions

    from tests.test_tool_modes import (
        _REQUIRED_BY_MODE,
        _REQUIRED_IN_EVERY_MODE,
        INSTRUCTIONS_MAX_BYTES,
        REQUIRED_PHRASES_END_BY,
        _byte_end,
    )

    text = build_server_instructions(mode)
    assert "no assessor runs here, so it returns no verdict or risk." in text
    assert "raw recommendation, and effective action" not in text
    assert len(text.encode("utf-8")) <= INSTRUCTIONS_MAX_BYTES
    for phrase in _REQUIRED_IN_EVERY_MODE + _REQUIRED_BY_MODE[mode]:
        assert _byte_end(text, phrase) <= REQUIRED_PHRASES_END_BY, (mode, phrase)
    assert "—" not in text


def test_instructions_on_the_default_server_are_unchanged(monkeypatch):
    from src.tool_modes import build_server_instructions

    monkeypatch.delenv("UNITARES_CHECKIN_ASSESSOR", raising=False)
    text = build_server_instructions("progressive")
    assert (
        "sync_state records a check-in, raw recommendation, and effective action; "
        "a bounded excerpt of its report text is kept."
    ) in text
    assert "no assessor" not in text
