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


def _assert_no_reading(data):
    """As above, for a recovery reply whose `action` names what it did."""
    found = (_ASSESSMENT_KEYS - {"action"}) & set(_keys(data))
    assert not found, f"state readings in a no-assessor reply: {sorted(found)}"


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
        # The receipt keeps its checkpoint compact; the top-level assessor
        # field is what says no assessment ran.
        assert set(data["checkpoint"]) == {"checkpoint_id", "seq", "status"}
    else:
        assert data["checkpoint"]["assessment"] == {
            "assessor": "none", "status": "not_requested", "automatic_replay": False,
        }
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


@pytest.mark.legacy_identity_defaults
@pytest.mark.asyncio
async def test_check_working_state_points_at_the_gate_it_returns(
    no_assessor, durable_checkpoint_backend,
):
    from src.mcp_handlers import dispatch_tool

    first = json.loads((await dispatch_tool("process_agent_update", {"response_text": "one"}))[0].text)
    envelope = json.loads((await dispatch_tool(
        "check_working_state", {"agent_id": first["agent_id"]},
    ))[0].text)
    raw = json.loads((await dispatch_tool(
        "get_governance_metrics", {"agent_id": first["agent_id"]},
    ))[0].text)
    # The envelope lifts the gate into action_summary, as on the default
    # server; the raw payload keeps write_gate. Both carry writes_held, which
    # next_action names.
    assert envelope["action_summary"]["writes_held"] is False
    assert raw["write_gate"]["writes_held"] is False
    for data in (envelope, raw):
        assert "writes_held says whether a lifecycle hold applies" in data["next_action"]
        assert "write_gate says" not in data["next_action"]


@pytest.mark.legacy_identity_defaults
@pytest.mark.asyncio
async def test_checkins_advance_activity_accounting_without_an_assessor(
    no_assessor, durable_checkpoint_backend,
):
    """Readers that judge whether an agent is active see no-assessor check-ins."""
    from src.checkin_assessor import CHECKIN_RECORDED
    from src.mcp_handlers import dispatch_tool
    from src.mcp_handlers.shared import lazy_mcp_server

    counts = {}

    async def increment(agent_id, extra_metadata=None):
        counts[agent_id] = counts.get(agent_id, 0) + 1
        return counts[agent_id]

    durable_checkpoint_backend.increment_update_count.side_effect = increment

    first = json.loads((await dispatch_tool("process_agent_update", {"response_text": "one"}))[0].text)
    agent = first["agent_id"]
    meta = lazy_mcp_server.agent_metadata[agent]
    created_at = meta.created_at
    for text in ("two", "three"):
        reply = json.loads((await dispatch_tool(
            "process_agent_update", {"agent_id": agent, "response_text": text},
        ))[0].text)
        assert reply["success"] is True and reply["assessor"] == "none"

    # The same accounting the assessed path keeps after assessment, with a
    # neutral history entry where it records a policy action.
    assert meta.total_updates == 3 == counts[agent]
    assert meta.recent_decisions == [CHECKIN_RECORDED] * 3
    assert len(meta.recent_update_timestamps) == 3
    assert meta.last_update == meta.recent_update_timestamps[-1] > created_at
    assert meta.validate_consistency() == (True, [])
    persisted = durable_checkpoint_backend.increment_update_count.await_args
    assert persisted.args == (agent,)
    assert persisted.kwargs["extra_metadata"] == {
        "recent_update_timestamps": meta.recent_update_timestamps,
        "recent_decisions": [CHECKIN_RECORDED] * 3,
    }
    # Still no estimator anywhere.
    durable_checkpoint_backend.claim_checkpoint_assessment.assert_not_awaited()
    assert agent not in lazy_mcp_server.monitors


