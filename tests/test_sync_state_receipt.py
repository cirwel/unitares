"""sync_state(response_mode='receipt'): a reply sized for a routine check-in (#3435).

Since interface contract 4.0.0 the receipt is ``sync_state.receipt.v2``
(#3460 step 4): it records rather than grades. A routine check-in carries no
action and no risk score, only what was saved and where the estimate can be
read; what the estimate recommends comes back under ``advice``.

The receipt is reply shaping only. The check-in, its assessment and every
persisted record are the same in every mode; ``response_mode='full'`` still
returns the canonical payload. The cases below run the real formatter and the
real envelope builder over hand-built payloads in the live shape, as
tests/test_response_budgets.py does.

The golden file pins the existing modes: it holds a SHA-256 of every
canonical and friendly reply below in each pre-existing mode, generated from
the tree before receipt mode existed. ``python3 -m tests.test_sync_state_receipt``
regenerates it; run that only to record an intended change of an existing mode.
"""

from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from mcp.types import TextContent

from src.checkpoints import CheckpointReceipt
from src.mcp_handlers.middleware import DispatchContext
from src.mcp_handlers.middleware.envelope_helpers import (
    _RECEIPT_RECORDED,
    _RECEIPT_RECORDED_STATE_UNCONFIRMED,
    _RECEIPT_RECORDED_STATE_UNREPORTED,
)
from src.mcp_handlers.middleware.envelope_step import (
    apply_experience_envelope,
    build_experience_envelope,
)
from src.mcp_handlers.response_formatter import format_response
from src.model_harness_provenance import build_runtime_provenance_from_values
from src.services import model_observations as observations
from src.services.checkpoint_service import (
    checkpoint_boundary_response,
    checkpoint_response,
)
from src.services.update_response_service import serialize_process_update_response
from src.state_persistence import (
    STATE_PERSISTENCE_UNCONFIRMED_WARNING,
    StatePersistenceReceipt,
)
from tests.helpers import parse_result

GOLDEN = Path(__file__).parent / "fixtures" / "sync_state_receipt" / "pre_receipt_digests.json"
RECEIPT_SCHEMA = "sync_state.receipt.v2"
# The issue's target for a routine check-in, in characters of the reply.
ROUTINE_RECEIPT_CHARS = 500

_AGENT = "88d266a0-c058-4053-bc38-13f6bcfb7551"
_CHECKPOINT = "bd7fd3ae-10d7-4124-9b55-d2f5d44ed6f7"
_ATTEMPT = "c9d2be90-f0ca-42b6-b8b6-8c00a42ff151"
_PREDICTION = "64c5d92a-fe16-46a5-93f0-4e7c2848aa06"
_EXISTING_MODES = ("auto", "compact", "minimal", "mirror", "standard", "full")


# --- payload builders (live shape) ------------------------------------------


def _source(**decision_overrides) -> dict:
    decision = {
        "action": "proceed",
        "sub_action": "approve",
        "reason": "Low risk (27.0%) - healthy operating range",
        "margin": "comfortable",
        "nearest_edge": None,
        "unmeasurable_edges": ["coherence"],
        "margin_scope": "measured_edges_only",
    }
    decision.update(decision_overrides)
    return {
        "success": True,
        "agent_id": _AGENT,
        "status": "healthy",
        "health_status": "healthy",
        "prediction_id": _PREDICTION,
        "decision": decision,
        "metrics": {
            "E": 0.72,
            "I": 0.79,
            "S": 0.21,
            "V": -0.02,
            "coherence": 0.4830146074987347,
            "coherence_source": "legacy_tanh_v",
            "coherence_role": "ode_control_feedback",
            "risk_score": 0.27,
            "verdict": "safe",
            "health_status": "healthy",
            "primary_eisv_source": "behavioral",
        },
    }


def _pause_source() -> dict:
    source = _source(
        action="pause",
        sub_action="reject",
        reason="Risk crossed the pause threshold.",
        margin="critical",
        nearest_edge="risk_pause",
    )
    source["status"] = source["health_status"] = "critical"
    source["metrics"]["risk_score"] = 0.82
    source["metrics"]["verdict"] = "high-risk"
    return source


def _cases() -> dict:
    routine = _source()
    no_prediction = _source()
    no_prediction.pop("prediction_id")
    guide = _source(sub_action="guide", reason="Drift rising - narrow scope.")
    provisional = _source()
    provisional["metrics"]["primary_eisv_source"] = "ode_fallback"
    warned = _source()
    warned["warnings"] = ["confidence dampened: weak identity binding"]
    all_edges = _source(unmeasurable_edges=[], margin_scope="all_edges")
    return {
        "routine": routine,
        "no_prediction": no_prediction,
        "guide": guide,
        "pause": _pause_source(),
        "provisional": provisional,
        "warned": warned,
        "all_edges": all_edges,
    }


