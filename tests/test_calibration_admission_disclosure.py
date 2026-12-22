"""record_result says what calibration did with the outcome.

Before this, the reply carried ``calibration_excluded`` and nothing else about
admission. Exclusion is one of three reasons a row does not train calibration:
a row with no confidence, or one graded below the tool_observed floor, read
``calibration_excluded: false`` and looked counted. Dogfood 2026-12-05: a
claim_only outcome (weight 0.10) answered "Outcome recorded - continue".

One rule, ``calibration_admission``, now decides admission on both paths (the
unbound recorder and the bound outbox), and the reply reports its result.
"""
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.calibration_delivery import (
    NOT_ADMITTED_BELOW_FLOOR,
    NOT_ADMITTED_EXCLUDED,
    NOT_ADMITTED_NO_CONFIDENCE,
    NOT_ADMITTED_NOT_QUEUED,
    calibration_admission_refusals as calibration_admission,
    enqueue_delivery,
)
from src.outcomes import record_outcome


# --- the rule ---------------------------------------------------------------

def test_admitted_row_has_no_refusals():
    detail = {"reported_confidence": 0.8, "evidence_weight": 0.65}
    assert calibration_admission(detail) == []


def test_every_failing_condition_is_listed_in_order():
    detail = {"calibration_excluded": True, "evidence_weight": 0.10}
    assert calibration_admission(detail) == [
        NOT_ADMITTED_NO_CONFIDENCE,
        NOT_ADMITTED_EXCLUDED,
        NOT_ADMITTED_BELOW_FLOOR,
    ]


def test_a_nan_weight_is_refused():
    """The bound gate's "< floor" admitted NaN; the unbound gate's ">= floor"
    refused it. The shared rule refuses it on both paths."""
    detail = {"reported_confidence": 0.8, "evidence_weight": float("nan")}
    assert calibration_admission(detail) == [NOT_ADMITTED_BELOW_FLOOR]


def test_claim_only_row_is_refused_for_weight_not_exclusion():
    detail = {
        "reported_confidence": 0.62,
        "evidence_weight": 0.10,
        "calibration_excluded": False,
    }
    assert calibration_admission(detail) == [NOT_ADMITTED_BELOW_FLOOR]


# --- the bound outbox -------------------------------------------------------

def _claim(detail):
    return {
        "canonical_detail": detail,
        "canonical_outcome_id": "00000000-0000-0000-0000-000000000001",
        "canonical_outcome_ts": datetime(2026, 12, 6, tzinfo=timezone.utc),
        "canonical_outcome_score": 1.0,
        "canonical_is_bad": False,
        "canonical_outcome_type": "test_passed",
    }


@pytest.mark.asyncio
async def test_enqueue_delivery_reports_a_refusal_and_writes_nothing():
    conn = MagicMock()
    conn.execute = AsyncMock()
    queued = await enqueue_delivery(
        conn,
        claim=_claim({"reported_confidence": 0.62, "evidence_weight": 0.10}),
        agent_id="agent-1",
        prediction_id="pred-1",
    )
    assert queued is False
    conn.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_enqueue_delivery_reports_the_row_it_wrote():
    conn = MagicMock()
    conn.execute = AsyncMock()
    queued = await enqueue_delivery(
        conn,
        claim=_claim({"reported_confidence": 0.8, "evidence_weight": 0.65}),
        agent_id="agent-1",
        prediction_id="pred-1",
    )
    assert queued is True
    conn.execute.assert_awaited_once()


# --- record_outcome replies -------------------------------------------------

def _mock_db(*, queued=None):
    db = MagicMock()
    db.get_latest_eisv_by_agent_id = AsyncMock(return_value=None)
    db.get_latest_confidence_before = AsyncMock(return_value=None)
    db.record_outcome_event = AsyncMock(return_value="outcome-id")

    async def record_bound(**kwargs):
        result = {
            "status": "created",
            "outcome_id": "outcome-id",
            "outcome_type": kwargs["outcome_type"],
            "outcome_score": kwargs["outcome_score"],
            "is_bad": kwargs["is_bad"],
            "detail": kwargs["detail"],
            "eisv_snapshot": kwargs["eisv_snapshot"],
        }
        if queued is not None:
            result["calibration_queued"] = queued
        return result

    db.record_bound_outcome_event = AsyncMock(side_effect=record_bound)
    return db


#: An admitted row needs vouched provenance: the public path caps a caller's
#: own detail below the calibration floor (tests/test_self_attested_ceiling.py),
#: so the "admitted" cases below arrive the way the harness route sends them.
VOUCHED = {"verification_source": "external_signal", "_trusted_ingestion": True}
ADMITTED_DETAIL = {"kind": "test", "tool": "pytest", "exit_code": 0}