def test_the_neutral_history_entry_is_not_a_decision_the_loop_rules_count():
    """Ten rapid no-assessor check-ins trip no decision-loop rule; the
    timestamp rules still see them."""
    from datetime import datetime, timedelta, timezone

    from src.checkin_assessor import CHECKIN_RECORDED
    from src.loop_rules import LoopWindow, evaluate_loop_rules

    now = datetime.now(timezone.utc)
    stamps = [(now - timedelta(seconds=30 - 3 * i)).isoformat() for i in range(10)]
    window = dict(
        timestamps=stamps, decisions=[CHECKIN_RECORDED] * 10, now=now,
        in_recovery_grace=False, is_autonomous=False,
    )
    assert evaluate_loop_rules(LoopWindow(rapid_timestamps=[], skip_rapid=True, **window)) is None
    burst = [(now - timedelta(milliseconds=100 * (3 - i))).isoformat() for i in range(3)]
    reason = evaluate_loop_rules(LoopWindow(rapid_timestamps=burst, skip_rapid=False, **window))
    assert reason and reason.startswith("Rapid-fire updates detected")


@pytest.mark.asyncio
async def test_loop_advice_from_admission_is_returned_with_the_receipt(no_assessor):
    from datetime import datetime, timezone

    ledger = _CheckpointLedger()
    harness = _harness(ledger)
    # A full history: admission keeps the newest 20, so the list does not grow.
    harness.meta.loop_incidents = [
        {"detected_at": "2026-12-01T00:00:00+00:00", "reason": "older", "advisory": True}
        for _ in range(20)
    ]

    async def admit(agent_id, api_key, session_bound=False):
        # What validate_update_admission_async records under observe.
        harness.meta.loop_incidents.append({
            "detected_at": datetime.now(timezone.utc).isoformat(),
            "reason": "Rapid-fire updates detected (3+ updates within 0.5 seconds)",
            "cooldown_seconds": 0, "advisory": True,
        })
        harness.meta.loop_incidents = harness.meta.loop_incidents[-20:]
        return SimpleNamespace(agent_id=agent_id, posture="observe")

    with patch("src.agent_loop_detection.validate_update_admission_async", AsyncMock(side_effect=admit)):
        result = await _run(harness)
    assert result["success"] is True and result["assessor"] == "none"
    assert any(
        w.startswith("Loop pattern noticed: Rapid-fire updates detected") and "nothing was refused" in w
        for w in result["warnings"]
    ), result
    _assert_no_assessment(result)

    # Admission that records nothing new returns no advice.
    quiet = _harness(_CheckpointLedger(), key="work-unit-2")
    quiet.meta.loop_incidents = [{"detected_at": "x", "reason": "older", "advisory": True}]
    with patch("src.agent_loop_detection.validate_update_admission_async", _admission()):
        calm = await _run(quiet)
    assert calm["success"] is True
    assert not any("Loop pattern noticed" in w for w in calm.get("warnings", []))


@pytest.mark.asyncio
async def test_metrics_read_before_any_checkpoint(no_assessor):
    from src.services.runtime_queries import get_governance_metrics_data

    server = SimpleNamespace(agent_metadata={}, get_or_create_monitor=MagicMock())
    data = await get_governance_metrics_data("agent-without-checkins", {}, server=server)
    assert data["assessor"] == "none"
    assert data["last_checkpoint"] is None
    assert "last_checkpoint_error" not in data
    assert "No checkpoint has been recorded yet." in data["summary"]
    assert "could not be read" not in data["summary"]
    assert "retry" not in data["next_action"]
    server.get_or_create_monitor.assert_not_called()


@pytest.mark.asyncio
async def test_metrics_read_with_a_failed_checkpoint_read_does_not_claim_an_empty_history(
    no_assessor,
):
    """A record that could not be read is unknown, not empty."""
    from src.services.runtime_queries import get_governance_metrics_data

    db = AsyncMock()
    db.get_identity.return_value = SimpleNamespace(identity_id="identity-with-checkpoints")
    db.list_identity_checkpoints.side_effect = TimeoutError()
    server = SimpleNamespace(agent_metadata={}, get_or_create_monitor=MagicMock())
    with patch("src.db.get_db", return_value=db):
        data = await get_governance_metrics_data("agent-with-checkins", {}, server=server)
    assert data["assessor"] == "none"
    assert data["last_checkpoint"] is None
    assert data["last_checkpoint_error"] == "TimeoutError"
    assert "No checkpoint has been recorded" not in data["summary"]
    assert "The latest checkpoint could not be read (TimeoutError)" in data["summary"]
    assert "does not mean none was recorded" in data["summary"]
    assert "retry this read" in data["next_action"]
    server.get_or_create_monitor.assert_not_called()