def _checkpoint(*, replayed: bool = False) -> dict:
    return CheckpointReceipt(
        checkpoint_id=_CHECKPOINT, identity_id=41, seq=7, prev_checkpoint_id=None,
        recorded_at=datetime(2026, 11, 2, 12, 0, tzinfo=timezone.utc),
        accepted_attempt_id=_ATTEMPT, replayed=replayed, retry_safe=True,
    ).to_dict()


def _with_receipts(source: dict, *, state_id=41) -> dict:
    payload = deepcopy(source)
    payload["checkpoint"] = _checkpoint()
    payload["state_persistence"] = StatePersistenceReceipt(state_id).to_dict()
    return payload


def _envelope(source: dict, mode: str) -> dict:
    arguments = {"response_mode": mode}
    formatted = format_response(deepcopy(source), dict(arguments))
    # The service attaches the checkpoint after formatting
    # (serialize_process_update_response); do the same here, so the golden
    # digests cover how every mode projects it.
    if "checkpoint" in source:
        formatted["checkpoint"] = deepcopy(source["checkpoint"])
    return build_experience_envelope(
        "sync_state", "process_agent_update", formatted, dict(arguments)
    )


def _receipt(source: dict) -> dict:
    arguments = {"response_mode": "receipt"}
    formatted = format_response(deepcopy(source), dict(arguments))
    # The service attaches the checkpoint after formatting
    # (serialize_process_update_response); do the same here.
    if "checkpoint" in source:
        formatted["checkpoint"] = deepcopy(source["checkpoint"])
    return build_experience_envelope(
        "sync_state", "process_agent_update", formatted, dict(arguments)
    )


def _chars(payload: dict) -> int:
    return len(json.dumps(payload, ensure_ascii=False))


def _golden_snapshot() -> dict:
    snapshot = {}
    for name, source in _cases().items():
        for receipts in (False, True):
            payload = _with_receipts(source) if receipts else source
            for mode in _EXISTING_MODES:
                key = f"{name}|{'receipts' if receipts else 'bare'}|{mode}"
                snapshot[key] = {
                    "canonical": format_response(deepcopy(payload), {"response_mode": mode}),
                    "sync_state": _envelope(payload, mode),
                }
    return snapshot


# --- existing modes are unchanged -------------------------------------------


def _digest(value) -> str:
    # Key order is part of the wire shape, so the digest keeps it.
    return hashlib.sha256(json.dumps(value, ensure_ascii=False).encode("utf-8")).hexdigest()


def _golden_digests() -> dict:
    return {key: _digest(value) for key, value in _golden_snapshot().items()}


def test_existing_modes_are_byte_for_byte_unchanged():
    golden = json.loads(GOLDEN.read_text())
    current = _golden_digests()
    assert current.keys() == golden.keys()
    changed = sorted(key for key in golden if current[key] != golden[key])
    assert not changed, changed


# --- routine receipt ---------------------------------------------------------


def test_routine_proceed_receipt_records_and_does_not_grade():
    env = _receipt(_with_receipts(_source()))

    assert set(env) == {
        "success", "tool", "schema", "checkpoint", "recorded", "prediction_id",
    }
    assert env["success"] is True
    assert env["tool"] == "sync_state"
    assert env["schema"] == RECEIPT_SCHEMA
    assert env["checkpoint"] == {
        "checkpoint_id": _CHECKPOINT, "seq": 7, "status": "accepted",
    }
    assert env["prediction_id"] == _PREDICTION
    # The estimate is disclosed, with where to read it, rather than kept
    # silently: the reply is a record of the check-in, not a grade of it.
    assert env["recorded"] == _RECEIPT_RECORDED
    assert "check_working_state" in env["recorded"]
    assert "response_mode='full'" in env["recorded"]
    # No grade, and no caveat on a verdict the reply does not show. No advice
    # means keep the cadence.
    for graded in (
        "action", "risk_score", "sub_action", "reason", "verdict_caveat",
        "advice", "next_action", "recovery_hint",
    ):
        assert graded not in env, graded
    # A durable write needs no persistence receipt in this shape.
    assert "state_persistence" not in env
    assert _chars(env) < ROUTINE_RECEIPT_CHARS, (_chars(env), env)


def test_routine_receipt_carries_no_grade_and_no_internal_state():
    encoded = json.dumps(_receipt(_with_receipts(_source())))
    assert "proceed" not in encoded
    assert "0.27" not in encoded
    for omitted in (
        "state_summary", "action_summary", "risk_summary", "raw_governance",
        "raw_governance_hint", "legacy_diagnostics", "event_id", "margin",
        "E\"", "phi",
    ):
        assert omitted not in encoded, omitted