async def _record(args_extra, *, db=None, checker=None, tracker=None):
    db = db or _mock_db()
    checker = checker or MagicMock()
    tracker = tracker or MagicMock()
    args = {
        "agent_id": "agent-1",
        "outcome_type": "task_completed",
        "outcome_score": 1.0,
        "is_bad": False,
        **args_extra,
    }
    with (
        patch("src.db.get_db", return_value=db),
        patch("src.calibration.calibration_checker", checker),
        patch("src.sequential_calibration.sequential_calibration_tracker", tracker),
    ):
        return await record_outcome(args), checker


@pytest.mark.asyncio
async def test_claim_only_outcome_is_reported_not_admitted():
    """The dogfood case: confidence stated, nothing excluded, no evidence."""
    response, checker = await _record({
        "confidence": 0.62,
        "detail": {"summary": "fixed it"},
    })
    assert response["calibration_excluded"] is False
    assert response["calibration_admission"] == "not_admitted"
    assert response["calibration_admission_reasons"] == [NOT_ADMITTED_BELOW_FLOOR]
    checker.record_prediction.assert_not_called()


@pytest.mark.asyncio
async def test_admitted_unbound_outcome_is_reported_recorded():
    response, checker = await _record({
        "confidence": 0.8,
        "outcome_type": "test_passed",
        "detail": ADMITTED_DETAIL,
        **VOUCHED,
    })
    assert response["calibration_admission"] == "recorded"
    assert response["calibration_admission_reasons"] == []
    checker.record_prediction.assert_called_once()


@pytest.mark.asyncio
async def test_a_write_that_raises_after_another_succeeded_is_failed_not_unchanged():
    """record_prediction succeeds, the tactical write raises: calibration did
    change in part, so the state is "failed" (did not complete), never a claim
    that nothing changed."""
    checker = MagicMock()
    checker.record_tactical_decision.side_effect = RuntimeError("tactical sink down")
    response, _ = await _record(
        {
            "confidence": 0.8,
            "outcome_type": "test_passed",
            "detail": ADMITTED_DETAIL,
            **VOUCHED,
        },
        checker=checker,
    )
    checker.record_prediction.assert_called_once()
    assert response["calibration_admission"] == "failed"
    env = _envelope({
        "calibration_excluded": False,
        "calibration_admission": response["calibration_admission"],
        "calibration_admission_reasons": response["calibration_admission_reasons"],
    })
    assert "did not complete" in env["next_action"]
    assert "did not change" not in env["next_action"]


@pytest.mark.asyncio
async def test_a_raising_calibration_write_is_reported_failed():
    checker = MagicMock()
    checker.record_prediction.side_effect = RuntimeError("sink unavailable")
    response, _ = await _record(
        {
            "confidence": 0.8,
            "outcome_type": "test_passed",
            "detail": ADMITTED_DETAIL,
            **VOUCHED,
        },
        checker=checker,
    )
    assert response["calibration_admission"] == "failed"


@pytest.mark.asyncio
async def test_a_raising_sequential_calibration_write_is_reported_failed():
    """A hard-exogenous outcome with a confidence also feeds the sequential
    tracker. The checker writes succeed, the tracker raises: the write did not
    complete, so the state is "failed", not "recorded"."""
    tracker = MagicMock()
    tracker.record_exogenous_tactical_outcome.side_effect = RuntimeError(
        "sequential sink down"
    )
    response, checker = await _record(
        {
            "confidence": 0.8,
            "outcome_type": "test_passed",
            "detail": ADMITTED_DETAIL,
            **VOUCHED,
        },
        tracker=tracker,
    )
    checker.record_prediction.assert_called_once()
    checker.record_tactical_decision.assert_called_once()
    tracker.record_exogenous_tactical_outcome.assert_called_once()
    assert response["calibration_admission"] == "failed"


def _bound_monitor(confidence=0.83):
    from src.monitor_prediction import register_tactical_prediction

    monitor = MagicMock()
    monitor._open_predictions = {}
    monitor._prediction_ttl_seconds = 3600.0
    monitor._prev_confidence = None
    monitor._behavioral_state = None
    monitor.get_primary_eisv.return_value = (0.71, 0.78, 0.16, -0.02)
    prediction_id = register_tactical_prediction(
        monitor._open_predictions, confidence=confidence, decision_action="proceed",
    )
    return monitor, prediction_id