@pytest.mark.parametrize("error", [None, "TimeoutError"])
def test_check_working_state_envelope_keeps_a_null_last_checkpoint(error):
    """The envelope must not drop last_checkpoint when it is null (contract:
    null before the first check-in and on a failed read)."""
    from src.mcp_handlers.middleware.envelope_step import build_experience_envelope

    payload = {
        "success": True, "agent_uuid": "agent-x", "assessor": "none",
        "last_checkpoint": None, "summary": "s", "next_action": "n",
    }
    if error:
        payload["last_checkpoint_error"] = error
    env = build_experience_envelope("check_working_state", "get_governance_metrics", payload)
    assert "last_checkpoint" in env and env["last_checkpoint"] is None
    assert env.get("last_checkpoint_error") == error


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


def _with_update_history(harness):
    """Give the harness's metadata stand-in the update-history API it lacks."""
    meta = harness.meta
    meta.recent_update_timestamps, meta.recent_decisions = [], []

    def add_recent_update(timestamp, decision):
        meta.recent_update_timestamps.append(timestamp)
        meta.recent_decisions.append(decision)

    meta.add_recent_update = add_recent_update
    harness.db.increment_update_count = AsyncMock(return_value=meta.total_updates + 1)
    return harness


@pytest.mark.asyncio
async def test_keyed_retry_returns_the_original_receipt_without_repeating_anything(no_assessor):
    from src.monitor_prediction import get_agent_predictions

    ledger = _CheckpointLedger()
    first = _with_update_history(_harness(ledger))
    admission = _admission()
    with patch("src.agent_loop_detection.validate_update_admission_async", admission):
        accepted = await _run(first)
        retry = _with_update_history(_harness(ledger))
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
    # Only the fresh acceptance advances check-in accounting.
    first.db.increment_update_count.assert_awaited_once()
    assert first.meta.total_updates == 6 and len(first.meta.recent_decisions) == 1
    retry.db.increment_update_count.assert_not_awaited()
    assert retry.meta.total_updates == 5 and retry.meta.recent_decisions == []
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
async def test_enforce_set_after_startup_is_refused_before_identity_or_admission(
    no_assessor, monkeypatch,
):
    """Nothing runs that could write: not identity resolution, not
    registration, not admission."""
    monkeypatch.setenv("UNITARES_POLICY_ACTUATION", "enforce")
    ledger = _CheckpointLedger()
    harness = _harness(ledger)
    resolve = AsyncMock(side_effect=AssertionError("identity resolution ran"))
    admission = AsyncMock(side_effect=AssertionError("admission ran"))
    with patch(
        "src.mcp_handlers.updates.phases.resolve_identity_and_guards", resolve,
    ), patch("src.agent_loop_detection.validate_update_admission_async", admission):
        result = await _run(harness)
    assert result["success"] is False
    assert result["error_code"] == "CHECKIN_ASSESSOR_CONFIG_ERROR"
    resolve.assert_not_awaited()
    admission.assert_not_awaited()
    assert ledger.accepted == []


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
async def test_record_result_ignores_a_monitor_left_in_memory(no_assessor, monkeypatch):
    """A monitor loaded before the operator switched the assessor off is not
    read: no behavioral EISV is attached and its last confidence is not used."""
    from src.outcomes import record_outcome

    captured = {}

    async def record_event(**kwargs):
        captured.update(kwargs)
        return "out-none-2"

    fake_db = SimpleNamespace(
        get_latest_eisv_by_agent_id=AsyncMock(return_value={"E": 0.7}),
        get_latest_confidence_before=AsyncMock(return_value=None),
        record_outcome_event=AsyncMock(side_effect=record_event),
    )
    stale = SimpleNamespace(
        _behavioral_state=SimpleNamespace(E=0.7, I=0.8, S=0.2, V=0.0, confidence=0.9),
        _prev_confidence=0.91,
        get_primary_eisv=MagicMock(side_effect=AssertionError("monitor read")),
    )
    runtime = SimpleNamespace(
        monitors={"agent-stale": stale}, get_or_create_monitor=MagicMock(),
    )
    monkeypatch.setattr("src.db.get_db", lambda: fake_db)
    monkeypatch.setattr("src.outcomes._get_monitor_runtime", lambda: runtime)

    await record_outcome({"agent_id": "agent-stale", "outcome_type": "task_completed"})

    detail = captured["detail"]
    assert "behavioral_eisv" not in detail
    assert detail["snapshot_missing"] is True
    assert detail.get("reported_confidence") is None
    assert detail.get("prediction_binding") != "prev_confidence_fallback"
    fake_db.get_latest_confidence_before.assert_awaited_once()
    runtime.get_or_create_monitor.assert_not_called()


