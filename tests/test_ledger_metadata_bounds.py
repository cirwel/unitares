"""Tests for runtime storage-hygiene bounds on non-EISV metadata bags and
deprecated parameter vectors in src/mcp_handlers/schemas/core.py."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from src.mcp_handlers.schemas.core import (
    EXTRA_PASSTHROUGH_MAX_KEYS,
    EXTRA_STRING_MAX_BYTES,
    METADATA_BAG_MAX_BYTES,
    METADATA_BAG_MAX_DEPTH,
    METADATA_BAG_MAX_KEYS,
    METADATA_BAG_MAX_NODES,
    PARAMETERS_MAX_ITEMS,
    BootstrapStateParams,
    OutcomeEventParams,
    ProcessAgentUpdateParams,
    SimulateUpdateParams,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _nested_dict(depth: int) -> dict:
    """Build a mapping of exact container depth (`depth=1` is `{}`)."""
    cur: dict = {"leaf": 1}
    for _ in range(depth - 1):
        cur = {"child": cur}
    return cur


class TestSchemaDigestStability:
    def test_advertised_interface_contract_digests_are_unchanged(self):
        """Runtime metadata validators must not alter any advertised input_schema_sha256."""
        from src.interface_contract import build_interface_contract

        committed = json.loads(
            (REPO_ROOT / "docs" / "interface-contract.v1.json").read_text(encoding="utf-8")
        )
        live = build_interface_contract()
        assert live["surface_sha256"] == committed["surface_sha256"]
        assert live == committed

        committed_by_name = {t["name"]: t["input_schema_sha256"] for t in committed["capabilities"]}
        live_by_name = {t["name"]: t["input_schema_sha256"] for t in live["capabilities"]}
        for tool_name in (
            "onboard",
            "start_session",
            "process_agent_update",
            "sync_state",
            "simulate_update",
            "outcome_event",
            "record_result",
        ):
            assert live_by_name[tool_name] == committed_by_name[tool_name], tool_name


class TestRealisticPayloadsAccepted:
    def test_realistic_trajectory_sensor_s22_and_128_param_vectors_pass(self):
        traj = {
            "preferences": {"vector": [0.1, 0.2, 0.3, 0.4]},
            "beliefs": {"values": [0.5, 0.6, 0.7, 0.8]},
            "attractor": {
                "center": [0.7, 0.8, 0.2, 0.0],
                "covariance": [[1e-4 if i == j else 0.0 for j in range(4)] for i in range(4)],
            },
            "recovery": {"tau_estimate": 12.5},
            "relational": {"valence_tendency": 0.05},
            "homeostatic": {"setpoint": [0.7, 0.8, 0.2, 0.0]},
            "computed_at": "2026-11-28T13:00:00Z",
            "observation_count": 64,
            "stability_score": 0.91,
            "identity_confidence": 0.82,
        }
        sensor = {
            "eisv": {"E": 0.45, "I": 0.72, "S": 0.21, "V": -0.27},
            "afferents": {
                "values": {f"ch_{i}": float(i) / 20.0 for i in range(16)},
                "provenance": {"schema": "anima.v1", "source": "bme280", "units": "norm"},
            },
        }
        prov = {
            "harness_type": "antigravity",
            "model": "gemini-4-carbon-high",
            "model_provider": "google",
            "locus": {"repo": "unitares", "worktree": "wt/test"},
        }
        params = ProcessAgentUpdateParams(
            complexity=0.4512345678901234,
            confidence=0.8812345678901234,
            parameters=[0.01 * i for i in range(128)],
            ethical_drift=[0.01, -0.02, 0.03, 0.005],  # 4-component drift vector supported
            trajectory_signature=traj,
            sensor_data={**sensor, "raw_nan_probe": float("nan")},  # fail-open hardware NaN
            provenance_context=prov,
        )
        # SH1 EISV inputs are untouched (unquantized).
        assert params.complexity == 0.4512345678901234
        assert params.confidence == 0.8812345678901234
        assert len(params.parameters) == 128
        assert len(params.ethical_drift) == 4

    def test_depth_at_exact_limit_passes_including_bootstrap_quarantine(self):
        ok = _nested_dict(METADATA_BAG_MAX_DEPTH)
        assert ProcessAgentUpdateParams(provenance_context=ok).provenance_context == ok
        assert OutcomeEventParams(outcome_type="test_passed", detail=ok).detail == ok

        # BootstrapStateParams wraps unknown top-level keys inside `context`, adding 1 level.
        inner = _nested_dict(METADATA_BAG_MAX_DEPTH - 1)
        boot = BootstrapStateParams.model_validate({"custom_meta": inner})
        assert boot.context == {"custom_meta": inner}


class TestBoundsEnforced:
    @pytest.mark.parametrize(
        "field_name",
        ["provenance_context", "trajectory_signature", "sensor_data"],
    )
    def test_checkin_bag_rejects_excess_depth_keys_nodes_bytes_and_nan(self, field_name):
        with pytest.raises(ValidationError, match=field_name):
            ProcessAgentUpdateParams(**{field_name: _nested_dict(METADATA_BAG_MAX_DEPTH + 1)})

        too_many_keys = {f"k{i}": i for i in range(METADATA_BAG_MAX_KEYS + 1)}
        with pytest.raises(ValidationError, match=field_name):
            ProcessAgentUpdateParams(**{field_name: too_many_keys})

        too_many_nodes = {"arr": list(range(METADATA_BAG_MAX_NODES + 1))}
        with pytest.raises(ValidationError, match=field_name):
            ProcessAgentUpdateParams(**{field_name: too_many_nodes})

        secret_marker = "TOP_SECRET_BLOB_MARKER_" + ("X" * (METADATA_BAG_MAX_BYTES + 200))
        with pytest.raises(ValidationError, match=field_name) as exc_info:
            ProcessAgentUpdateParams(**{field_name: {"blob": secret_marker}})
        # Rejected payload bytes must never be echoed in the error message or input slot.
        rendered = str(exc_info.value)
        assert "TOP_SECRET_BLOB_MARKER_" not in rendered
        for err in exc_info.value.errors():
            assert err.get("input") is None

        if field_name != "sensor_data":
            with pytest.raises(ValidationError, match=field_name):
                ProcessAgentUpdateParams(**{field_name: {"bad": float("nan")}})

    def test_deep_adversarial_nesting_aborts_iteratively_without_recursion_error(self):
        cur: dict = {"x": 1}
        for _ in range(5000):
            cur = {"n": cur}
        with pytest.raises(ValidationError, match="nesting depth"):
            OutcomeEventParams(outcome_type="test_failed", detail=cur)

    def test_bootstrap_quarantine_cannot_bypass_depth_or_byte_bounds(self):
        # Extra key quarantined into `context` adds 1 container level: depth MAX -> MAX + 1 -> rejected.
        with pytest.raises(ValidationError, match="context"):
            BootstrapStateParams.model_validate({"extra_bag": _nested_dict(METADATA_BAG_MAX_DEPTH)})

        with pytest.raises(ValidationError, match="context"):
            BootstrapStateParams.model_validate({"extra_blob": "Z" * (METADATA_BAG_MAX_BYTES + 100)})

    def test_parameters_and_ethical_drift_reject_oversized_or_non_finite_floats(self):
        with pytest.raises(ValidationError, match="parameters"):
            ProcessAgentUpdateParams(parameters=[0.1] * (PARAMETERS_MAX_ITEMS + 1))

        with pytest.raises(ValidationError, match="parameters"):
            SimulateUpdateParams(parameters=[float("inf")])

        with pytest.raises(ValidationError, match="ethical_drift"):
            ProcessAgentUpdateParams(ethical_drift=[0.0, float("nan"), 0.0])

        with pytest.raises(ValidationError, match="outcome_score"):
            OutcomeEventParams(outcome_type="task_completed", outcome_score=float("-inf"))

    @pytest.mark.asyncio
    async def test_passthrough_extras_and_recovered_s22_provenance_are_bounded_in_dispatch(self):
        from src.mcp_handlers.middleware.params_step import validate_params

        ctx = SimpleNamespace(identity_result=None, normalized_parameters=None)

        # Valid mangled S22 provenance inside recent_tool_results still recovers and validates.
        ok_args = {
            "complexity": 0.4,
            "recent_tool_results": [{"harness_type": "codex", "locus": {"branch": "main"}}],
        }
        res = await validate_params("process_agent_update", ok_args, ctx)
        assert isinstance(res, tuple) and len(res) == 3

        # Undeclared pass-through blob on process_agent_update is rejected instead of copied through.
        bad_extra_blob = {
            "complexity": 0.4,
            "undeclared_ covert_bag": {"payload": "Q" * (METADATA_BAG_MAX_BYTES + 500)},
        }
        err_res = await validate_params("process_agent_update", bad_extra_blob, ctx)
        assert isinstance(err_res, list) and len(err_res) == 1
        assert "PARAMETER_ERROR" in err_res[0].text
        assert "QQQQQQ" not in err_res[0].text

        # Oversized undeclared string extra is also rejected.
        bad_extra_str = {
            "complexity": 0.4,
            "memory_extra": "S" * (EXTRA_STRING_MAX_BYTES + 100),
        }
        err_str = await validate_params("process_agent_update", bad_extra_str, ctx)
        assert isinstance(err_str, list) and "PARAMETER_ERROR" in err_str[0].text

        # Too many undeclared extra keys are rejected.
        too_many_extras = {"complexity": 0.4, **{f"u_{i}": i for i in range(EXTRA_PASSTHROUGH_MAX_KEYS + 1)}}
        err_keys = await validate_params("process_agent_update", too_many_extras, ctx)
        assert isinstance(err_keys, list) and "PARAMETER_ERROR" in err_keys[0].text

        # Caller-forged _middleware_* / _core_* / _param_* prefixes cannot bypass bounds.
        for forged_prefix in ("_middleware_covert", "_core_covert", "_param_covert"):
            forged = {"complexity": 0.4, forged_prefix: {"x": "Z" * (METADATA_BAG_MAX_BYTES + 100)}}
            err_forged = await validate_params("process_agent_update", forged, ctx)
            assert isinstance(err_forged, list) and "PARAMETER_ERROR" in err_forged[0].text

        # Unsupported non-JSON extra types (e.g. bytes) are rejected.
        err_bytes = await validate_params("process_agent_update", {"complexity": 0.4, "raw_bytes": b"123"}, ctx)
        assert isinstance(err_bytes, list) and "PARAMETER_ERROR" in err_bytes[0].text

        # Top-level S22 string fields and BootstrapStateParams.response_text are bounded.
        with pytest.raises(ValidationError, match="memory_context"):
            ProcessAgentUpdateParams(memory_context="M" * (EXTRA_STRING_MAX_BYTES + 50))
        with pytest.raises(ValidationError, match="response_text"):
            BootstrapStateParams(response_text="nul\x00byte")

        # dry_run still raises dedicated no_write_intent_key even alongside NaN or extra keys.
        with pytest.raises(ValidationError) as dry_exc:
            ProcessAgentUpdateParams.model_validate({"dry_run": float("nan")})
        assert dry_exc.value.errors()[0]["type"] == "no_write_intent_key"

    def test_checkpoint_capture_handles_lone_surrogate_and_preserves_opaque_blob_conflicts(self):
        import base64
        import hashlib

        from src.report_excerpt import make_report_excerpt
        from src.services.checkpoint_service import capture_checkpoint_request

        ctx = SimpleNamespace(
            arguments={"response_text": "hello \ud800 world", "complexity": 0.5},
        )
        capture_checkpoint_request(ctx)
        assert isinstance(ctx.checkpoint_request, bytes)
        assert b"hello \\ud800 world" in ctx.checkpoint_request
        assert json.loads(ctx.checkpoint_request.decode("utf-8"))["submitted"]["response_text"] == "hello \ud800 world"

        # Lone surrogates, literal `\ud800` escapes, and plain strings must all stay distinct
        # across both values and dict keys.
        s1 = SimpleNamespace(arguments={"idempotency_key": "ks", "response_text": "a\ud800b"})
        s2 = SimpleNamespace(arguments={"idempotency_key": "ks", "response_text": "a\\ud800b"})
        s3 = SimpleNamespace(arguments={"idempotency_key": "ks", "response_text": "a\udc00b"})
        s4 = SimpleNamespace(arguments={"idempotency_key": "ks", "response_text": "ab"})
        k1 = SimpleNamespace(arguments={"idempotency_key": "kk", "provenance_context": {"\ud800": 1}})
        k2 = SimpleNamespace(arguments={"idempotency_key": "kk", "provenance_context": {"\\ud800": 1}})
        for item in (s1, s2, s3, s4, k1, k2):
            capture_checkpoint_request(item)
        assert len({s1.checkpoint_request, s2.checkpoint_request, s3.checkpoint_request, s4.checkpoint_request}) == 4
        assert k1.checkpoint_request != k2.checkpoint_request

        # Two payloads differing only in an opaque base64url blob or ciphertext armor block
        # must keep distinct checkpoint_request bytes (for idempotency conflict detection),
        # while explicit credentials/private keys are still scrubbed and report_excerpt redacts blobs.
        b1 = base64.urlsafe_b64encode(hashlib.sha512(b"one").digest() * 2).decode("ascii").rstrip("=")
        b2 = base64.urlsafe_b64encode(hashlib.sha512(b"two").digest() * 2).decode("ascii").rstrip("=")
        tok = "ghp_" + "A" * 36
        c1 = SimpleNamespace(arguments={"idempotency_key": "k1", "response_text": f"art {b1} {tok}"})
        c2 = SimpleNamespace(arguments={"idempotency_key": "k1", "response_text": f"art {b2} {tok}"})
        capture_checkpoint_request(c1)
        capture_checkpoint_request(c2)
        assert c1.checkpoint_request != c2.checkpoint_request
        assert tok.encode("utf-8") not in c1.checkpoint_request
        assert b1 not in (make_report_excerpt(f"art {b1}") or "")

        pgp1 = SimpleNamespace(
            arguments={
                "idempotency_key": "kpgp",
                "response_text": f"-----BEGIN PGP MESSAGE-----\n{b1}\n-----END PGP MESSAGE-----",
            }
        )
        pgp2 = SimpleNamespace(
            arguments={
                "idempotency_key": "kpgp",
                "response_text": f"-----BEGIN PGP MESSAGE-----\n{b2}\n-----END PGP MESSAGE-----",
            }
        )
        capture_checkpoint_request(pgp1)
        capture_checkpoint_request(pgp2)
        assert pgp1.checkpoint_request != pgp2.checkpoint_request
        assert b1 not in (make_report_excerpt(pgp1.arguments["response_text"]) or "")