def test_fully_measured_routine_proceed_has_the_same_record():
    env = _receipt(_with_receipts(_cases()["all_edges"]))
    assert set(env) == {
        "success", "tool", "schema", "checkpoint", "recorded", "prediction_id",
    }


def test_prediction_id_only_when_minted():
    env = _receipt(_with_receipts(_cases()["no_prediction"]))
    assert "prediction_id" not in env


# --- non-routine receipts ----------------------------------------------------


def test_pause_receipt_carries_its_advice_reason_next_action_and_caveat():
    env = _receipt(_with_receipts(_pause_source()))

    advice = env["advice"]
    assert advice["action"] == "pause"
    assert advice["sub_action"] == "reject"
    assert advice["reason"] == "Risk crossed the pause threshold."
    assert advice["next_action"].startswith("Paused - stop this line of work")
    assert advice["caveat"]
    # The reason says why; the risk score stays on compact, full and
    # check_working_state.
    assert "risk_score" not in env and "risk_score" not in advice
    assert "0.82" not in json.dumps(env)
    assert env["recorded"] == _RECEIPT_RECORDED
    for top_level in ("action", "sub_action", "reason", "next_action", "verdict_caveat"):
        assert top_level not in env, top_level
    for omitted in ("state_summary", "action_summary", "raw_governance"):
        assert omitted not in env


def test_pause_without_unassessed_edges_still_carries_a_caveat():
    source = _pause_source()
    source["decision"]["unmeasurable_edges"] = []
    source["decision"]["margin_scope"] = "all_edges"
    env = _receipt(source)
    assert env["advice"]["caveat"]
    assert "unassessed" not in env["advice"]["caveat"]


def test_guided_proceed_keeps_its_guidance_as_advice():
    env = _receipt(_cases()["guide"])
    assert env["advice"]["action"] == "proceed"
    assert env["advice"]["sub_action"] == "guide"
    assert env["advice"]["reason"] == "Drift rising - narrow scope."
    assert env["advice"]["caveat"]


def test_approved_proceed_above_the_recovery_ceiling_keeps_its_hint():
    """An approve at risk 0.42 still carries the envelope's recovery hint:
    the hint speaks only when risk needs attention, so it is not routine."""
    from src.mcp_handlers.middleware.envelope_helpers import _clean_receipt_text

    source = _source(reason="Moderate risk (42.0%)")
    source["metrics"]["risk_score"] = 0.42
    full = _envelope(_with_receipts(deepcopy(source)), "compact")
    assert full.get("recovery_hint")
    env = _receipt(_with_receipts(source))
    advice = env["advice"]
    # The hint is the advice; an approved proceed adds no action to it.
    assert "action" not in advice and "sub_action" not in advice
    assert advice["recovery_hint"] == _clean_receipt_text(full["recovery_hint"])
    assert "void" not in advice["recovery_hint"].lower()
    assert "risk_score" not in env


def test_provisional_routine_proceed_has_no_verdict_to_qualify():
    env = _receipt(_cases()["provisional"])
    assert "advice" not in env
    assert "provisional" not in json.dumps(env).lower()


def test_provisional_advice_keeps_the_provisional_disclosure():
    source = _cases()["provisional"]
    source["decision"].update(sub_action="guide", reason="Drift rising - narrow scope.")
    caveat = _receipt(source)["advice"]["caveat"]
    assert "provisional" in caveat.lower()
    assert "unassessed: stability" in caveat
    assert "coherence" not in caveat
    assert "ode_fallback" not in caveat


def test_warnings_reach_the_receipt():
    env = _receipt(_cases()["warned"])
    assert env["warnings"] == ["confidence dampened: weak identity binding"]


def _recall_receipt(source: dict) -> dict:
    arguments = {"response_mode": "receipt", "include_memory_suggestions": True}
    formatted = format_response(deepcopy(source), dict(arguments))
    return build_experience_envelope(
        "sync_state", "process_agent_update", formatted, dict(arguments)
    )


def test_opted_in_empty_recall_reaches_the_receipt():
    """[] is the answer to an opted-in recall (0 hits), not an omission."""
    assert "memory_suggestions" not in _receipt(_source())
    assert _recall_receipt(_source())["memory_suggestions"] == []


def test_degraded_recall_reaches_the_receipt():
    source = _source()
    source["knowledge_surfacing_degraded"] = True
    env = _recall_receipt(source)
    assert env["knowledge_surfacing_degraded"] is True
    assert "search_shared_memory" in env["knowledge_surfacing_note"]


def test_unconfirmed_state_write_reports_its_persistence():
    source = _source()
    source["warnings"] = [STATE_PERSISTENCE_UNCONFIRMED_WARNING]
    env = _receipt(_with_receipts(source, state_id=None))
    assert env["state_persistence"]["status"] == "unconfirmed"
    assert STATE_PERSISTENCE_UNCONFIRMED_WARNING in env["warnings"]
    # "Saved" is said only of what the reply can confirm.
    assert env["recorded"] == _RECEIPT_RECORDED_STATE_UNCONFIRMED