@pytest.mark.asyncio
async def test_prediction_binding_ignores_a_monitor_left_in_memory(no_assessor, monkeypatch):
    """The check-in's prediction is in the neutral registry; a stale monitor's
    predictions and TTL are not consulted."""
    from src.monitor_prediction import register_agent_prediction
    from src.outcomes import record_outcome

    agent_id = "agent-stale-prediction"
    prediction_id = register_agent_prediction(agent_id, 0.7, checkpoint_id="ckpt-none-3")
    captured = {}

    async def record_bound(**kwargs):
        captured.update(kwargs)
        return {
            "status": "created", "outcome_id": "out-none-3",
            "outcome_type": kwargs["outcome_type"], "outcome_score": kwargs["outcome_score"],
            "is_bad": kwargs["is_bad"], "detail": kwargs["detail"],
            "eisv_snapshot": kwargs.get("eisv_snapshot"),
        }

    fake_db = SimpleNamespace(
        get_latest_eisv_by_agent_id=AsyncMock(return_value=None),
        record_bound_outcome_event=AsyncMock(side_effect=record_bound),
    )
    stale = SimpleNamespace(
        _open_predictions={},
        _prediction_ttl_seconds=0.0,
        lookup_prediction=MagicMock(side_effect=AssertionError("monitor read")),
    )
    runtime = SimpleNamespace(
        monitors={agent_id: stale}, get_or_create_monitor=MagicMock(),
    )
    monkeypatch.setattr("src.db.get_db", lambda: fake_db)
    monkeypatch.setattr("src.outcomes._get_monitor_runtime", lambda: runtime)

    await record_outcome({
        "agent_id": agent_id, "outcome_type": "task_completed", "prediction_id": prediction_id,
    })
    assert captured["detail"]["prediction_binding"] == "registry"
    assert captured["detail"]["checkpoint_id"] == "ckpt-none-3"
    stale.lookup_prediction.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", [
    {"action": "file"},
    {"action": "file", "complete_package": False},
    {"action": "file", "complete_package": "false"},
])
async def test_history_only_file_export_is_refused_before_any_pre_step(no_assessor, arguments):
    """Refused at dispatch, like the other assessor-only calls, so no pre-step
    can bind or mint an identity first."""
    from src.services.tool_dispatch_service import (
        _assessor_disabled_refusal,
        run_tool_dispatch_pipeline,
    )

    refusal = _assessor_disabled_refusal("export", arguments)
    assert refusal is not None
    data = json.loads(refusal[0].text)
    assert data["error_code"] == "ASSESSOR_DISABLED"
    assert "complete_package=true" in data["error"]

    pre_step = AsyncMock(side_effect=AssertionError("pre-step ran"))
    result = await run_tool_dispatch_pipeline(
        name="export", arguments=dict(arguments), pre_steps=[pre_step], post_steps=[],
    )
    assert json.loads(result[0].text)["error_code"] == "ASSESSOR_DISABLED"
    pre_step.assert_not_awaited()


@pytest.mark.parametrize("arguments", [
    {"action": "file", "complete_package": True},
    {"action": "file", "complete_package": "true"},
    # A value the schema rejects is left to the handler's own validation.
    {"action": "file", "complete_package": "sometimes"},
])
def test_complete_package_file_export_is_not_refused_at_dispatch(no_assessor, arguments):
    from src.services.tool_dispatch_service import _assessor_disabled_refusal

    assert _assessor_disabled_refusal("export", arguments) is None


