"""Tests for the versioned, observational EISV telemetry envelope."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.eisv_telemetry import (
    AFFERENT_DIMENSION_LIMIT,
    BEHAVIORAL_SENSOR_FORMULA_VERSION,
    EISV_AFFERENTS_SCHEMA,
    EISV_SHADOW_ABLATIONS_SCHEMA,
    EISV_TELEMETRY_SCHEMA,
    build_behavioral_derivation,
    build_eisv_telemetry_envelope,
    build_submitted_afferents,
    summarize_eisv_telemetry,
    summarize_state_eisv_telemetry,
)
from src.coherence_provenance import (
    LEGACY_COHERENCE_SOURCE,
    ODE_CONTROL_FEEDBACK_ROLE,
)
from src.behavioral_sensor import BEHAVIORAL_SENSOR_COMPONENTS_SCHEMA


def _derivation():
    return build_behavioral_derivation(
        decision_history=["old", "old", "proceed", "guide", "proceed"] * 3,
        coherence_history=[i / 20 for i in range(15)],
        regime_history=["STABLE", "STABLE", "EXPLORATION"] * 5,
        E_history=[0.4 + i / 100 for i in range(15)],
        I_history=[0.8 - i / 100 for i in range(15)],
        calibration_error=0.12,
        drift_norm=None,
        complexity_divergence=0.2,
        continuity_E_input=0.7,
        continuity_I_input=0.8,
        continuity_S_input=0.1,
        outcome_history=[{
            "outcome_type": "test_passed",
            "is_bad": False,
            "outcome_score": 0.9,
            "verification_source": "server_observation",
            "detail": {"response_text": "must not enter telemetry"},
        }],
        tool_error_rate=0.05,
        tool_call_velocity=1.2,
        unique_tools_ratio=0.4,
        computed={"E": 0.71, "I": 0.82, "S": 0.16, "V": -0.1},
        coherence_source=LEGACY_COHERENCE_SOURCE,
        coherence_role=ODE_CONTROL_FEEDBACK_ROLE,
    )


def test_behavioral_derivation_is_bounded_exact_and_privacy_reduced():
    trace = _derivation()

    assert trace["formula_version"] == BEHAVIORAL_SENSOR_FORMULA_VERSION
    assert len(trace["inputs"]["history"]["decision"]) == 10
    assert len(trace["inputs"]["history"]["coherence"]) == 10
    assert trace["inputs"]["features"]["calibration_error"] == 0.12
    assert trace["inputs"]["history_provenance"]["coherence"] == {
        "source": "legacy_tanh_v",
        "role": "ode_control_feedback",
        "usage": ["E_level_term", "I_trend_term"],
        "health_evidence": False,
    }
    assert "legacy ODE control feedback" in trace["known_limitations"][0]
    assert trace["components"]["schema"] == BEHAVIORAL_SENSOR_COMPONENTS_SCHEMA
    assert trace["components"]["policy_applied"] is False
    assert isinstance(trace["components"]["dimensions"]["E"]["value"], float)
    assert isinstance(trace["components"]["dimensions"]["I"]["value"], float)
    assert trace["calibration_signal"] == {}
    assert "per check-in" in trace["known_limitations"][1]
    assert "drift_norm" in trace["missing_inputs"]
    assert trace["unused_legacy_parameters"] == ["S_history", "V_history"]
    assert "detail" not in trace["inputs"]["outcomes"][0]
    assert "response_text" not in json.dumps(trace)


def test_submitted_afferents_restore_pre_projection_dimensions_without_authority():
    afferents = build_submitted_afferents(
        {
            "body_anima": {
                "warmth": 0.61,
                "clarity": 0.82,
                "stability": 0.77,
                "presence": 0.43,
                "boolean_is_not_a_measurement": True,
                "string_is_not_a_measurement": "do not persist",
                "nested_is_not_a_measurement": {"value": 0.4},
                "nan_is_not_a_measurement": float("nan"),
                "api_token": 123456,
                "invalid/key": 0.5,
            },
            "state_space_provenance": {
                "body_anima": {
                    "source": "broker_published_anima",
                    "role": "physical_self_sense",
                    "secret": "must not persist",
                }
            },
        },
        submitted_source="physical",
    )

    assert afferents == {
        "schema": EISV_AFFERENTS_SCHEMA,
        "source": "physical",
        "source_field": "body_anima",
        "measurement_role": "raw_afferents",
        "policy_applied": False,
        "dimension_limit": AFFERENT_DIMENSION_LIMIT,
        "valid_dimension_count": 4,
        "truncated": False,
        "values": {
            "clarity": 0.82,
            "presence": 0.43,
            "stability": 0.77,
            "warmth": 0.61,
        },
        "provenance": {
            "status": "caller_declared",
            "source": "broker_published_anima",
            "role": "physical_self_sense",
        },
    }
    assert "secret" not in json.dumps(afferents)


def test_canonical_afferent_shape_wins_and_dimension_count_is_bounded():
    values = {f"dimension_{index:02d}": index / 100 for index in range(30)}
    afferents = build_submitted_afferents(
        {
            "afferents": {
                "values": values,
                "provenance": {
                    "schema": "sensor.afferents.v1",
                    "source": "substrate_probe",
                    "role": "physical_self_sense",
                },
            },
            "body_anima": {"presence": 0.99},
        },
        submitted_source="physical",
    )

    assert afferents["source_field"] == "afferents"
    assert len(afferents["values"]) == AFFERENT_DIMENSION_LIMIT
    assert afferents["dimension_limit"] == AFFERENT_DIMENSION_LIMIT
    assert afferents["valid_dimension_count"] == 30
    assert afferents["truncated"] is True
    assert list(afferents["values"]) == [
        f"dimension_{index:02d}" for index in range(AFFERENT_DIMENSION_LIMIT)
    ]
    assert "presence" not in afferents["values"]
    assert afferents["provenance"] == {
        "status": "caller_declared",
        "schema": "sensor.afferents.v1",
        "source": "substrate_probe",
        "role": "physical_self_sense",
    }


def test_afferent_sanitizer_rejects_overflow_secrets_and_ambiguous_keys():
    afferents = build_submitted_afferents(
        {
            "afferents": {
                "values": {
                    "presence": 0.4,
                    "overflow": 10**400,
                    "api-key": 123456,
                    "private.key": 7,
                    "otp": 654321,
                    "pin-code": 1234,
                    " presence": 0.9,
                    "presence ": 0.8,
                },
                "provenance": {"source": "   ", "role": "physical"},
            },
            "state_space_provenance": {
                "afferents": {"source": "outer_source"}
            },
        },
        submitted_source="physical",
    )

    assert afferents["values"] == {"presence": 0.4}
    assert afferents["valid_dimension_count"] == 1
    assert afferents["truncated"] is False
    assert afferents["provenance"] == {
        "status": "caller_declared",
        "source": "outer_source",
        "role": "physical",
    }


def test_full_envelope_keeps_measurement_policy_and_actuator_separate():
    submitted_afferents = build_submitted_afferents(
        {
            "body_anima": {
                "warmth": 0.71,
                "clarity": 0.82,
                "stability": 0.84,
                "presence": 0.52,
            }
        },
        submitted_source="physical",
    )
    envelope = build_eisv_telemetry_envelope(
        metrics={
            "E": 0.69, "I": 0.81, "S": 0.17, "V": -0.12,
            "primary_eisv_source": "behavioral",
            "coherence": 0.49,
            "coherence_source": "legacy_tanh_v",
            "coherence_role": "ode_control_feedback",
            "ode": {"E": 0.51, "I": 0.53, "S": 0.31, "V": -0.02},
        },
        behavioral_snapshot={
            "E": 0.69, "I": 0.81, "S": 0.17, "V": -0.12,
            "confidence": 0.9, "updates": 42, "raw_obs": [0.71, 0.82, 0.16],
            "obs_source": "physical", "v_formula_version": 2,
        },
        submitted_sensor={"E": 0.71, "I": 0.82, "S": 0.16, "V": -0.1},
        submitted_source="physical",
        submitted_afferents=submitted_afferents,
        derivation=_derivation(),
        policy_evaluation={"action": "proceed", "sub_action": "guide"},
        enforcement={"requested": False, "applied": False, "mode": "advisory"},
        shadow_ablations={
            "legacy_coherence_neutralized": {
                "behavioral_sensor": {
                    "eligible": True,
                    "candidate": {"E": 0.7, "I": 0.8},
                },
                "derived_confidence": {
                    "eligible": True,
                    "candidate": {"final": 0.62},
                },
                "trajectory_identity": {
                    "eligible": True,
                    "candidate": {
                        "identity_confidence_without_legacy_stability_multiplier": 0.7
                    },
                },
            }
        },
        observed_at="2026-08-09T18:00:00+00:00",
        measurement_id="measurement-1",
    )

    assert envelope["schema"] == EISV_TELEMETRY_SCHEMA
    assert envelope["measurement"]["primary"]["values"]["E"] == 0.69
    assert envelope["measurement"]["coherence"] == {
        "value": 0.49,
        "source": "legacy_tanh_v",
        "role": "ode_control_feedback",
    }
    assert envelope["measurement"]["behavioral"]["raw_observation"] == {
        "E": 0.71, "I": 0.82, "S": 0.16,
    }
    assert envelope["measurement"]["behavioral"]["innovation"] is None
    assert envelope["measurement"]["ode"]["values"]["E"] == 0.51
    assert envelope["measurement"]["submitted_afferents"]["values"]["presence"] == 0.52
    assert envelope["measurement"]["submitted_afferents"]["policy_applied"] is False
    assert envelope["policy_evaluation"]["action"] == "proceed"
    assert envelope["enforcement"]["applied"] is False
    assert envelope["shadow_ablations"]["schema"] == EISV_SHADOW_ABLATIONS_SCHEMA
    assert envelope["shadow_ablations"]["mode"] == "measurement_only"
    assert envelope["shadow_ablations"]["policy_applied"] is False
    summary = summarize_eisv_telemetry(envelope)
    assert summary["afferents_recorded"] is True
    assert summary["afferent_source"] == "physical"
    assert summary["afferent_source_field"] == "body_anima"
    assert summary["afferent_count"] == 4
    assert summary["afferent_valid_count"] == 4
    assert summary["afferent_truncated"] is False
    assert summary["afferent_keys"] == ["clarity", "presence", "stability", "warmth"]
    assert summary["afferent_policy_applied"] is False
    assert summary["legacy_coherence_behavioral_shadow_recorded"] is True
    assert summary["legacy_coherence_behavioral_shadow_eligible"] is True
    assert summary["legacy_coherence_confidence_shadow_recorded"] is True
    assert summary["legacy_coherence_confidence_shadow_eligible"] is True
    assert summary["legacy_coherence_trajectory_shadow_recorded"] is True
    assert summary["legacy_coherence_trajectory_shadow_eligible"] is True
    json.dumps(envelope)  # no default=str escape hatch required


def test_summary_prefers_consumed_observation_source_and_stays_compact():
    envelope = build_eisv_telemetry_envelope(
        metrics={"E": 0.6, "I": 0.8, "S": 0.2, "V": -0.2,
                 "primary_eisv_source": "behavioral"},
        behavioral_snapshot={
            "E": 0.6, "I": 0.8, "S": 0.2, "V": -0.2,
            "confidence": 0.8, "raw_obs": [0.7, 0.8, 0.2],
            "obs_source": "physical",
        },
        submitted_sensor={"E": 0.7, "I": 0.8, "S": 0.2, "V": -0.1},
        submitted_source="physical",
        derivation=_derivation(),
        policy_evaluation={
            "action": "pause",
            "sub_action": "risk_pause",
            "inputs": {"verdict_source": "behavioral_assessment"},
            "maturity_gate": {
                "measurement_phase": "behavioral_ready",
                "measurement_ready": True,
                "outcome": "ineligible",
                "eligible": False,
                "would_defer": False,
                "confirmation_count": 0,
                "confirmations_required": 2,
                "actuation_scope": "fallback_risk_pause_deferral",
                "actuation_enabled": False,
                "actuation_ready": False,
                "actuation_applied": False,
            },
            "epistemic_gate": {
                "applied": False,
                "epistemic_class": "agent_report",
                "ineligibility_reason": "agent_authored_report",
            },
        },
        enforcement={
            "requested": True,
            "applied": True,
            "basis": "risk_policy",
            "scope": "runtime_circuit_breaker",
            "actuation_id": "actuation-123",
            "applied_at": "2026-08-11T23:47:55+00:00",
        },
    )

    summary = summarize_eisv_telemetry(envelope)
    assert summary["measurement_source"] == "physical"
    assert summary["primary_source"] == "behavioral"
    assert summary["behavioral_confidence"] == 0.8
    assert summary["verdict_source"] == "behavioral_assessment"
    assert summary["maturity_gate_outcome"] == "ineligible"
    assert summary["maturity_gate_would_defer"] is False
    assert summary["confirmation_count"] == 0
    assert summary["confirmations_required"] == 2
    assert summary["actuation_scope"] == "fallback_risk_pause_deferral"
    assert summary["actuation_applied"] is False
    assert summary["epistemic_guard_applied"] is False
    assert summary["epistemic_guard_class"] == "agent_report"
    assert summary["epistemic_guard_ineligibility_reason"] == (
        "agent_authored_report"
    )
    assert summary["enforcement_basis"] == "risk_policy"
    assert summary["enforcement_scope"] == "runtime_circuit_breaker"
    assert summary["enforcement_actuation_id"] == "actuation-123"
    assert summary["enforcement_applied_at"] == "2026-08-11T23:47:55+00:00"
    assert summary["enforcement_requested"] is True
    assert summary["enforcement_applied"] is True
    assert "inputs" not in summary


def test_summary_labels_ode_fallback_values_during_behavioral_warmup():
    envelope = build_eisv_telemetry_envelope(
        metrics={
            "E": 0.51, "I": 0.53, "S": 0.31, "V": -0.02,
            "primary_eisv_source": "ode_fallback",
        },
        behavioral_snapshot={
            "E": 0.65, "I": 0.75, "S": 0.2, "V": -0.1,
            "confidence": 0.2, "raw_obs": [0.7, 0.8, 0.2],
            "obs_source": "physical",
        },
        submitted_sensor={"E": 0.7, "I": 0.8, "S": 0.2, "V": -0.1},
        submitted_source="physical",
        derivation=_derivation(),
        policy_evaluation={"action": "proceed"},
        enforcement={"requested": False, "applied": False},
    )

    summary = summarize_eisv_telemetry(envelope)
    assert summary["measurement_source"] == "ode_fallback"
    assert summary["behavioral_source"] == "physical"


def test_legacy_rows_are_labeled_incomplete_instead_of_inventing_provenance():
    summary = summarize_state_eisv_telemetry({
        "behavioral_eisv": {"confidence": 0.75, "obs_source": "behavioral_sensor"},
        "sensor_eisv_source": "behavioral",
        "action": "guide",
    })

    assert summary["schema"] == "eisv.telemetry.summary.legacy"
    assert summary["measurement_source"] == "behavioral_sensor"
    assert summary["missing_inputs"] == ["eisv_telemetry"]
    assert summary["epistemic_guard_applied"] is None
    assert summary["enforcement_requested"] is None


@pytest.mark.asyncio
async def test_websocket_event_carries_summary_not_full_derivation():
    from src.broadcaster import broadcaster_instance
    from src.mcp_handlers.updates.context import UpdateContext
    from src.mcp_handlers.updates.enrichments import enrich_websocket_broadcast

    envelope = build_eisv_telemetry_envelope(
        metrics={"E": 0.6, "I": 0.8, "S": 0.2, "V": -0.2,
                 "primary_eisv_source": "behavioral"},
        behavioral_snapshot={
            "E": 0.6, "I": 0.8, "S": 0.2, "V": -0.2,
            "confidence": 0.8, "raw_obs": [0.7, 0.8, 0.2],
            "obs_source": "behavioral_sensor",
        },
        submitted_sensor={"E": 0.7, "I": 0.8, "S": 0.2, "V": -0.1},
        submitted_source="behavioral",
        submitted_afferents=build_submitted_afferents(
            {
                "afferents": {
                    "values": {"presence": 0.42},
                    "provenance": {"role": "must-not-enter-event"},
                }
            },
            submitted_source="physical",
        ),
        derivation=_derivation(),
        policy_evaluation={"action": "proceed", "sub_action": "guide"},
        enforcement={"requested": False, "applied": False},
    )
    ctx = UpdateContext(
        arguments={
            "sensor_data": {
                "afferents": {
                    "presence": 0.42,
                    "api-key": 123456,
                    "nested": {"unbounded": "must-not-enter-event"},
                }
            }
        },
        agent_uuid="agent-uuid",
        agent_id="agent-uuid",
        declared_agent_id="Agent_1",
        label="Agent 1",
        complexity=0.4,
        confidence=0.8,
        ethical_drift=[0.0, 0.0, 0.0],
        response_data={
            "metrics": {
                "E": 0.6, "I": 0.8, "S": 0.2, "V": -0.2,
                "coherence": 0.5, "risk_score": 0.1,
            },
            "decision": {"action": "proceed", "sub_action": "guide"},
            "eisv_telemetry": envelope,
        },
    )
    ctx.mcp_server = MagicMock(agent_metadata={})

    with patch.object(
        broadcaster_instance, "broadcast", new_callable=AsyncMock
    ) as broadcast:
        await enrich_websocket_broadcast(ctx)

    event = broadcast.await_args.args[0]
    assert event["eisv_telemetry"]["measurement_source"] == "behavioral_sensor"
    assert event["eisv_telemetry"]["policy_sub_action"] == "guide"
    assert event["eisv_telemetry"]["afferent_keys"] == ["presence"]
    assert "derivation" not in event["eisv_telemetry"]
    assert "sensor_data" not in event


@pytest.mark.asyncio
async def test_post_update_persists_the_same_envelope_exposed_in_full_result():
    from types import SimpleNamespace

    from src.behavioral_state import BehavioralEISV
    from src.mcp_handlers.updates import phases
    from src.mcp_handlers.updates.context import UpdateContext

    behavioral = BehavioralEISV()
    behavioral.update(0.7, 0.8, 0.2)
    monitor = SimpleNamespace(
        _behavioral_state=behavioral,
        _behavioral_obs_source="behavioral_sensor",
        state=SimpleNamespace(
            update_count=100,
            coherence_history=[0.45, 0.55] * 10,
            E_history=[0.7] * 20,
            I_history=[0.8] * 20,
            S_history=[0.2] * 20,
            V_history=[-0.1] * 20,
        ),
    )
    ctx = UpdateContext(
        agent_id="agent-1",
        agent_uuid="agent-1",
        epistemic_class="agent_report",
        metrics_dict={
            "E": behavioral.E, "I": behavioral.I, "S": behavioral.S,
            "V": behavioral.V, "primary_eisv_source": "behavioral",
            "ode": {"E": 0.5, "I": 0.5, "S": 0.3, "V": 0.0},
            "regime": "EXPLORATION", "coherence": 0.5,
            "risk_score": 0.1, "phi": 0.0, "verdict": "safe",
        },
        result={
            "timestamp": "2026-08-09T18:00:00+00:00",
            "decision": {"action": "proceed", "sub_action": "guide"},
            "policy_evaluation": {"action": "proceed", "sub_action": "guide"},
            "enforcement": {"requested": False, "applied": False},
            "confidence_reliability": {
                "shadow_ablations": {
                    "legacy_coherence_neutralized": {
                        "eligible": True,
                        "candidate": {"final": 0.61},
                    }
                }
            },
        },
        monitor=monitor,
        health_status=SimpleNamespace(value="healthy"),
        risk_score=0.1,
        submitted_afferents=build_submitted_afferents(
            {"body_anima": {"presence": 0.42}},
            submitted_source="physical",
        ),
        agent_state={
            "_eisv_derivation": _derivation(),
            "_eisv_shadow_ablations": {
                "legacy_coherence_neutralized": {
                    "behavioral_sensor": {
                        "eligible": True,
                        "candidate": {"E": 0.68, "I": 0.79},
                    }
                }
            },
        },
    )
    ctx.mcp_server = MagicMock()

    with patch.object(
        phases.agent_storage, "record_agent_state", new_callable=AsyncMock
    ) as record:
        assert await phases._post_update_record_state(ctx) is True

    persisted = record.await_args.kwargs["eisv_telemetry"]
    assert persisted is ctx.result["eisv_telemetry"]
    assert persisted["policy_evaluation"]["sub_action"] == "guide"
    assert persisted["measurement"]["behavioral"]["raw_observation"]["E"] == 0.7
    assert persisted["measurement"]["submitted_afferents"]["values"] == {
        "presence": 0.42
    }
    candidate = persisted["shadow_ablations"]["candidates"][
        "legacy_coherence_neutralized"
    ]
    assert candidate["behavioral_sensor"]["candidate"]["E"] == 0.68
    assert candidate["derived_confidence"]["candidate"]["final"] == 0.61
    assert candidate["trajectory_identity"]["eligible"] is True
    assert candidate["trajectory_identity"]["policy_applied"] is False
    assert candidate["trajectory_identity"]["deployed"][
        "identity_confidence"
    ] == pytest.approx(0.375)


def _minimal_envelope(**extra):
    return build_eisv_telemetry_envelope(
        metrics={"E": 0.6, "I": 0.8, "S": 0.2, "V": -0.2},
        behavioral_snapshot=None,
        submitted_sensor=None,
        submitted_source=None,
        derivation=None,
        policy_evaluation=None,
        enforcement=None,
        **extra,
    )


def test_self_report_is_recorded_as_measurement_only():
    envelope = _minimal_envelope(self_report={
        "confidence_reported": 0.8, "confidence_effective": 0.55, "confidence_dampened": True})
    assert envelope["self_report"] == {
        "mode": "measurement_only", "policy_applied": False,
        "confidence_reported": 0.8, "confidence_effective": 0.55, "confidence_dampened": True,
    }


def test_self_report_absent_is_null_not_empty():
    """A consumer must be able to tell 'not recorded' from 'recorded, nothing stated'."""
    assert _minimal_envelope()["self_report"] is None


def test_self_report_record_keeps_reported_and_dampened_confidence_apart():
    from types import SimpleNamespace

    from src.mcp_handlers.updates.phases import _self_report_record

    dampened = SimpleNamespace(arguments={"confidence": "0.8"}, confidence=0.55, confidence_dampened=True)
    assert _self_report_record(dampened) == {
        "confidence_reported": 0.8,
        "confidence_effective": 0.55,
        "confidence_dampened": True,
        "confidence_statement_source": "capped",
    }
    silent = SimpleNamespace(arguments={}, confidence=None, confidence_dampened=False)
    assert _self_report_record(silent) == {
        "confidence_reported": None,
        "confidence_effective": None,
        "confidence_dampened": False,
        "confidence_statement_source": "not_stated",
    }
    garbage = SimpleNamespace(arguments={"confidence": "high"}, confidence=None)
    assert _self_report_record(garbage)["confidence_reported"] is None


def test_behavioral_derivation_records_unobserved_share():
    trace = _derivation()

    share = trace["unobserved_share"]
    assert share["mode"] == "measurement_only"
    assert share["policy_applied"] is False
    assert set(share["by_dimension"]) == {"E", "I", "S"}
    assert all(0.0 <= value <= 1.0 for value in share["by_dimension"].values())
    assert share["mean"] == pytest.approx(sum(share["by_dimension"].values()) / 3)


def test_summary_projects_unobserved_share_mean_and_none_without_it():
    with_share = summarize_eisv_telemetry({
        "derivation": {"unobserved_share": {"mean": 0.53}},
    })
    without = summarize_eisv_telemetry({"derivation": {"kind": "caller_published_sensor"}})

    assert with_share["unobserved_share"] == 0.53
    assert without["unobserved_share"] is None


def test_legacy_state_summary_has_the_same_keys_as_an_envelope_summary():
    from src.eisv_telemetry import summarize_state_eisv_telemetry

    legacy = summarize_state_eisv_telemetry({"behavioral_eisv": {"obs_source": "behavioral"}})
    current = summarize_eisv_telemetry({"derivation": {}})

    assert set(legacy) == set(current)
    assert legacy["unobserved_share"] is None


def test_behavioral_innovation_flows_into_telemetry_envelope():
    from src.behavioral_state import BehavioralEISV

    state = BehavioralEISV()
    state.update(0.8, 0.7, 0.2)
    seed_env = build_eisv_telemetry_envelope(
        metrics={"E": state.E, "I": state.I, "S": state.S, "V": state.V, "primary_eisv_source": "behavioral"},
        behavioral_snapshot=state.to_dict_for_persistence(),
        submitted_sensor=None,
        submitted_source=None,
        derivation=_derivation(),
        policy_evaluation={"action": "proceed", "sub_action": "approve"},
        enforcement={"requested": False, "applied": False, "mode": "advisory"},
    )
    assert seed_env["measurement"]["behavioral"]["innovation"] == {
        "E": None,
        "I": None,
        "S": None,
        "V": None,
    }

    state.update(0.3, 0.4, 0.85)
    shock_env = build_eisv_telemetry_envelope(
        metrics={"E": state.E, "I": state.I, "S": state.S, "V": state.V, "primary_eisv_source": "behavioral"},
        behavioral_snapshot=state.to_dict_for_persistence(),
        submitted_sensor=None,
        submitted_source=None,
        derivation=_derivation(),
        policy_evaluation={"action": "proceed", "sub_action": "approve"},
        enforcement={"requested": False, "applied": False, "mode": "advisory"},
    )
    assert shock_env["measurement"]["behavioral"]["innovation"] == {
        "E": -0.5,
        "I": -0.3,
        "S": 0.65,
        "V": -0.2,
    }
    assert summarize_eisv_telemetry(seed_env)["behavioral_innovation"] == {
        "E": None,
        "I": None,
        "S": None,
        "V": None,
    }
    assert summarize_eisv_telemetry(shock_env)["behavioral_innovation"] == {
        "E": -0.5,
        "I": -0.3,
        "S": 0.65,
        "V": -0.2,
    }


def test_legacy_state_summary_sanitizes_behavioral_innovation():
    from src.eisv_telemetry import summarize_state_eisv_telemetry

    summary = summarize_state_eisv_telemetry({
        "behavioral_eisv": {
            "obs_source": "behavioral_sensor",
            "confidence": 0.6,
            "innovation": {
                "E": -0.048,
                "I": "not-a-float",
                "S": True,
                "V": float("-inf"),
            },
        },
    })
    assert summary["behavioral_innovation"] == {
        "E": -0.048,
        "I": None,
        "S": None,
        "V": None,
    }
    assert summarize_state_eisv_telemetry({"behavioral_eisv": {}})["behavioral_innovation"] is None
    assert summarize_eisv_telemetry({"derivation": {}})["behavioral_innovation"] is None