def test_an_unreported_state_write_is_not_called_recorded():
    """With no state-write receipt the reply confirms only the checkpoint."""
    payload = deepcopy(_source())
    payload["checkpoint"] = _checkpoint()
    env = _receipt(payload)
    assert env["recorded"] == _RECEIPT_RECORDED_STATE_UNREPORTED
    assert "estimate:" not in env["recorded"]
    assert "state_persistence" not in env


def test_review_nudge_is_a_next_action_on_a_receipt():
    payload = format_response(deepcopy(_source()), {"response_mode": "receipt"})
    payload["review_suggested"] = {"trigger": "low_confidence"}
    env = build_experience_envelope(
        "sync_state", "process_agent_update", payload, {"response_mode": "receipt"}
    )
    assert "request_review" in env["advice"]["next_action"]
    assert "action" not in env["advice"]


def test_receipt_routine_guidance_is_decided_by_type_not_text(monkeypatch):
    """A reworded cadence sentence must not change whether it is emitted."""
    from src.mcp_handlers.middleware import envelope_step

    reworded = "Entirely different words."
    monkeypatch.setattr(
        envelope_step,
        "_friendly_action_hint",
        lambda value: reworded if isinstance(value, str) else value,
    )
    # Premise: the patch replaced the cadence sentence outright.
    assert _envelope(_source(), "compact")["next_action"] == reworded
    env = _receipt(_source())
    assert "advice" not in env and "next_action" not in env


def test_review_nudge_and_recovery_hint_both_reach_the_receipt():
    """A nudged proceed above the recovery ceiling keeps both: the nudge is in
    next_action and the hint carries guidance next_action does not."""
    source = _source(reason="Moderate risk (42.0%)")
    source["metrics"]["risk_score"] = 0.42

    def build(mode):
        # The formatter attaches review_suggested; set it after, as the
        # nudge test above does.
        payload = format_response(deepcopy(source), {"response_mode": mode})
        payload["review_suggested"] = {"trigger": "low_confidence"}
        return build_experience_envelope(
            "sync_state", "process_agent_update", payload, {"response_mode": mode}
        )

    from src.mcp_handlers.middleware.envelope_helpers import _clean_receipt_text

    full = build("compact")
    assert full.get("recovery_hint") and "request_review" in full["next_action"]
    advice = build("receipt")["advice"]
    assert advice["next_action"] == _clean_receipt_text(full["next_action"])
    assert advice["recovery_hint"] == _clean_receipt_text(full["recovery_hint"])
    assert "void" not in advice["recovery_hint"].lower()


def test_nudge_is_read_where_the_envelope_reads_it():
    """review_suggested only inside raw_governance appends no nudge, so the
    receipt emits no next_action for it."""
    formatted = format_response(deepcopy(_source()), {"response_mode": "receipt"})
    formatted.pop("review_suggested", None)
    wrapped = {**formatted, "raw_governance": {"review_suggested": {"trigger": "low_confidence"}}}
    env = build_experience_envelope(
        "sync_state", "process_agent_update", wrapped, {"response_mode": "receipt"}
    )
    assert "advice" not in env and "next_action" not in env


def test_receipt_size_hint_never_recommends_a_larger_mode():
    from src.mcp_handlers.middleware.envelope_helpers import _attach_response_size

    big = {"success": True, "tool": "sync_state", "schema": "sync_state.receipt.v1",
           "warnings": ["x" * 5_000]}
    _attach_response_size(big, "sync_state", {"response_mode": "receipt"}, {"_mode": "receipt"})
    assert "reduce_with" not in big["_response_size"]
    recalled = {**big, "memory_suggestions": [{"summary": "y"}]}
    recalled.pop("_response_size")
    _attach_response_size(recalled, "sync_state", {"response_mode": "receipt"}, {"_mode": "receipt"})
    assert "include_memory_suggestions" in recalled["_response_size"]["reduce_with"]


# --- canonical name and full mode -------------------------------------------


def test_full_mode_still_returns_the_canonical_payload():
    env = _envelope(_with_receipts(_source()), "full")
    assert "raw_governance" in env
    assert "schema" not in env or env["schema"] != RECEIPT_SCHEMA


def test_canonical_receipt_request_returns_the_compact_payload_labelled():
    formatted = format_response(deepcopy(_source()), {"response_mode": "receipt"})
    compact = format_response(deepcopy(_source()), {"response_mode": "compact"})
    assert formatted.pop("_mode") == "receipt"
    assert compact.pop("_mode") == "compact"
    assert formatted == compact