def test_default_server_does_not_refuse_the_history_only_file_export(monkeypatch):
    from src.services.tool_dispatch_service import _assessor_disabled_refusal

    monkeypatch.delenv("UNITARES_CHECKIN_ASSESSOR", raising=False)
    assert _assessor_disabled_refusal("export", {"action": "file"}) is None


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
# Recovery and knowledge provenance: no monitor, no reading
# ---------------------------------------------------------------------------


@pytest.mark.legacy_identity_defaults
@pytest.mark.asyncio
async def test_self_recovery_check_reads_no_state_on_a_no_assessor_server(
    no_assessor, durable_checkpoint_backend,
):
    from src.mcp_handlers import dispatch_tool
    from src.mcp_handlers.shared import lazy_mcp_server

    first = json.loads((await dispatch_tool("process_agent_update", {"response_text": "one"}))[0].text)
    monitors_before = set(lazy_mcp_server.monitors)
    data = json.loads((await dispatch_tool(
        "self_recovery", {"action": "check", "agent_id": first["agent_id"]},
    ))[0].text)

    assert data["success"] is True, data
    assert data["assessor"] == "none"
    assert data["recovery_status"] == "not_needed" and data["eligible"] is False
    assert data["blockers"] == []
    _assert_no_assessment(data)
    assert "risk_authority" not in data and "recovery_policy" not in data
    # No advice to submit a check-in that would initialize a state estimate.
    assert not any("sync_state" in line for line in data["recommendations"])
    assert set(lazy_mcp_server.monitors) == monitors_before


def _paused_recovery_server(agent_uuid):
    from src.agent_metadata_model import AgentMetadata

    now = "2026-12-09T12:00:00+00:00"
    meta = AgentMetadata(
        agent_id=agent_uuid, status="paused", created_at=now, last_update=now,
        total_updates=4, paused_at=now,
    )
    server = SimpleNamespace(
        agent_metadata={agent_uuid: meta}, monitors={},
        get_or_create_monitor=MagicMock(side_effect=AssertionError("monitor created")),
    )
    return server, meta


def _recovery_patches(module, server, agent_uuid, store):
    from contextlib import ExitStack

    stack = ExitStack()
    stack.enter_context(patch(f"{module}.mcp_server", server))
    stack.enter_context(patch(f"{module}.require_registered_agent", return_value=(agent_uuid, None)))
    stack.enter_context(patch("src.mcp_handlers.knowledge.handlers.store_discovery_internal", store))
    stack.enter_context(patch("src.agent_storage.update_agent", new_callable=AsyncMock))
    stack.enter_context(patch("src.agent_storage.persist_runtime_state", new_callable=AsyncMock))
    stack.enter_context(patch(
        "src.mcp_handlers.lifecycle.helpers._invalidate_agent_cache", new_callable=AsyncMock,
    ))
    return stack


@pytest.mark.asyncio
async def test_quick_resume_on_a_no_assessor_server_reads_and_records_no_state(no_assessor):
    module = "src.mcp_handlers.lifecycle.self_recovery"
    from src.mcp_handlers.lifecycle.self_recovery import handle_quick_resume

    agent_uuid = "agent-none-quick"
    server, meta = _paused_recovery_server(agent_uuid)
    store = AsyncMock()
    with _recovery_patches(module, server, agent_uuid, store), patch(
        f"{module}.verify_agent_ownership", return_value=True,
    ):
        data = json.loads((await handle_quick_resume({"_agent_uuid": agent_uuid}))[0].text)

    assert data["recovered"] is True and data["assessor"] == "none", data
    assert meta.status == "active"
    _assert_no_assessment(data)
    assert "recovery_policy" not in data
    details = json.loads(store.await_args.kwargs["details"])
    assert details["assessor"] == "none"
    _assert_no_assessment(details)
    server.get_or_create_monitor.assert_not_called()