async def _record_bound(db, detail, **extra):
    monitor, prediction_id = _bound_monitor()
    server = MagicMock()
    server.monitors = {"agent-1": monitor}
    args = {
        "agent_id": "agent-1",
        "outcome_type": "test_passed",
        "prediction_id": prediction_id,
        "detail": detail,
        **extra,
    }
    with (
        patch("src.db.get_db", return_value=db),
        patch("src.outcomes._get_monitor_runtime", return_value=server),
        patch(
            "src.mcp_handlers.context.get_context_client_session_id",
            return_value=None,
        ),
    ):
        return await record_outcome(args)


@pytest.mark.asyncio
async def test_bound_outcome_reports_the_outbox_answer_not_a_rederivation():
    """The detail clears the rule, but the store reports it queued nothing:
    the reply follows the store and names that, rather than an empty list."""
    db = _mock_db(queued=False)
    response = await _record_bound(db, ADMITTED_DETAIL, **VOUCHED)
    assert response["calibration_admission"] == "not_admitted"
    assert response["calibration_admission_reasons"] == [NOT_ADMITTED_NOT_QUEUED]


@pytest.mark.asyncio
async def test_a_queued_outcome_carries_no_refusal_reasons():
    """If the store says queued, the reply says queued with no reasons, even
    if the rule would list some: state and reasons never contradict."""
    db = _mock_db(queued=True)
    response = await _record_bound(db, {"summary": "fixed it"})
    assert response["calibration_admission"] == "queued"
    assert response["calibration_admission_reasons"] == []


@pytest.mark.asyncio
async def test_bound_outcome_queued_by_the_outbox_is_reported_queued():
    db = _mock_db(queued=True)
    response = await _record_bound(db, ADMITTED_DETAIL, **VOUCHED)
    assert response["calibration_admission"] == "queued"
    assert response["calibration_admission_reasons"] == []


@pytest.mark.asyncio
async def test_bound_claim_only_outcome_is_reported_not_admitted():
    """The dogfood case on the bound path: a graded check-in, no evidence."""
    db = _mock_db(queued=False)
    response = await _record_bound(db, {"summary": "fixed it"})
    assert response["calibration_excluded"] is False
    assert response["calibration_admission"] == "not_admitted"
    assert NOT_ADMITTED_BELOW_FLOOR in response["calibration_admission_reasons"]


def _replaying_db(*, queued=None):
    db = _mock_db()

    async def replay(**kwargs):
        result = {
            "status": "existing",
            "outcome_id": "outcome-id",
            "outcome_type": kwargs["outcome_type"],
            "outcome_score": kwargs["outcome_score"],
            "is_bad": kwargs["is_bad"],
            "detail": kwargs["detail"],
            "eisv_snapshot": kwargs["eisv_snapshot"],
        }
        if queued is not None:
            result["calibration_queued"] = queued
        return result

    db.record_bound_outcome_event = AsyncMock(side_effect=replay)
    return db


@pytest.mark.asyncio
async def test_bound_replay_reports_the_outbox_state_the_store_read():
    """The store reads whether the first write left a delivery row; a replay
    reports that, so a later rule change cannot rewrite history."""
    response = await _record_bound(
        _replaying_db(queued=False), {"kind": "test", "tool": "pytest", "exit_code": 0},
    )
    assert response["idempotent_replay"] is True
    assert response["calibration_admission"] == "not_admitted"
    assert response["calibration_admission_reasons"] == [NOT_ADMITTED_NOT_QUEUED]


@pytest.mark.asyncio
async def test_a_replay_attributes_no_reason_today_s_rule_would_give():
    """Nothing was queued on the first write; today's rule refuses the detail
    for weight. The replay says not_queued and does not claim that was why."""
    response = await _record_bound(_replaying_db(queued=False), {"summary": "fixed it"})
    assert response["calibration_admission"] == "not_admitted"
    assert response["calibration_admission_reasons"] == [NOT_ADMITTED_NOT_QUEUED]


@pytest.mark.asyncio
async def test_bound_replay_falls_back_to_the_rule_when_the_store_does_not_say():
    """A store that does not report calibration_queued: the same rule over
    the same stored detail."""
    db = _mock_db()

    async def replay(**kwargs):
        return {
            "status": "existing",
            "outcome_id": "outcome-id",
            "outcome_type": kwargs["outcome_type"],
            "outcome_score": kwargs["outcome_score"],
            "is_bad": kwargs["is_bad"],
            "detail": kwargs["detail"],
            "eisv_snapshot": kwargs["eisv_snapshot"],
        }

    db.record_bound_outcome_event = AsyncMock(side_effect=replay)
    response = await _record_bound(db, ADMITTED_DETAIL, **VOUCHED)
    assert response["idempotent_replay"] is True
    assert response["calibration_admission"] == "queued"