# --- checkpoint replay -------------------------------------------------------


def _service_ctx(kind: str):
    receipt = CheckpointReceipt(
        checkpoint_id=_CHECKPOINT, identity_id=41, seq=7, prev_checkpoint_id=None,
        recorded_at=datetime(2026, 11, 2, 12, 0, tzinfo=timezone.utc),
        accepted_attempt_id=_ATTEMPT, replayed=kind == "replay", retry_safe=True,
    )
    return SimpleNamespace(
        agent_id=_AGENT, checkpoint_receipt=None if kind == "unconfirmed" else receipt,
        checkpoint_unconfirmed=kind == "unconfirmed", checkpoint_key="stable-key",
        checkpoint_attempt_id=_ATTEMPT, checkpoint_assessment=SimpleNamespace(claimed=True),
        checkpoint_assessment_status={
            "accepted": "completed", "replay": "not_repeated", "unconfirmed": None,
        }[kind],
    )


@pytest.fixture
def _no_later_notices(monkeypatch):
    monkeypatch.setattr(
        "src.services.model_observations.attach_model_observation",
        AsyncMock(side_effect=lambda result: result),
    )
    monkeypatch.setattr(
        "src.knowledge_notices.attach_notices",
        AsyncMock(side_effect=lambda name, arguments, ctx, result: result),
    )


async def _through_alias(raw, mode="receipt"):
    return parse_result(await apply_experience_envelope(
        "process_agent_update", {"response_mode": mode},
        DispatchContext(original_name="sync_state"), raw,
    ))


@pytest.mark.asyncio
async def test_accepted_check_in_through_the_alias_step(_no_later_notices):
    arguments = {"response_mode": "receipt"}
    formatted = format_response(deepcopy(_source()), dict(arguments))
    raw = serialize_process_update_response(
        response_data=formatted, agent_uuid=_AGENT, arguments=arguments,
        fallback_result=_source(), state_persistence=StatePersistenceReceipt(41),
        checkpoint=checkpoint_response(_service_ctx("accepted")),
    )
    env = await _through_alias(raw)
    assert env["schema"] == RECEIPT_SCHEMA
    assert env["checkpoint"] == {"checkpoint_id": _CHECKPOINT, "seq": 7, "status": "accepted"}
    assert env["recorded"] == _RECEIPT_RECORDED
    assert "advice" not in env and "next_action" not in env
    assert _chars(env) < ROUTINE_RECEIPT_CHARS, (_chars(env), env)


@pytest.mark.asyncio
async def test_replay_receipt_flags_the_replay(_no_later_notices):
    raw = checkpoint_boundary_response(
        _service_ctx("replay"), code="CHECKPOINT_REPLAY",
        message="Returning the original checkpoint without repeating assessment.",
        replay=True,
    )
    env = await _through_alias(raw)
    assert env["schema"] == RECEIPT_SCHEMA
    assert env["checkpoint"] == {
        "checkpoint_id": _CHECKPOINT, "seq": 7, "status": "accepted",
        "idempotent_replay": True,
    }
    # A replay supplies no new assessment; its acknowledgement guidance stays.
    assert "no new assessment" in env["next_action"]
    for forbidden in (
        "action", "risk_score", "prediction_id", "verdict_caveat", "advice", "recorded",
    ):
        assert forbidden not in env


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["receipt", "compact", "full"])
@pytest.mark.parametrize("asynchronous", [True, False], ids=["async", "sync"])
async def test_sdk_returns_checkpoint_replay_without_a_verdict(
    _no_later_notices, mode, asynchronous
):
    from unitares_sdk import CheckinReplay
    from unitares_sdk.client import GovernanceClient
    from unitares_sdk.sync_client import SyncGovernanceClient

    raw = checkpoint_boundary_response(
        _service_ctx("replay"), code="CHECKPOINT_REPLAY",
        message="Returning the original checkpoint without repeating assessment.", replay=True,
    )
    envelope = await _through_alias(raw, mode)
    if asynchronous:
        client = GovernanceClient()
        client.call_tool = AsyncMock(return_value=envelope)
        result = await client.checkin("retry", response_mode=mode, idempotency_key="stable-key")
    else:
        client = SyncGovernanceClient(transport="rest")
        client.call_tool = lambda *args, **kwargs: envelope
        result = client.checkin("retry", response_mode=mode, idempotency_key="stable-key")

    assert isinstance(result, CheckinReplay)
    assert not hasattr(result, "verdict")
    assert result.checkpoint == envelope["checkpoint"]
    assert result.next_action == envelope["next_action"]