@pytest.mark.asyncio
async def test_reviewed_recovery_on_a_no_assessor_server_reads_and_records_no_state(no_assessor):
    module = "src.mcp_handlers.lifecycle.operations"
    from src.mcp_handlers.lifecycle.operations import handle_self_recovery_review

    agent_uuid = "agent-none-review"
    server, meta = _paused_recovery_server(agent_uuid)
    store = AsyncMock()
    with _recovery_patches(module, server, agent_uuid, store), patch(
        "src.mcp_handlers.utils.verify_agent_ownership", return_value=True,
    ):
        data = json.loads((await handle_self_recovery_review({
            "_agent_uuid": agent_uuid,
            "reflection": "I repeated the same failing step instead of reading the error.",
        }))[0].text)

    assert data["action"] == "resumed" and data["assessor"] == "none", data
    assert data["recovery_basis"] == "no_assessor"
    assert meta.status == "active"
    _assert_no_reading(data)
    assert "recovery_policy" not in data
    stored = store.await_args.kwargs
    assert "Metrics at reflection" not in stored["details"]
    assert "No assessor runs on this server" in stored["details"]
    assert stored["tags"] == ["recovery", "self-reflection", "ephemeral", "no_assessor"]
    server.get_or_create_monitor.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["archived", "deleted"])
async def test_reviewed_recovery_does_not_resume_an_archived_or_deleted_agent(no_assessor, status):
    """With no assessor no reading gates the resume, so status must."""
    module = "src.mcp_handlers.lifecycle.operations"
    from src.mcp_handlers.lifecycle.operations import handle_self_recovery_review

    agent_uuid = f"agent-none-{status}"
    server, meta = _paused_recovery_server(agent_uuid)
    meta.status = status
    store = AsyncMock()
    with _recovery_patches(module, server, agent_uuid, store), patch(
        "src.mcp_handlers.utils.verify_agent_ownership", return_value=True,
    ):
        from src.agent_storage import update_agent

        data = json.loads((await handle_self_recovery_review({
            "_agent_uuid": agent_uuid,
            "reflection": "I repeated the same failing step instead of reading the error.",
        }))[0].text)
        update_agent.assert_not_awaited()

    assert data["success"] is False
    assert data["error_code"] == "INVALID_STATUS_TRANSITION"
    assert meta.status == status
    store.assert_not_awaited()
    server.get_or_create_monitor.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["archived", "deleted"])
async def test_operator_resume_does_not_resume_an_archived_or_deleted_agent(no_assessor, status):
    module = "src.mcp_handlers.lifecycle.self_recovery"
    from src.mcp_handlers.lifecycle.self_recovery import handle_operator_resume_agent

    target = f"agent-none-op-{status}"
    server, meta = _paused_recovery_server(target)
    meta.status = status
    server.agent_metadata["operator-agent"] = SimpleNamespace(status="active")
    store = AsyncMock()
    with _recovery_patches(module, server, "operator-agent", store), patch(
        "src.mcp_handlers.identity.operator.is_operator_caller", return_value=True,
    ):
        from src.agent_storage import update_agent

        data = json.loads((await handle_operator_resume_agent({
            "_agent_uuid": "operator-agent", "target_agent_id": target, "reason": "bring it back",
        }))[0].text)
        update_agent.assert_not_awaited()

    assert data["success"] is False
    assert data["error_code"] == "INVALID_STATUS_TRANSITION"
    assert meta.status == status
    store.assert_not_awaited()
    server.get_or_create_monitor.assert_not_called()


@pytest.mark.asyncio
async def test_operator_resume_on_a_no_assessor_server_reads_and_records_no_state(no_assessor):
    module = "src.mcp_handlers.lifecycle.self_recovery"
    from src.mcp_handlers.lifecycle.self_recovery import handle_operator_resume_agent

    target = "agent-none-target"
    server, meta = _paused_recovery_server(target)
    server.agent_metadata["operator-agent"] = SimpleNamespace(status="active")
    store = AsyncMock()
    with _recovery_patches(module, server, "operator-agent", store), patch(
        "src.mcp_handlers.identity.operator.is_operator_caller", return_value=True,
    ):
        data = json.loads((await handle_operator_resume_agent({
            "_agent_uuid": "operator-agent", "target_agent_id": target, "reason": "stuck in a hold",
        }))[0].text)

    assert data["action"] == "operator_resume" and data["assessor"] == "none", data
    assert meta.status == "active"
    _assert_no_reading(data)
    assert "target_metrics" not in data and "recovery_policy" not in data
    details = json.loads(store.await_args.kwargs["details"])
    assert details["assessor"] == "none" and "target_metrics" not in details
    server.get_or_create_monitor.assert_not_called()


