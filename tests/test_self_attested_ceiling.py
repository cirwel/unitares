"""A caller's own description of its work never reaches calibration.

Every TOOL_OBSERVED trigger the public path can see is caller-written: a
``source`` string, ``kind`` plus ``exit_code``, ``tool`` plus a return code, a
``tool_results`` / ``captured_output`` payload, and the free-text substrate and
external markers that the cap folds down. While the public cap sat at
TOOL_OBSERVED (0.65, the calibration admission weight), each of these admitted
a self-report to calibration. These tests drive ``outcomes.record_outcome``
exactly as the public ``outcome_event`` / ``record_result`` handler does (no
``_trusted_ingestion``) and pin that none of them trains.
"""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.outcome_corroboration import (
    GRADE_WEIGHTS,
    SELF_ATTESTED_CEILING,
    SELF_REPORT_WITH_REFS,
    TOOL_OBSERVED,
    assess_outcome_corroboration,
)
from src.outcomes import _MIN_TACTICAL_EVIDENCE_WEIGHT


CALLER_WRITTEN_SHAPES = {
    "trusted_tool_source_string": {"source": "tool_result", "summary": "done"},
    "kind_with_exit_code": {"kind": "test", "exit_code": 0, "summary": "1 passed"},
    "tool_with_returncode": {"tool": "pytest", "returncode": 0},
    "captured_output": {"captured_output": "1 passed in 0.01s"},
    "tool_results_payload": {"tool_results": [{"tool": "pytest", "exit_code": 0}]},
    "claimed_substrate_marker": {"source": "sensor_sync", "substrate_verified": True},
    "claimed_ci_verification": {
        "evidence": [{"source": "ci", "ci_verified": True, "pr": 42}],
    },
}


def test_self_attested_ceiling_is_below_the_admission_weight():
    assert GRADE_WEIGHTS[SELF_ATTESTED_CEILING] < _MIN_TACTICAL_EVIDENCE_WEIGHT
    assert _MIN_TACTICAL_EVIDENCE_WEIGHT == GRADE_WEIGHTS[TOOL_OBSERVED]


@pytest.mark.parametrize("name", sorted(CALLER_WRITTEN_SHAPES))
def test_each_shape_did_reach_the_gate_under_the_old_cap(name):
    """Documents the hole: with the old public cap the row graded 0.65."""
    old = assess_outcome_corroboration(
        "task_completed",
        CALLER_WRITTEN_SHAPES[name],
        "agent_reported_tool_result",
        ceiling=TOOL_OBSERVED,
    )
    assert old.evidence_weight >= _MIN_TACTICAL_EVIDENCE_WEIGHT


async def _record_public(detail, outcome_type="test_passed"):
    from src.outcomes import record_outcome

    db = MagicMock()
    db.get_latest_eisv_by_agent_id = AsyncMock(return_value=None)
    db.get_latest_confidence_before = AsyncMock(return_value=None)
    db.record_outcome_event = AsyncMock(return_value="outcome-id")
    checker = MagicMock()
    with patch("src.db.get_db", return_value=db), \
         patch("src.calibration.calibration_checker", checker):
        payload = await record_outcome({
            "agent_id": "agent-1",
            "outcome_type": outcome_type,
            "confidence": 0.8,
            "detail": dict(detail),
            "verification_source": "agent_reported_tool_result",
        })
    return payload, db.record_outcome_event.await_args.kwargs["detail"], checker


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(CALLER_WRITTEN_SHAPES))
async def test_public_path_never_admits_a_described_tool_result(name):
    payload, persisted, checker = await _record_public(CALLER_WRITTEN_SHAPES[name])

    assert persisted["evidence_weight"] <= GRADE_WEIGHTS[SELF_ATTESTED_CEILING]
    assert persisted["evidence_weight"] < _MIN_TACTICAL_EVIDENCE_WEIGHT
    assert persisted["corroboration_grade"] in {"claim_only", SELF_REPORT_WITH_REFS}
    assert persisted["hard_exogenous"] is False
    assert persisted["eprocess_eligible"] is False
    assert payload["evidence_weight"] == persisted["evidence_weight"]
    assert payload["calibration_admission"] == "not_admitted"
    checker.record_prediction.assert_not_called()
    checker.record_tactical_decision.assert_not_called()


@pytest.mark.asyncio
async def test_capped_row_says_why_it_was_capped():
    _, persisted, _ = await _record_public({"kind": "test", "exit_code": 0})
    assert any(
        "capped at self_report_with_refs" in r
        for r in persisted["corroboration_reasons"]
    )
    # Capping down never asserts a verification the cap took away.
    assert "test" not in persisted["verified_fields"]


@pytest.mark.asyncio
async def test_record_outcome_leaves_the_callers_trust_key_alone():
    """A vouched caller that retries with the same dict stays vouched."""
    from src.outcomes import record_outcome

    db = MagicMock()
    db.get_latest_eisv_by_agent_id = AsyncMock(return_value=None)
    db.get_latest_confidence_before = AsyncMock(return_value=None)
    db.record_outcome_event = AsyncMock(return_value="outcome-id")
    args = {
        "agent_id": "agent-1",
        "outcome_type": "test_passed",
        "confidence": 0.8,
        "verification_source": "external_signal",
        "_trusted_ingestion": True,
        "detail": {"kind": "test", "tool": "pytest", "exit_code": 0},
    }
    with patch("src.db.get_db", return_value=db), \
         patch("src.calibration.calibration_checker", MagicMock()):
        first = await record_outcome(args)
        second = await record_outcome(args)

    assert args["_trusted_ingestion"] is True
    assert first["evidence_weight"] == second["evidence_weight"] == 1.0