@pytest.mark.asyncio
async def test_unconfirmed_checkpoint_receipt_names_its_attempt(_no_later_notices):
    raw = checkpoint_boundary_response(
        _service_ctx("unconfirmed"), code="CHECKPOINT_UNCONFIRMED",
        message="Checkpoint acceptance could not be confirmed.",
    )
    env = await _through_alias(raw)
    assert env["checkpoint"] == {"status": "unconfirmed", "attempt_id": _ATTEMPT}
    assert env["error_code"] == "CHECKPOINT_UNCONFIRMED"
    # The lifecycle failure envelope needs error or message as its detail.
    assert env.get("error") or env.get("message")


def test_checkpoint_only_receipt_keeps_a_message_only_failure():
    from src.mcp_handlers.middleware.envelope_helpers import _checkpoint_only_envelope

    env = _checkpoint_only_envelope(
        "sync_state",
        {"success": False, "error_code": "CHECKPOINT_X", "message": "Could not confirm."},
        {"status": "unconfirmed", "attempt_id": _ATTEMPT},
        {"response_mode": "receipt"},
    )
    assert env["success"] is False
    assert env["message"] == "Could not confirm."


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["auto", "compact", "full"])
async def test_replay_in_other_modes_is_unchanged(_no_later_notices, mode):
    raw = checkpoint_boundary_response(
        _service_ctx("replay"), code="CHECKPOINT_REPLAY",
        message="Returning the original checkpoint without repeating assessment.",
        replay=True,
    )
    env = await _through_alias(raw, mode)
    assert "schema" not in env
    assert env["checkpoint"]["schema"] == "checkpoint.acceptance.v1"
    assert env["checkpoint"]["event_id"] == _CHECKPOINT


# --- caller model attribution -------------------------------------------------


def _observation(caller: str, *, exact: bool = True, source: str = "harness_reported") -> dict:
    model = build_runtime_provenance_from_values(
        model_identifier="test-model-v2", model_source=source, model_exact=exact,
        model_channel="host_hook_payload", harness_type="test-harness",
        harness_type_source="harness_reported",
    )
    return {
        "agent_uuid": caller,
        "model": model["model"],
        "harness": model["harness"],
        "observed_at": "2026-11-20T00:00:00+00:00",
        "record": {"kind": "audit_event", "id": "record-1"},
        "scope": "latest_recorded_observation",
    }


@pytest.fixture
def _caller(monkeypatch):
    observations._cache.clear()
    monkeypatch.setattr("src.mcp_handlers.context.get_session_proof_origin", lambda: "caller_asserted")
    monkeypatch.setattr("src.mcp_handlers.context.get_context_resolved_agent_id", lambda: _AGENT)
    yield _AGENT
    observations._cache.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exact", "source", "expected"),
    [
        (True, "harness_reported", {"id": "test-model-v2", "verification": "harness_reported"}),
        (False, "caller_declared", {"id": "test-model-v2", "verification": None, "exact": False}),
    ],
)
async def test_receipt_carries_compact_caller_model(_caller, monkeypatch, exact, source, expected):
    observation = _observation(_caller, exact=exact, source=source)
    expected = dict(expected)
    expected["verification"] = observation["model"]["verification"]
    monkeypatch.setattr(observations, "read_model_observation", AsyncMock(return_value=observation))
    receipt = _receipt(_with_receipts(_source()))

    result = await observations.attach_model_observation(
        [TextContent(type="text", text=json.dumps(receipt))]
    )
    enriched = json.loads(result[0].text)

    assert "caller_model_observation" not in enriched
    assert enriched["caller_model"] == expected
    if exact:
        assert "exact" not in enriched["caller_model"]
        assert _chars(enriched) < ROUTINE_RECEIPT_CHARS, (_chars(enriched), enriched)


@pytest.mark.asyncio
async def test_other_shapes_keep_the_full_caller_model_observation(_caller, monkeypatch):
    observation = _observation(_caller)
    monkeypatch.setattr(observations, "read_model_observation", AsyncMock(return_value=observation))
    compact = _envelope(_with_receipts(_source()), "compact")

    result = await observations.attach_model_observation(
        [TextContent(type="text", text=json.dumps(compact))]
    )
    enriched = json.loads(result[0].text)

    assert enriched["caller_model_observation"] == observation
    assert "caller_model" not in enriched


def _write_golden() -> None:  # pragma: no cover - fixture maintenance
    GOLDEN.parent.mkdir(parents=True, exist_ok=True)
    GOLDEN.write_text(json.dumps(_golden_digests(), indent=1, sort_keys=True) + "\n")


if __name__ == "__main__":  # pragma: no cover
    _write_golden()


# --- receipt is the sync_state default (#3435 step 3) -------------------------


from src.mcp_handlers.support.param_normalization import ALIAS_RESPONSE_MODE_KEY  # noqa: E402


async def _resolved(name: str, arguments: dict):
    from src.mcp_handlers.middleware.params_step import resolve_alias

    ctx = DispatchContext()
    resolved, out, out_ctx = await resolve_alias(name, dict(arguments), ctx)
    return resolved, out, out_ctx