@pytest.mark.asyncio
async def test_store_provenance_records_no_seed_state_on_a_no_assessor_server(no_assessor):
    """A monitor some other read left in memory holds seed values, not a state."""
    from src.agent_metadata_model import AgentMetadata
    from src.governance_monitor import UNITARESMonitor
    from src.mcp_handlers.knowledge import mutation_helpers

    agent_uuid = "agent-none-provenance"
    now = "2026-12-09T12:00:00+00:00"
    meta = AgentMetadata(agent_id=agent_uuid, status="active", created_at=now, last_update=now)
    server = SimpleNamespace(
        agent_metadata={agent_uuid: meta},
        monitors={agent_uuid: UNITARESMonitor(agent_uuid, load_state=False)},
    )
    with patch.object(mutation_helpers, "mcp_server", server):
        provenance, _chain = await mutation_helpers._capture_store_provenance({}, agent_uuid)
    state = provenance["agent_state"]
    assert state["status"] == "active"
    for key in ("energy", "entropy", "coherence", "regime", "void_active"):
        assert key not in state, key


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
    """observe's anomalies read monitors for every agent with check-ins, which
    a no-assessor check-in counts; aggregate reads stored state rows, which
    such a server never writes, so it reports nothing and stays available."""
    observe_actions = {action for tool, action in ASSESSOR_ONLY_CALLS.actions if tool == "observe"}
    assert observe_actions == {"agent", "compare", "similar", "anomalies"}
    assert ASSESSOR_ONLY_CALLS.matches("observe", {"action": "anomalies"})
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
        ("knowledge", {"action": "search"}), ("store_finding", {}), ("update_finding", {}),
        ("search_shared_memory", {}), ("request_review", {}), ("dialectic", {"action": "request"}),
        ("file_claim", {"action": "claim"}), ("file_claim", {"action": "check"}),
        ("file_claim", {"action": "release"}), ("consult", {}),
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


def test_stdio_server_starts_the_ground_truth_collector_only_with_an_assessor():
    """The stdio entry point starts the collector itself, outside
    start_all_background_tasks, so it carries its own assessor check."""
    import ast
    import inspect

    import src.mcp_server_std as stdio

    tree = ast.parse(inspect.getsource(stdio.main).lstrip())
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    names = {"auto_ground_truth_collector_task", "collect_ground_truth_automatically"}
    uses = [
        node for node in ast.walk(tree)
        if (isinstance(node, ast.Name) and node.id in names)
        or (isinstance(node, ast.alias) and node.name in names)
    ]
    assert {getattr(node, "id", getattr(node, "name", None)) for node in uses} == names
    for node in uses:
        while node in parents and not (
            isinstance(node, ast.If) and "assessor_enabled" in ast.unparse(node.test)
        ):
            node = parents[node]
        assert isinstance(node, ast.If), "collector reachable without the assessor check"


@pytest.mark.parametrize("tool", [
    "sync_state", "process_agent_update", "check_working_state",
    "get_governance_metrics", "outcome_event",
])
def test_tool_descriptions_say_what_a_no_assessor_server_returns(tool):
    """Descriptions are one text for every server, so each one that promises
    a verdict, decision or EISV snapshot says what a no-assessor server does."""
    from src.mcp_handlers.tool_stability import resolve_tool_alias
    from src.tool_descriptions import TOOL_DESCRIPTIONS

    _actual, alias = resolve_tool_alias(tool)
    text = alias.migration_note if alias is not None else TOOL_DESCRIPTIONS[tool]
    first_paragraph = text.split("\n\n", 1)[0]
    assert "UNITARES_CHECKIN_ASSESSOR=none" in first_paragraph, tool