# --- the envelope -----------------------------------------------------------

def _envelope(raw):
    from src.mcp_handlers.middleware.envelope_step import build_experience_envelope

    payload = {"success": True, "outcome_id": "o-1", "outcome_type": "task_completed",
               "raw_governance": raw}
    return build_experience_envelope("record_result", "outcome_event", payload)


def test_envelope_says_a_claim_only_outcome_was_not_admitted():
    env = _envelope({
        "prediction_binding": "registry",
        "prediction_source": "registry",
        "calibration_excluded": False,
        "calibration_admission": "not_admitted",
        "calibration_admission_reasons": [NOT_ADMITTED_BELOW_FLOOR],
    })
    assert env["state_summary"]["calibration_admission"] == "not_admitted"
    assert env["state_summary"]["calibration_admission_reasons"] == [
        NOT_ADMITTED_BELOW_FLOOR
    ]
    assert env["next_action"].startswith(
        "Outcome recorded, but not admitted to calibration (below_evidence_floor)"
    )
    assert "continue" not in env["next_action"]


def test_envelope_names_the_fix_for_a_missing_confidence():
    env = _envelope({
        "calibration_excluded": False,
        "calibration_admission": "not_admitted",
        "calibration_admission_reasons": [NOT_ADMITTED_NO_CONFIDENCE],
    })
    assert "prediction_id" in env["next_action"]


def test_envelope_keeps_the_exclusion_message_for_an_excluded_row():
    env = _envelope({
        "prediction_binding": "prev_confidence_fallback",
        "prediction_source": "prev_confidence_fallback",
        "calibration_excluded": True,
        "calibration_admission": "not_admitted",
        "calibration_admission_reasons": [NOT_ADMITTED_EXCLUDED],
    })
    assert "stamped calibration_excluded" in env["next_action"]


@pytest.mark.parametrize("state, phrase", [
    ("queued", "queued for calibration"),
    ("recorded", "applied to calibration"),
    ("failed", "calibration write did not complete"),
])
def test_envelope_reports_each_admission_state(state, phrase):
    env = _envelope({
        "calibration_excluded": False,
        "calibration_admission": state,
        "calibration_admission_reasons": [],
    })
    assert env["state_summary"]["calibration_admission"] == state
    assert "calibration_admission_reasons" not in env["state_summary"]
    assert phrase in env["next_action"]


def test_envelope_without_admission_keeps_the_previous_reply():
    """A payload from a producer that does not report admission reads as
    before; nothing is inferred."""
    env = _envelope({
        "prediction_binding": "registry",
        "prediction_source": "registry",
        "calibration_excluded": False,
    })
    assert "calibration_admission" not in env["state_summary"]
    assert env["next_action"].startswith("Outcome recorded - continue")


def test_envelope_keeps_other_reasons_beside_the_exclusion_message():
    env = _envelope({
        "prediction_binding": "prev_confidence_fallback",
        "calibration_excluded": True,
        "calibration_admission": "not_admitted",
        "calibration_admission_reasons": [NOT_ADMITTED_EXCLUDED, NOT_ADMITTED_BELOW_FLOOR],
    })
    assert "stamped calibration_excluded" in env["next_action"]
    assert "Also not admitted: below_evidence_floor." in env["next_action"]


def test_envelope_offers_both_ways_to_supply_a_confidence():
    env = _envelope({
        "calibration_excluded": False,
        "calibration_admission": "not_admitted",
        "calibration_admission_reasons": [NOT_ADMITTED_NO_CONFIDENCE, NOT_ADMITTED_BELOW_FLOOR],
    })
    assert "state a confidence" in env["next_action"]
    assert "prediction_id" in env["next_action"]
    assert "(no_confidence, below_evidence_floor)" in env["next_action"]


def test_a_queued_reply_is_not_overridden_by_an_exclusion_flag():
    env = _envelope({
        "prediction_binding": "registry",
        "calibration_excluded": True,
        "calibration_admission": "queued",
        "calibration_admission_reasons": [],
    })
    assert "queued for calibration" in env["next_action"]
    assert "stamped calibration_excluded" not in env["next_action"]


def test_the_exclusion_message_does_not_echo_the_not_queued_placeholder():
    env = _envelope({
        "prediction_binding": "registry",
        "calibration_excluded": True,
        "calibration_admission": "not_admitted",
        "calibration_admission_reasons": [NOT_ADMITTED_NOT_QUEUED],
    })
    assert "stamped calibration_excluded" in env["next_action"]
    assert "Also not admitted" not in env["next_action"]