@pytest.mark.asyncio
async def test_sync_state_defaults_to_the_receipt_without_disclosing_it():
    name, arguments, ctx = await _resolved("sync_state", {"complexity": 0.5})
    assert name == "process_agent_update"
    assert ctx.alias_response_mode == "receipt"
    # Handed to the handler only by validate_params, as trusted context.
    assert ALIAS_RESPONSE_MODE_KEY not in arguments
    assert "response_mode" not in arguments
    # The documented default is not a reinterpretation of caller input.
    assert ctx.normalized_parameters is None


@pytest.mark.asyncio
@pytest.mark.parametrize("name, arguments", [
    ("sync_state", {"response_mode": "compact"}),
    ("sync_state", {"response_mode": "auto"}),
    ("process_agent_update", {}),
])
async def test_a_chosen_mode_or_the_canonical_name_gets_no_alias_default(name, arguments):
    _, out, ctx = await _resolved(name, arguments)
    assert ctx.alias_response_mode is None
    assert ALIAS_RESPONSE_MODE_KEY not in await _validated(name, {"response_text": "x", **arguments})


def test_alias_default_selects_the_receipt():
    formatted = format_response(deepcopy(_source()), {ALIAS_RESPONSE_MODE_KEY: "receipt"})
    assert formatted["_mode"] == "receipt"
    env = build_experience_envelope(
        "sync_state", "process_agent_update", formatted, {ALIAS_RESPONSE_MODE_KEY: "receipt"}
    )
    assert env["schema"] == RECEIPT_SCHEMA
    assert "state_summary" not in env


def test_agent_preference_and_server_override_outrank_the_alias_default(monkeypatch):
    arguments = {ALIAS_RESPONSE_MODE_KEY: "receipt"}
    meta = SimpleNamespace(preferences={"verbosity": "compact"})
    assert format_response(deepcopy(_source()), dict(arguments), meta=meta)["_mode"] == "compact"

    monkeypatch.setenv("UNITARES_PROCESS_UPDATE_RESPONSE_MODE", "compact")
    assert format_response(deepcopy(_source()), dict(arguments))["_mode"] == "compact"


def test_checkpoint_only_reply_follows_the_alias_default(monkeypatch):
    from src.mcp_handlers.middleware.envelope_helpers import _receipt_requested

    monkeypatch.delenv("UNITARES_PROCESS_UPDATE_RESPONSE_MODE", raising=False)
    assert _receipt_requested({ALIAS_RESPONSE_MODE_KEY: "receipt"}, None)
    assert _receipt_requested({"response_mode": "auto", ALIAS_RESPONSE_MODE_KEY: "receipt"}, None)
    assert not _receipt_requested({ALIAS_RESPONSE_MODE_KEY: "receipt", "response_mode": "compact"}, None)
    assert not _receipt_requested({}, None)
    # A formatted payload with no resolved label is decided by the call alone.
    assert not _receipt_requested({ALIAS_RESPONSE_MODE_KEY: "receipt"}, {})