@pytest.mark.asyncio
async def test_health_endpoint_reports_checkin_assessor(monkeypatch):
    import json
    import time
    from types import SimpleNamespace

    from src.http_routes.health import http_health

    def _req():
        return SimpleNamespace(
            state=SimpleNamespace(
                _http_api_server_ready_fn=lambda: True,
                _http_api_server_start_time=time.time() - 5,
                _http_api_server_version="5.0.0",
                _http_api_server_build_sha="abc1234",
                _http_api_has_streamable_http=True,
            )
        )

    monkeypatch.setattr("src.db.get_db", lambda: SimpleNamespace(_pool=None))
    monkeypatch.delenv("UNITARES_CHECKIN_ASSESSOR", raising=False)
    default_body = json.loads((await http_health(_req())).body)
    assert default_body["checkin_assessor"] == "eisv"

    monkeypatch.setenv("UNITARES_CHECKIN_ASSESSOR", "none")
    off_body = json.loads((await http_health(_req())).body)
    assert off_body["checkin_assessor"] == "none"


@pytest.mark.asyncio
async def test_list_tools_omits_assessor_only_tools_when_assessor_is_off(monkeypatch):
    import json

    from src.checkin_assessor import ASSESSOR_ONLY_CALLS
    from src.interface_contract import build_interface_contract
    from src.mcp_handlers.introspection.tool_introspection import handle_list_tools
    from src.tool_mode_listing import advertised_tool_names

    monkeypatch.delenv("UNITARES_CHECKIN_ASSESSOR", raising=False)
    default_lite = json.loads((await handle_list_tools({"lite": True}))[0].text)
    default_names = {t["name"] for t in default_lite["tools"]}
    default_contract = build_interface_contract()
    assert "simulate_update" in default_names
    assert "calibration" in default_names
    assert default_lite["interface_contract"]["capability_count"] == len(default_names)

    monkeypatch.setenv("UNITARES_CHECKIN_ASSESSOR", "none")
    off_lite = json.loads((await handle_list_tools({"lite": True}))[0].text)
    off_lite_names = {t["name"] for t in off_lite["tools"]}
    off_contract = build_interface_contract()
    assert off_lite_names.isdisjoint(ASSESSOR_ONLY_CALLS.tools)
    assert {"start_session", "sync_state", "check_working_state", "store_finding"} <= off_lite_names
    # Negotiated contract count, hash, and full transport advertisement all agree.
    assert off_lite["interface_contract"]["capability_count"] == len(off_lite_names)
    assert off_lite["interface_contract"]["surface_sha256"] == off_contract["surface_sha256"]
    assert off_contract["surface_sha256"] != default_contract["surface_sha256"]
    assert {c["name"] for c in off_contract["capabilities"]} == off_lite_names
    assert advertised_tool_names("full") == off_lite_names

    off_full = json.loads((await handle_list_tools({"lite": False}))[0].text)
    off_full_names = {t["name"] for t in off_full["tools"]}
    assert off_full_names.isdisjoint(ASSESSOR_ONLY_CALLS.tools)
    for tier_names in off_full["tiers"].values():
        assert set(tier_names).isdisjoint(ASSESSOR_ONLY_CALLS.tools)


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["sync_state", "check_working_state", "record_result"])
async def test_describe_tool_omits_eisv_glossary_when_assessor_is_off(monkeypatch, tool_name):
    import json

    from src.governance_glossary import EISV_INLINE_SUMMARY
    from src.mcp_handlers.introspection.tool_introspection import handle_describe_tool

    monkeypatch.delenv("UNITARES_CHECKIN_ASSESSOR", raising=False)
    on_payload = json.loads((await handle_describe_tool({"tool_name": tool_name, "lite": False}))[0].text)
    assert EISV_INLINE_SUMMARY in on_payload["tool"]["description"]

    monkeypatch.setenv("UNITARES_CHECKIN_ASSESSOR", "none")
    off_payload = json.loads((await handle_describe_tool({"tool_name": tool_name, "lite": False}))[0].text)
    assert EISV_INLINE_SUMMARY not in off_payload["tool"]["description"]
