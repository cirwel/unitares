"""A real EISV pause, carried through lifecycle to both write gates.

The constant-substitution probes of 2026-11-15 found that no test both
reached the real estimator and followed its verdict to a refused write.
The posture and actuator tests in test_policy_actuation_posture.py feed a
hand-built pause result to a MagicMock monitor, and the write-gate tests in
test_circuit_breaker_enforcement.py and test_write_gate_and_all_clear.py
set ``meta.status = "paused"`` directly. Each link was covered on its own;
the chain was not.

Here a real ``UNITARESMonitor`` computes the verdict from its input, the
authenticated update boundary applies the deployment posture, and the same
metadata cache is then read by the check-in gate
(``resolve_identity_and_guards``) and the shared-memory gate
(``check_agent_can_operate``). PostgreSQL, authentication, and monitor-file
persistence are stubbed; the estimator, the posture resolver, the actuator
and both gates run unmodified.

The contract under test (src/agent_loop_detection.py):
- ``enforce``: an estimator pause becomes a lifecycle hold, and both gates
  refuse the next write with AGENT_PAUSED.
- ``observe`` (the default): the pause is kept in ``policy_evaluation`` but
  changes no lifecycle state, and both gates let the next write through.
- A benign input never holds writes, in either posture, so the gates react
  to the estimator's values and not merely to its being called.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import src.db as dbmod
import src.grounding.onboard_classifier as classifier
import src.mcp_handlers.context as ctxmod
import src.mcp_handlers.identity.handlers as id_handlers
import src.mcp_handlers.identity_bootstrap as ib
from src import agent_loop_detection as ald
from src import agent_storage
from src.agent_metadata_model import AgentMetadata
from src.governance_monitor import UNITARESMonitor
from src.mcp_handlers.support.agent_auth import check_agent_can_operate
from src.mcp_handlers.support.pause_ttl import describe_write_gate
from src.mcp_handlers.updates.context import UpdateContext
from src.mcp_handlers.updates.phases import resolve_identity_and_guards
from tests.helpers import parse_result

AGENT_UUID = "e2e0e2e0-1111-4222-8333-444455556666"

# A fresh monitor pauses on this input (CIRS risk ceiling). The values are
# the ones the probe used to obtain a genuine pause result.
PAUSE_INPUT = {
    "complexity": 1.0,
    "ethical_drift": [0.9, 0.9, 0.9],
    "task_type": "mixed",
    "response_text": "end-to-end pause probe",
}
PAUSE_CONFIDENCE = 0.05

BENIGN_INPUT = {
    "complexity": 0.3,
    "ethical_drift": [0.0, 0.0, 0.0],
    "task_type": "mixed",
    "response_text": "routine check-in",
}
BENIGN_CONFIDENCE = 0.8


def _fresh_meta() -> AgentMetadata:
    now = datetime.now(timezone.utc).isoformat()
    return AgentMetadata(
        agent_id=AGENT_UUID,
        status="active",
        created_at=now,
        last_update=now,
        label="e2e-pause-agent",
    )


def _patch_checkin_identity(monkeypatch) -> AsyncMock:
    """Resolve the next check-in to AGENT_UUID with caller-asserted proof."""
    monkeypatch.setattr(ctxmod, "get_context_agent_id", lambda: AGENT_UUID)
    monkeypatch.setattr(ctxmod, "get_context_session_key", lambda: "k")
    monkeypatch.setattr(
        ctxmod, "get_session_resolution_source", lambda: "explicit_client_session_id"
    )
    monkeypatch.setattr(ctxmod, "get_session_proof_origin", lambda: "caller_asserted")
    monkeypatch.setattr(ctxmod, "get_trajectory_confidence", lambda: None)
    monkeypatch.setattr(ib, "is_strict_identity_required", lambda: False)
    monkeypatch.setattr(
        classifier, "reconcile_resident_tags", AsyncMock(return_value=None)
    )

    class _DB:
        async def update_agent_fields(self, *a, **k):
            return None

        async def get_agent_label(self, agent_id):
            return None

    monkeypatch.setattr(dbmod, "get_db", lambda: _DB())
    persisted = AsyncMock(return_value=False)
    monkeypatch.setattr(id_handlers, "ensure_agent_persisted", persisted)
    return persisted


async def _check_in_through_real_estimator(
    monkeypatch, posture: str, agent_state: dict, confidence: float,
    *, auto_recovery=False, held_key=None, after_pause="paused", reused=False,
):
    """Run one authenticated update with a real monitor; return the pieces."""
    monkeypatch.setenv("UNITARES_POLICY_ACTUATION", posture)
    monkeypatch.setenv("UNITARES_AUTO_DIALECTIC_RECOVERY", "1" if auto_recovery else "0")

    meta = _fresh_meta()
    meta._registry_version = 1
    meta.api_key = held_key
    monitor = UNITARESMonitor(AGENT_UUID, load_state=False)
    cache = {AGENT_UUID: meta}
    db = MagicMock()
    db.increment_update_count = AsyncMock(return_value=1)
    durable_pause = db.pause_agent_with_token = AsyncMock(return_value={"applied": True})
    db.init = AsyncMock()
    if reused:
        durable_pause.return_value = {
            "applied": False, "reason": "already_paused_different_generation",
            "current_pause_token": "existing-token",
        }

    def pause_token():
        return "existing-token" if reused else durable_pause.await_args.kwargs["pause_token"]

    async def read_binding(key):
        assert key == AGENT_UUID and key not in cache
        if after_pause == "missing":
            raise ValueError("no durable identity")
        if after_pause == "unavailable":
            raise ConnectionError("database unavailable")
        if after_pause == "other_token":
            return {"status": "paused", "pause_token": "other-token"}
        if after_pause == "evicted":
            return {"status": "paused", "pause_token": pause_token()}
        if after_pause == "paused":
            # A concurrent reader refills the evicted slot while the authoritative
            # read is pending. PostgreSQL returns only a verifier.
            await ald.read_metadata(key)
            return {"status": "paused", "pause_token": pause_token()}
        return {"status": after_pause, "pause_token": None}

    db.read_authoritative_pause_binding = AsyncMock(side_effect=read_binding)
    broadcast = AsyncMock()

    async def read_identity(key):
        from tests.test_agent_storage import _make_identity

        assert key == AGENT_UUID and key not in cache
        return _make_identity(key, status="paused", metadata={
            "paused_at": pause_token(),
            "lifecycle_events": [durable_pause.await_args.kwargs["lifecycle_event"]],
        })

    db.get_identity = AsyncMock(side_effect=read_identity)
    db.get_latest_agent_state = AsyncMock(return_value=None)
    db.get_agent_label = AsyncMock(return_value=None)

    with patch.object(ald, "agent_metadata", cache), \
         patch("src.agent_metadata_persistence.agent_metadata", cache), \
         patch.object(ald, "monitors", {AGENT_UUID: monitor}), \
         patch.object(ald, "verify_agent_ownership", return_value=(True, None)), \
         patch.object(ald, "detect_loop_pattern", return_value=(False, "")), \
         patch.object(ald, "save_monitor_state_async", AsyncMock()), \
         patch("src.agent_lifecycle.get_or_create_monitor", return_value=monitor), \
         patch(
             "src.agent_monitor_state.hydrate_from_db_if_fresh",
             AsyncMock(return_value=False),
         ), \
         patch.object(agent_storage, "get_db", return_value=db), \
         patch("src.db.get_db", return_value=db), \
         patch(
             "src.broadcaster.broadcaster_instance.broadcast_event",
             broadcast,
         ):
        result = await ald.process_update_authenticated_async(
            AGENT_UUID,
            "test-key",
            dict(agent_state),
            confidence=confidence,
        )

    # The estimator really ran: its state advanced past the fresh monitor.
    assert monitor.state.update_count >= 1
    return SimpleNamespace(
        result=result, meta=cache.get(AGENT_UUID), cache=cache, durable_pause=durable_pause,
        broadcast=broadcast, binding=db.read_authoritative_pause_binding,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("held_key", ["test-key", None])
@pytest.mark.parametrize("after_pause", ["paused", "evicted"])
async def test_recovery_requires_local_credential_after_pause_refill(monkeypatch, held_key, after_pause):
    from src.mcp_handlers.response_formatter import _compact_enforcement

    tasks = set()
    worker = AsyncMock(wraps=ald._auto_initiate_dialectic_recovery)
    request = AsyncMock()
    with (
        patch.object(ald, "_background_tasks", tasks),
        patch.object(ald, "_auto_initiate_dialectic_recovery", worker),
        patch.object(ald.asyncio, "sleep", AsyncMock()),
        patch.object(ald, "load_metadata_async", AsyncMock()),
        patch("src.mcp_handlers.dialectic.reviewer.select_reviewer", AsyncMock(return_value="peer")),
        patch("src.mcp_handlers.dialectic.handlers.handle_request_dialectic_review", request),
    ):
        run = await _check_in_through_real_estimator(
            monkeypatch, "enforce", PAUSE_INPUT, PAUSE_CONFIDENCE,
            auto_recovery=True, held_key=held_key, after_pause=after_pause,
        )
        await asyncio.gather(*tasks)

    if after_pause == "paused":
        assert run.meta.api_key_hash and not run.meta.api_key
    else:
        assert run.meta is None
    compact = _compact_enforcement(run.result["enforcement"])
    for response in (run.result, compact):
        assert response["auto_recovery_initiated"] is bool(held_key)
        if not held_key:
            assert "no credential" in response["auto_recovery_note"]
            assert "self_recovery(action='check')" in response["auto_recovery_note"]
    if held_key:
        worker.assert_awaited_once()
        request.assert_awaited_once()
        assert request.await_args.args[0]["api_key"] == held_key
    else:
        worker.assert_not_called()
        request.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["active", "waiting_input", "archived", "deleted", "missing"])
@pytest.mark.parametrize("reused", [False, True])
async def test_pause_overtaken_before_reporting(monkeypatch, status, reused):
    from src.mcp_handlers.response_formatter import _compact_enforcement

    trips = []
    worker = AsyncMock()
    monkeypatch.setattr(ald, "_governance_pause_timestamps", trips)
    monkeypatch.setattr(ald, "_auto_initiate_dialectic_recovery", worker)
    run = await _check_in_through_real_estimator(
        monkeypatch, "enforce", PAUSE_INPUT, PAUSE_CONFIDENCE,
        auto_recovery=True, after_pause=status, reused=reused,
    )
    result = run.result
    released = status in ("active", "waiting_input")
    action = "proceed" if released and not reused else "pause"
    assert result["decision"]["action"] == action
    assert result["policy_evaluation"]["action"] == "pause"
    assert result["paused"] is result["circuit_breaker_triggered"] is False
    receipt = result["enforcement"]
    assert receipt["applied"] is receipt["durable"] is (not reused)
    assert receipt["effective_action"] == action
    if reused:
        assert not receipt.get("actuation_id")
        assert "applied and then released" not in str(result)
    else:
        assert receipt["actuation_id"] == run.durable_pause.await_args.kwargs["lifecycle_event"]["actuation_id"]
    for response in (result, _compact_enforcement(receipt)):
        assert response["auto_recovery_initiated"] is False
        if released:
            assert "released" in response["auto_recovery_note"]
            assert "Do not continue check-ins" not in str(response)
        else:
            assert status in response["auto_recovery_note"]
            assert "released" not in response["auto_recovery_note"]
            assert receipt["lifecycle_status"] == status
    assert "self_recovery" not in str(result)
    assert not trips
    run.binding.assert_awaited_once_with(AGENT_UUID)
    run.broadcast.assert_not_called()
    worker.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("reused", [False, True])
async def test_replacement_pause_still_holds_without_announcing_the_old_trip(monkeypatch, reused):
    trips = []
    monkeypatch.setattr(ald, "_governance_pause_timestamps", trips)
    run = await _check_in_through_real_estimator(
        monkeypatch, "enforce", PAUSE_INPUT, PAUSE_CONFIDENCE,
        auto_recovery=True, after_pause="other_token", reused=reused,
    )
    assert run.result["paused"] is True
    assert run.result["decision"]["action"] == "pause"
    receipt = run.result["enforcement"]
    assert receipt["applied"] and receipt["effective_action"] == "pause"
    assert "newer" in receipt["note"]
    assert run.result["auto_recovery_initiated"] is False
    assert not trips
    run.broadcast.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("reused", [True, False])
async def test_unavailable_binding_does_not_announce_a_live_trip(monkeypatch, reused):
    trips = []
    monkeypatch.setattr(ald, "_governance_pause_timestamps", trips)
    run = await _check_in_through_real_estimator(
        monkeypatch, "enforce", PAUSE_INPUT, PAUSE_CONFIDENCE,
        auto_recovery=True, after_pause="unavailable", reused=reused,
    )
    receipt = run.result["enforcement"]
    from src.mcp_handlers.response_formatter import _compact_enforcement

    assert receipt["applied"] is receipt["durable"] is True
    assert run.result["paused"] is True
    assert "unconfirmed" in _compact_enforcement(receipt)["note"]
    assert run.result["decision"]["action"] == "pause"
    assert run.result["auto_recovery_initiated"] is False
    if reused:
        assert receipt["failure"] == "pause_generation_unconfirmed"
    assert not trips
    run.broadcast.assert_not_called()


async def _gates_refuse(monkeypatch, cache: dict) -> tuple[bool, bool]:
    """Ask both write gates about the next write, reading the same cache."""
    _patch_checkin_identity(monkeypatch)
    server = SimpleNamespace(agent_metadata=cache)

    with patch("src.mcp_handlers.shared.get_mcp_server", return_value=server):
        kg_refusal = check_agent_can_operate(AGENT_UUID)

    ctx = UpdateContext(arguments={"agent_id": AGENT_UUID})
    ctx.mcp_server = server
    checkin_refusal = await resolve_identity_and_guards(ctx)

    for refusal in (kg_refusal, checkin_refusal):
        if refusal is not None:
            data = parse_result(refusal)
            assert data["success"] is False
            assert data["error_code"] == "AGENT_PAUSED"
    return kg_refusal is not None, checkin_refusal is not None


@pytest.mark.asyncio
async def test_enforced_estimator_pause_holds_both_write_gates(monkeypatch):
    run = await _check_in_through_real_estimator(
        monkeypatch, "enforce", PAUSE_INPUT, PAUSE_CONFIDENCE
    )
    result, meta = run.result, run.meta

    # The verdict came from the estimator, not from a fixture.
    assert result["policy_evaluation"]["action"] == "pause"
    assert result["decision"]["action"] == "pause"

    # Lifecycle: the actuator committed a durable pause and recorded it.
    run.durable_pause.assert_awaited_once()
    assert run.durable_pause.await_args.args[0] == AGENT_UUID
    assert meta.status == "paused"
    assert meta.paused_at
    enforcement = result["enforcement"]
    assert enforcement["posture"] == "enforce"
    assert enforcement["applied"] is True
    assert enforcement["durable"] is True
    paused_events = [e for e in meta.lifecycle_events if e["event"] == "paused"]
    assert len(paused_events) == 1
    assert paused_events[0]["actuation_id"] == enforcement["actuation_id"]

    # Write gates: the next check-in and the next shared-memory entry are refused.
    assert describe_write_gate(meta)["writes_held"] is True
    assert await _gates_refuse(monkeypatch, run.cache) == (True, True)


@pytest.mark.asyncio
async def test_observed_estimator_pause_changes_no_lifecycle_or_gate(monkeypatch):
    run = await _check_in_through_real_estimator(
        monkeypatch, "observe", PAUSE_INPUT, PAUSE_CONFIDENCE
    )
    result, meta = run.result, run.meta

    # The same input yields the same raw recommendation ...
    assert result["policy_evaluation"]["action"] == "pause"
    # ... projected to non-coercive guidance, with nothing applied.
    assert result["decision"]["action"] == "proceed"
    assert result["decision"]["recommended_action"] == "pause"
    assert result["enforcement"]["posture"] == "observe"
    assert result["enforcement"]["applied"] is False

    run.durable_pause.assert_not_awaited()
    assert meta.status == "active"
    assert meta.paused_at is None
    assert not [e for e in meta.lifecycle_events if e["event"] == "paused"]

    assert describe_write_gate(meta)["writes_held"] is False
    assert await _gates_refuse(monkeypatch, run.cache) == (False, False)


@pytest.mark.asyncio
@pytest.mark.parametrize("posture", ["enforce", "observe"])
async def test_benign_estimator_verdict_never_holds_writes(monkeypatch, posture):
    run = await _check_in_through_real_estimator(
        monkeypatch, posture, BENIGN_INPUT, BENIGN_CONFIDENCE
    )

    assert run.result["policy_evaluation"]["action"] == "proceed"
    run.durable_pause.assert_not_awaited()
    assert run.meta.status == "active"
    assert await _gates_refuse(monkeypatch, run.cache) == (False, False)


@pytest.mark.asyncio
async def test_pause_event_keeps_pre_eviction_label(monkeypatch):
    emit = MagicMock()
    monkeypatch.setattr("src.agent_metadata_model._emit_lifecycle_event", emit)
    await _check_in_through_real_estimator(
        monkeypatch, "enforce", PAUSE_INPUT, PAUSE_CONFIDENCE, after_pause="evicted",
    )
    assert emit.call_args.kwargs["label"] == "e2e-pause-agent"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["archived", "deleted", "missing", "waiting_input", "active"])
@pytest.mark.parametrize("reused", [False, True])
async def test_formatted_transition_does_not_offer_recovery_without_a_hold(monkeypatch, status, reused):
    from copy import deepcopy
    from src.mcp_handlers.middleware.envelope_step import build_experience_envelope
    from src.mcp_handlers.response_formatter import format_response

    run = await _check_in_through_real_estimator(
        monkeypatch, "enforce", PAUSE_INPUT, PAUSE_CONFIDENCE, after_pause=status, reused=reused,
    )
    open_gate = status in ("active", "waiting_input")
    for mode in ("compact", "receipt", "mirror", "minimal", "standard", "full"):
        args = {"response_mode": mode}
        formatted = format_response(deepcopy(run.result), args)
        envelope = build_experience_envelope("sync_state", "process_agent_update", formatted, args)
        state = envelope.get("state_summary", envelope)
        assert state["action"] == ("proceed" if open_gate and not reused else "pause"), mode
        assert "self_recovery" not in str(envelope), mode
        if not open_gate:
            assert status in envelope["next_action"], mode
        elif reused:
            assert "released" in envelope["next_action"], mode