async def _validated(name: str, arguments: dict) -> dict:
    """Arguments as the handler receives them: alias, then schema validation."""
    from src.mcp_handlers.middleware.params_step import resolve_alias, validate_params

    ctx = DispatchContext()
    name, out, ctx = await resolve_alias(name, dict(arguments), ctx)
    result = await validate_params(name, out, ctx)
    assert isinstance(result, tuple), result
    return result[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("name, arguments, expected", [
    ("sync_state", {}, "receipt"),
    ("sync_state", {"response_mode": "auto"}, "compact"),
    ("sync_state", {"response_mode": "compact"}, "compact"),
    ("sync_state", {"lite": True}, "compact"),
    ("process_agent_update", {}, "compact"),
])
async def test_the_validated_default_reaches_the_formatter(name, arguments, expected):
    """Validation fills an omitted response_mode with 'auto'; that schema
    default must not read as the caller choosing auto."""
    validated = await _validated(name, {"response_text": "x", "complexity": 0.5, **arguments})
    assert format_response(deepcopy(_source()), validated)["_mode"] == expected


@pytest.mark.parametrize("chosen", ["compact", "mirror", "standard", "minimal", "full"])
@pytest.mark.parametrize("source_of_choice", ["preference", "server"])
def test_a_preferred_mode_survives_the_envelope(monkeypatch, chosen, source_of_choice):
    """The formatter's resolved mode is authoritative: the alias default must
    not re-project a preferred or server-chosen shape into a receipt."""
    arguments = {"response_mode": "auto", ALIAS_RESPONSE_MODE_KEY: "receipt"}
    meta = None
    if source_of_choice == "preference":
        meta = SimpleNamespace(preferences={"verbosity": chosen})
    else:
        monkeypatch.setenv("UNITARES_PROCESS_UPDATE_RESPONSE_MODE", chosen)
    formatted = format_response(deepcopy(_source()), dict(arguments), meta=meta)
    env = build_experience_envelope(
        "sync_state", "process_agent_update", formatted, dict(arguments)
    )
    assert env.get("schema") != RECEIPT_SCHEMA, (chosen, sorted(env))


def test_checkpoint_only_reply_keeps_the_server_override(monkeypatch):
    """A retry must not change shape: the server override outranks the alias
    default on a reply the formatter never saw, as it does in the formatter."""
    from src.mcp_handlers.middleware.envelope_helpers import _receipt_requested

    monkeypatch.setenv("UNITARES_PROCESS_UPDATE_RESPONSE_MODE", "compact")
    assert not _receipt_requested({"response_mode": "auto", ALIAS_RESPONSE_MODE_KEY: "receipt"}, None)
    assert _receipt_requested({"response_mode": "receipt"}, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["sync_state", "process_agent_update"])
async def test_a_caller_cannot_supply_the_alias_default(name):
    """The key is trusted context: a caller-supplied copy is stripped, so it
    cannot turn an explicit 'auto' into the receipt."""
    from src.mcp_handlers.middleware.params_step import remove_reserved_dispatch_keys

    arguments = {"response_text": "x", "response_mode": "auto", ALIAS_RESPONSE_MODE_KEY: "receipt"}
    remove_reserved_dispatch_keys(arguments)
    validated = await _validated(name, arguments)
    assert ALIAS_RESPONSE_MODE_KEY not in validated
    assert format_response(deepcopy(_source()), validated)["_mode"] == "compact"


@pytest.mark.asyncio
async def test_the_alias_default_does_not_count_against_the_extras_limit():
    from src.mcp_handlers.schemas.core import EXTRA_PASSTHROUGH_MAX_KEYS

    extras = {f"x_{i}": i for i in range(EXTRA_PASSTHROUGH_MAX_KEYS)}
    validated = await _validated("sync_state", {"response_text": "x", **extras})
    assert validated[ALIAS_RESPONSE_MODE_KEY] == "receipt"


def test_sync_state_advertises_the_receipt_default():
    from src.alias_schema import apply_alias_schema_property_overrides

    schema = {"properties": {"response_mode": {"type": "string", "default": "auto"}}}
    apply_alias_schema_property_overrides("sync_state", schema)
    assert schema["properties"]["response_mode"]["default"] == "receipt"


@pytest.mark.parametrize("source_of_choice", ["preference", "server"])
def test_a_preferred_full_reports_full_as_the_mode_in_effect(monkeypatch, source_of_choice):
    """A preferred or server-chosen full keeps no _mode label; the size hint
    and response_options must still name full, not the schema default auto."""
    from src.mcp_handlers.middleware.envelope_helpers import (
        _attach_response_size,
        _mode_in_effect,
        _response_options,
    )

    arguments = {"response_mode": "auto", ALIAS_RESPONSE_MODE_KEY: "receipt"}
    meta = None
    if source_of_choice == "preference":
        meta = SimpleNamespace(preferences={"verbosity": "full"})
    else:
        monkeypatch.setenv("UNITARES_PROCESS_UPDATE_RESPONSE_MODE", "full")
    formatted = format_response(deepcopy(_source()), dict(arguments), meta=meta)
    assert "_mode" not in formatted
    assert _mode_in_effect("sync_state", dict(arguments), formatted) == "full"
    assert _response_options("sync_state", formatted, dict(arguments))["current"] == "full"
    big = {"success": True, "tool": "sync_state", "warnings": ["x" * 5_000]}
    _attach_response_size(big, "sync_state", dict(arguments), formatted)
    assert "compact" in big["_response_size"]["reduce_with"]


def test_checkpoint_only_reply_keeps_a_server_full_override(monkeypatch):
    """Checkpoint-only replies follow call > server override > alias default
    for the full payload as well as for the receipt."""
    from src.mcp_handlers.middleware.envelope_helpers import _checkpoint_only_envelope

    monkeypatch.setenv("UNITARES_PROCESS_UPDATE_RESPONSE_MODE", "full")
    receipt = {"checkpoint_id": _CHECKPOINT, "seq": 1, "status": "accepted",
               "idempotent_replay": True}
    arguments = {"response_mode": "auto", ALIAS_RESPONSE_MODE_KEY: "receipt"}
    env = _checkpoint_only_envelope("sync_state", {"success": True}, dict(receipt), arguments)
    assert "raw_governance" in env
    env = _checkpoint_only_envelope(
        "sync_state", {"success": True}, dict(receipt), {"response_mode": "compact"}
    )
    assert "raw_governance" not in env
