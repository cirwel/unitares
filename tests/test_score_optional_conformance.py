"""Score-optional decoupling conformance tests for UNITARES Core + Python SDK.

Verifies the server-side prerequisites for making check-in scoring opt-in:
1. Explicit score-optional envelope contract across ``sync_state`` modes
   (``assessor: "none"``, accepted ``idempotent_replay``, and post-acceptance
   errors) without fabricating neutral scores or ``proceed`` verdicts.
2. Live parity between Core's ``build_experience_envelope`` and ``unitares-sdk``'s
   check-in parser (``CheckinRecorded`` / ``CheckinReplay``).
3. Core coordination workflows (``sync_state``, ``file_claim``, ``consult``,
   ``record_result``, ``request_review`` / ``dialectic``) remain operational when
   ``UNITARES_CHECKIN_ASSESSOR=none`` or after a check-in follow-up error.
4. Worst-case EISV scores under default ``UNITARES_POLICY_ACTUATION=observe``
   never actuate lifecycle pauses or alter permissions, routing, or tool access.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from src.agent_loop_detection import apply_policy_actuation_posture
from src.mcp_handlers.middleware.envelope_helpers import CHECKPOINT_SCHEMA
from src.mcp_handlers.middleware.envelope_step import build_experience_envelope
from src.services.tool_dispatch_service import _assessor_disabled_refusal
from tests.helpers.checkpoint_backend import durable_checkpoint_backend  # noqa: F401
from tests.test_checkin_assessor import _assert_no_assessment

SDK_SRC = Path(__file__).resolve().parents[1] / "agents" / "sdk" / "src"
if str(SDK_SRC) not in sys.path:
    sys.path.insert(0, str(SDK_SRC))


@pytest.fixture
def no_assessor(monkeypatch):
    monkeypatch.setenv("UNITARES_CHECKIN_ASSESSOR", "none")
    monkeypatch.setenv("UNITARES_POLICY_ACTUATION", "observe")


def _checkpoint(*, replay: bool = False, assessor: str = "none", status: str = "not_requested") -> dict:
    cp_id = "11111111-1111-4111-8111-111111111111"
    return {
        "schema": CHECKPOINT_SCHEMA,
        "status": "accepted",
        "acceptance_retry_idempotent": True,
        "checkpoint_id": cp_id,
        "event_id": cp_id,
        "identity_id": 42,
        "seq": 1,
        "recorded_at": "2026-12-28T15:00:00+00:00",
        "accepted_attempt_id": "44444444-4444-4444-8444-444444444444",
        "prev_checkpoint_id": None,
        "idempotent_replay": replay,
        "assessment": {
            "assessor": assessor,
            "status": status,
            "automatic_replay": False,
        },
    }


# ---------------------------------------------------------------------------
# 1. Explicit score-optional envelope contract + SDK parser parity
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["receipt", "minimal", "compact", "full"])
def test_no_assessor_envelopes_emit_explicit_contract_and_sdk_never_fabricates_proceed(mode: str):
    from unitares_sdk._checkin_fields import parse_checkin_result
    from unitares_sdk.models import CheckinRecorded

    payload = {
        "success": True,
        "assessor": "none",
        "checkpoint": _checkpoint(replay=False, assessor="none", status="not_requested"),
        "_mode": mode,
    }
    envelope = build_experience_envelope("sync_state", "process_agent_update", payload, {"response_mode": mode})

    assert envelope["success"] is True
    assert envelope["assessor"] == "none"
    assert envelope["checkpoint"]["status"] == "accepted"
    _assert_no_assessment(envelope)

    parsed = parse_checkin_result(envelope)
    assert isinstance(parsed, CheckinRecorded)
    assert parsed.assessor == "none"
    assert not hasattr(parsed, "verdict")


@pytest.mark.parametrize("mode", ["receipt", "minimal", "full"])
def test_idempotent_replay_envelopes_parse_as_replay_without_fabricating_proceed(mode: str):
    from unitares_sdk._checkin_fields import parse_checkin_result
    from unitares_sdk.models import CheckinReplay

    payload = {
        "success": True,
        "assessment_repeated": False,
        "checkpoint": _checkpoint(replay=True, assessor="eisv", status="not_repeated"),
        "_mode": mode,
    }
    envelope = build_experience_envelope("sync_state", "process_agent_update", payload, {"response_mode": mode})

    assert envelope["success"] is True
    assert envelope["checkpoint"]["status"] == "accepted"
    assert envelope["checkpoint"]["idempotent_replay"] is True
    _assert_no_assessment(envelope)

    parsed = parse_checkin_result(envelope)
    assert isinstance(parsed, CheckinReplay)
    assert not hasattr(parsed, "verdict")


def test_followup_error_envelope_preserves_checkpoint_receipt_and_marks_failure():
    payload = {
        "success": False,
        "assessor": "none",
        "error": "Follow-up accounting failed after checkpoint acceptance.",
        "error_code": "CHECKPOINT_FOLLOWUP_FAILED",
        "checkpoint": _checkpoint(replay=False, assessor="none", status="not_requested"),
        "_mode": "receipt",
    }
    envelope = build_experience_envelope(
        "sync_state", "process_agent_update", payload, {"response_mode": "receipt"}
    )

    assert envelope["success"] is False
    assert envelope["assessor"] == "none"
    assert envelope["error_code"] == "CHECKPOINT_FOLLOWUP_FAILED"
    assert envelope["checkpoint"]["status"] == "accepted"
    _assert_no_assessment(envelope)


# ---------------------------------------------------------------------------
# 2. Core coordination workflows stay operational without an assessor or on error
# ---------------------------------------------------------------------------


@pytest.mark.legacy_identity_defaults
@pytest.mark.asyncio
async def test_core_workflows_stay_operational_without_assessor(
    no_assessor,
    durable_checkpoint_backend,
    monkeypatch,
    tmp_path: Path,
):
    """sync_state, file_claim, consult, record_result, and request_review all operate with assessor=none."""
    from src import inference_config
    from src.mcp_handlers import dispatch_tool
    from src.mcp_handlers.shared import lazy_mcp_server
    from src.mcp_handlers.support import consultation as co
    from src.mcp_handlers.support.inference_outcome import InferenceOutcome

    monitors_before = set(lazy_mcp_server.monitors)

    # 1. sync_state records a checkpoint and mints a neutral prediction_id.
    sync_data = json.loads(
        (
            await dispatch_tool(
                "sync_state",
                {"response_text": "checkpoint without assessor", "confidence": 0.75},
            )
        )[0].text
    )
    assert sync_data["success"] is True
    assert sync_data["assessor"] == "none"
    assert sync_data["checkpoint"]["status"] == "accepted"
    prediction_id = sync_data["prediction_id"]
    assert isinstance(prediction_id, str)
    _assert_no_assessment(sync_data)

    # 2. record_result grades that prediction without creating any monitor.
    async def _record_bound(**kwargs):
        return {
            "status": "created",
            "outcome_id": "out-score-opt-1",
            "outcome_type": kwargs["outcome_type"],
            "outcome_score": kwargs["outcome_score"],
            "is_bad": kwargs["is_bad"],
            "detail": kwargs["detail"],
            "eisv_snapshot": kwargs.get("eisv_snapshot"),
        }

    durable_checkpoint_backend.record_bound_outcome_event = AsyncMock(side_effect=_record_bound)
    outcome_data = json.loads(
        (
            await dispatch_tool(
                "record_result",
                {
                    "outcome_type": "task_completed",
                    "prediction_id": prediction_id,
                    "detail": {"summary": "tests passed"},
                },
            )
        )[0].text
    )
    assert outcome_data["success"] is True
    assert outcome_data.get("eisv_snapshot") is None

    # 3. consult remains advisory and operational without touching EISV.
    hosts_path = tmp_path / "hosts.json"
    hosts_path.write_text(
        json.dumps(
            {
                "version": 1,
                "jobs": {
                    "consult.standard": {"prefer": ["ollama:local"]},
                    "consult.thorough": {"prefer": ["ollama:local"]},
                },
            }
        ),
        encoding="utf-8",
    )
    hosts_path.chmod(0o600)
    monkeypatch.setenv(inference_config.HOSTS_FILE_ENV, str(hosts_path))
    inference_config._cache.update(key=None, result=None)
    monkeypatch.setattr(co, "get_context_resolved_agent_id", lambda: "test-resolved-caller")
    monkeypatch.setattr(
        co,
        "run_model_inference",
        AsyncMock(
            return_value=InferenceOutcome(
                response="Check edge cases.",
                routed_via="ollama",
                task_type="reasoning",
                model_used="local-model",
                models_used=("local-model",),
                tokens_used=12,
                energy_cost=0.0,
                message="done",
                inference={
                    "schema": "unitares.inference_result.v0",
                    "host_id": "ollama:local",
                    "provider_kind": "ollama",
                    "transport": "openai_compatible_http",
                    "model_used": "local-model",
                    "models_used": ["local-model"],
                    "task_type": "reasoning",
                    "privacy_class": "local",
                    "cost_class": "local_compute",
                    "cost_usd": None,
                    "accountability_class": "tool_evidence",
                    "requesting_agent_uuid": "test-resolved-caller",
                    "orchestrator_agent_id": None,
                    "latency_ms": 5,
                    "tokens_used": 12,
                    "energy_cost": 0.0,
                    "prompt_hash": "sha256:p",
                    "response_hash": "sha256:r",
                    "finish_reason": "stop",
                    "configured_by": "test",
                    "warnings": [],
                },
            )
        ),
    )
    consult_res = json.loads(
        (
            await co.handle_consult(
                {
                    "brief": "Any edge cases?",
                    "response_mode": "full",
                }
            )
        )[0].text
    )
    assert consult_res["success"] is True, consult_res
    assert consult_res["status"] == "completed"
    assert consult_res["authority"]["advisory"] is True
    assert "Check edge cases." in json.dumps(consult_res)

    # 4. file_claim and request_review / dialectic are never refused by the assessor gate.
    for tool, args in (
        ("file_claim", {"action": "claim", "paths": ["/repo/a.py"], "reason": "editing"}),
        ("file_claim", {"action": "check", "paths": ["/repo/a.py"]}),
        ("file_claim", {"action": "release", "paths": ["/repo/a.py"]}),
        ("consult", {"question": "review this", "purpose": "critique"}),
        ("request_review", {"topic": "review", "thesis": "claim"}),
        ("dialectic", {"action": "request", "topic": "review"}),
    ):
        assert _assessor_disabled_refusal(tool, args) is None, (tool, args)

    assert set(lazy_mcp_server.monitors) == monitors_before


# ---------------------------------------------------------------------------
# 3. Worst-case EISV scores never actuate or alter routing/permissions in observe
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("raw_action", ["pause", "reject"])
def test_worst_case_scores_never_actuate_under_default_observe(monkeypatch, raw_action: str):
    """Under default observe posture, worst-case EISV pause/reject recommendations stay observational."""
    monkeypatch.delenv("UNITARES_POLICY_ACTUATION", raising=False)
    monkeypatch.delenv("UNITARES_CHECKIN_ASSESSOR", raising=False)

    result = {
        "decision": {
            "action": raw_action,
            "sub_action": "risk_pause",
            "reason": "extreme synthetic risk score 1.0",
            "guidance": "inspect state",
            "critical": True,
        },
        "policy_evaluation": {
            "policy_name": "monitor_decision",
            "action": raw_action,
            "sub_action": "risk_pause",
        },
        "metrics": {
            "E": 0.0,
            "I": 0.0,
            "S": 1.0,
            "V": 1.0,
            "coherence": 0.0,
            "risk_score": 1.0,
        },
        "enforcement": {
            "schema": "governance.enforcement.v1",
            "scope": "runtime_circuit_breaker",
            "requested": True,
            "applied": False,
            "mode": "circuit_breaker_candidate",
            "basis": "policy_request",
        },
    }

    assert apply_policy_actuation_posture(result) is False
    assert result["decision"]["action"] == "proceed"
    assert result["decision"]["advisory"] is True
    assert result["enforcement"]["posture"] == "observe"
    assert result["enforcement"]["applied"] is False
    assert result["enforcement"]["effective_action"] == "proceed"


@pytest.mark.asyncio
async def test_real_high_risk_checkin_under_default_observe_keeps_lifecycle_and_gates_open(
    monkeypatch,
):
    """End-to-end: a real estimator pause under default observe never pauses or blocks writes."""
    from src.mcp_handlers.support.pause_ttl import describe_write_gate
    from tests.test_eisv_pause_end_to_end import (
        PAUSE_CONFIDENCE,
        PAUSE_INPUT,
        _check_in_through_real_estimator,
        _gates_refuse,
    )

    monkeypatch.delenv("UNITARES_POLICY_ACTUATION", raising=False)
    monkeypatch.delenv("UNITARES_CHECKIN_ASSESSOR", raising=False)

    run = await _check_in_through_real_estimator(
        monkeypatch, "observe", PAUSE_INPUT, PAUSE_CONFIDENCE
    )

    assert run.result["policy_evaluation"]["action"] == "pause"
    assert run.result["decision"]["action"] == "proceed"
    assert run.result["enforcement"]["posture"] == "observe"
    assert run.result["enforcement"]["applied"] is False
    run.durable_pause.assert_not_awaited()
    assert run.meta.status == "active"
    assert describe_write_gate(run.meta)["writes_held"] is False
    # Both real write gates (shared-memory check_agent_can_operate and check-in guard) allow access.
    assert await _gates_refuse(monkeypatch, run.cache) == (False, False)
