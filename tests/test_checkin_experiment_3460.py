"""Tests for #3460 step 2: live-session variant assignment, zero-call exposure, and metrics."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import uuid

from mcp.types import TextContent
import pytest

from scripts.dev.checkin_experiment_metrics import (
    compute_checkin_experiment_report,
    fetch_and_compute_report,
    format_human_report,
    is_controlled_fixture_detail,
)
from src import checkin_experiment as ce
from src.checkpoints import CheckpointReceipt
from src.mcp_handlers.context import (
    SessionSignals,
    reset_csid_transport_injected,
    reset_session_context,
    reset_session_signals,
    set_csid_transport_injected,
    set_session_context,
    set_session_signals,
)
from src.mcp_handlers.middleware import (
    POST_EXECUTION_STEPS,
    POST_VALIDATION_STEPS,
    PRE_DISPATCH_STEPS,
)
from src.mcp_handlers.middleware.envelope_step import build_experience_envelope
from src.mcp_handlers.response_formatter import format_response
from src.services.tool_dispatch_service import run_tool_dispatch_pipeline
from src.services.tool_usage_recorder import record_tool_usage, resolve_minted_agent_id

UTC = timezone.utc


@pytest.fixture(autouse=True)
def _clean_experiment_state(monkeypatch):
    monkeypatch.setenv("UNITARES_CHECKIN_EXPERIMENT_ID", ce.DEFAULT_EXPERIMENT_ID)
    monkeypatch.delenv("UNITARES_CHECKIN_EXPERIMENT_VARIANTS", raising=False)
    ce.reset_experiment_state_for_tests()
    yield
    ce.reset_experiment_state_for_tests()


# ---------------------------------------------------------------------------
# 1. Variant configuration & deterministic assignment
# ---------------------------------------------------------------------------


def test_experiment_is_off_until_an_id_is_set(monkeypatch):
    monkeypatch.delenv("UNITARES_CHECKIN_EXPERIMENT_ID", raising=False)
    assert ce.resolve_experiment_config().enabled is False

    tools = [SimpleNamespace(name="sync_state", description="built-in")]
    signals = SimpleNamespace(x_session_id="xsid-off", mcp_session_id=None)
    served = ce.apply_listed_tools_wording(tools, surface="http_tools_list", signals=signals)
    assert served[0] is tools[0] and served[0].description == "built-in"
    assert ce.record_surface_listing_exposure("http_tools_list", signals=signals) is None

    # The metrics reader still reports on the step 3 data already recorded.
    assert ce.DEFAULT_EXPERIMENT_ID == ce.STEP3_EXPERIMENT_ID


def test_default_step3_and_explicit_step2_config_variants(monkeypatch):
    cfg = ce.resolve_experiment_config()
    assert cfg.enabled is True
    assert cfg.experiment_id == ce.DEFAULT_EXPERIMENT_ID == ce.STEP3_EXPERIMENT_ID
    assert cfg.varies_wording is True
    assert [v.name for v in cfg.variants] == ["control", "record_not_grade_wording"]
    assert [v.weight for v in cfg.variants] == [50, 50]
    assert [v.wording for v in cfg.variants] == ["baseline", "record_not_grade_wording"]
    for arm in cfg.variants:
        assert arm.reply == "receipt_v1"

    monkeypatch.setenv("UNITARES_CHECKIN_EXPERIMENT_ID", ce.STEP2_EXPERIMENT_ID)
    monkeypatch.setenv("UNITARES_CHECKIN_EXPERIMENT_VARIANTS", ce.STEP2_VARIANT_SPEC)
    step2_cfg = ce.resolve_experiment_config()
    assert step2_cfg.varies_wording is False
    assert [v.name for v in step2_cfg.variants] == ["control", "candidate"]
    for arm in step2_cfg.variants:
        assert arm.wording == "baseline"
        assert arm.reply == "receipt_v1"


@pytest.mark.parametrize("disabled", ["", "0", "false", "OFF", "none", "disabled"])
def test_experiment_can_be_disabled_cleanly(monkeypatch, disabled):
    monkeypatch.setenv("UNITARES_CHECKIN_EXPERIMENT_ID", disabled)
    cfg = ce.resolve_experiment_config()
    assert cfg.enabled is False
    assert ce.resolve_session_assignment(agent_id=str(uuid.uuid4())) is None


def test_malformed_config_degrades_safely(monkeypatch):
    monkeypatch.setenv("UNITARES_CHECKIN_EXPERIMENT_ID", "bad space id!")
    assert ce.resolve_experiment_config().enabled is False

    monkeypatch.setenv("UNITARES_CHECKIN_EXPERIMENT_ID", "pilot-step2")
    monkeypatch.setenv("UNITARES_CHECKIN_EXPERIMENT_VARIANTS", "dup:10,dup:20")
    fallback = ce.resolve_experiment_config()
    assert fallback.enabled is True
    assert [v.name for v in fallback.variants] == ["control", "record_not_grade_wording"]


def test_deterministic_assignment_balance_and_stage_independence():
    variants = ce.parse_variant_specs("control:50,candidate:50")
    counts = {"control": 0, "candidate": 0}
    re_randomized_diffs = 0
    for i in range(2_000):
        key = f"agent:{uuid.UUID(int=i + 1)}"
        arm_a = ce.assign_checkin_variant("exp-step2", key, variants)
        arm_a_repeat = ce.assign_checkin_variant("exp-step2", key, variants)
        assert arm_a == arm_a_repeat
        counts[arm_a.name] += 1
        arm_b = ce.assign_checkin_variant("exp-step3", key, variants)
        if arm_a.name != arm_b.name:
            re_randomized_diffs += 1

    # 2,000 draws at p=0.5 has sd ~22.36; [900, 1100] is >4.4 sigma.
    assert 900 <= counts["control"] <= 1_100
    assert 900 <= counts["candidate"] <= 1_100
    assert 800 <= re_randomized_diffs <= 1_200


# ---------------------------------------------------------------------------
# 2. Pre-onboard -> onboard -> check-in session continuity & redaction
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pre_onboard_transport_session_keeps_same_variant_through_onboard_and_checkin(
    monkeypatch,
):
    live_db = SimpleNamespace(_pool=object(), append_audit_event=AsyncMock(return_value=True))
    monkeypatch.setattr("src.db.get_db", lambda: live_db)

    raw_x_sid = "secret-transport-session-token-99"
    signals = SessionSignals(
        x_session_id=raw_x_sid,
        ip_ua_fingerprint="127.0.0.1:abc123",
        transport="http",
    )
    agent_uuid = str(uuid.uuid4())
    minted_csid = "custom-client-session-token-77"

    # Step A: pre-onboard tools/list carrying X-Session-ID
    sig_tok = set_session_signals(signals)
    try:
        ev_list = ce.record_surface_listing_exposure(
            "http_tools_list",
            listed_names=["start_session", "sync_state", "list_tools"],
            signals=signals,
        )
        assert ev_list is not None
        assert ev_list["agent_id"] is None
        assert ev_list["session_id"].startswith("xsid:")
        assert raw_x_sid not in json.dumps(ev_list, default=str)

        # Repeated tools/list in same turn (in-flight) and after DB commit is deduplicated
        assert (
            ce.record_surface_listing_exposure(
                "http_tools_list",
                listed_names=["sync_state"],
                signals=signals,
            )
            is None
        )
        await asyncio.sleep(0)

        # Step B: start_session (onboard) on the same X-Session-ID
        ev_onboard = ce.note_onboard_exposure(
            agent_id=agent_uuid,
            minted_session_id=minted_csid,
            signals=signals,
        )
        assert ev_onboard is not None
        assert ev_onboard["agent_id"] == agent_uuid
        assert ev_onboard["payload"]["variant"] == ev_list["payload"]["variant"]
        assert (
            ev_onboard["payload"]["transport_session_ref"]
            == ev_list["session_id"]
        )
        # Raw session tokens must never be echoed into readable payload JSON
        assert raw_x_sid not in json.dumps(ev_onboard["payload"])
        assert minted_csid not in json.dumps(ev_onboard["payload"])
        await asyncio.sleep(0)
    finally:
        reset_session_signals(sig_tok)

    # Step C: later tool call WITHOUT X-Session-ID, carrying only client_session_id
    later = ce.resolve_session_assignment(
        agent_id=agent_uuid,
        session_id=minted_csid,
    )
    assert later is not None
    assert later.variant == ev_list["payload"]["variant"]
    assert later.assignment_key == ev_list["payload"]["assignment_key"]

    # Already committed under (agent_uuid, minted_csid) -> deduplicated
    assert (
        ce.note_dispatched_tool_exposure(
            tool_name="search_shared_memory",
            agent_id=agent_uuid,
            session_id=minted_csid,
            success=True,
        )
        is None
    )


def test_stateless_loopback_listing_and_injected_csid_do_not_fabricate_sessions():
    loopback_only = SessionSignals(
        ip_ua_fingerprint="127.0.0.1:deadbe",
        x_client_id="claude-code",
        oauth_client_id="static-client",
        transport="mcp",
    )
    sig_tok = set_session_signals(loopback_only)
    ctx_tok = set_session_context(session_key="127.0.0.1:deadbe", client_session_id=None)
    inj_tok = set_csid_transport_injected(True)
    try:
        ev = ce.record_surface_listing_exposure(
            "mcp_tools_list",
            listed_names=["sync_state", "start_session"],
        )
        assert ev is None
        assert ce.unattributed_surface_counts()["mcp_tools_list"] == 1

        # Unbound REST failure with transport-injected fallback session id
        assert (
            ce.note_dispatched_tool_exposure(
                tool_name="sync_state",
                agent_id=None,
                session_id="127.0.0.1:deadbe",
                success=False,
            )
            is None
        )
    finally:
        reset_csid_transport_injected(inj_tok)
        reset_session_context(ctx_tok)
        reset_session_signals(sig_tok)


@pytest.mark.asyncio
async def test_mcp_onboard_followed_by_sessionless_wrapper_emits_single_exposure(
    monkeypatch,
):
    live_db = SimpleNamespace(_pool=object(), append_audit_event=AsyncMock(return_value=True))
    monkeypatch.setattr("src.db.get_db", lambda: live_db)

    agent_uuid = str(uuid.uuid4())
    minted_csid = "sess-onboard-1"
    result = [
        TextContent(
            type="text",
            text=json.dumps(
                {
                    "success": True,
                    "tool": "start_session",
                    "agent_uuid": agent_uuid,
                    "client_session_id": minted_csid,
                }
            ),
        )
    ]
    resolved = resolve_minted_agent_id("start_session", None, result)
    assert resolved == agent_uuid
    assert len(ce._INFLIGHT_EXPOSURES) == 1

    # Outer MCP wrapper had session_id=None prior to onboard; must reuse the
    # minted session ref in the same turn rather than scheduling a second exposure.
    record_tool_usage(
        tool_name="start_session",
        agent_id=resolved,
        success=True,
        session_id=None,
        audit_only=True,
        actor_verified=True,
    )
    assert len(ce._INFLIGHT_EXPOSURES) == 1
    await asyncio.sleep(0)
    assert len(ce._INFLIGHT_EXPOSURES) == 0
    assert len(ce._RECORDED_EXPOSURES) == 1
    live_db.append_audit_event.assert_awaited_once()


# ---------------------------------------------------------------------------
# 3. Reply byte-invariance & post-envelope check-in/forecast staging
# ---------------------------------------------------------------------------


def _sample_update_payload(*, sub_action="approve", action="proceed", risk=0.24) -> dict:
    return {
        "success": True,
        "agent_id": "88d266a0-c058-4053-bc38-13f6bcfb7551",
        "status": "healthy",
        "prediction_id": "64c5d92a-fe16-46a5-93f0-4e7c2848aa06",
        "decision": {
            "action": action,
            "sub_action": sub_action,
            "reason": "Drift rising - narrow scope." if sub_action != "approve" else "Healthy",
            "margin": "comfortable",
            "unmeasurable_edges": ["coherence"],
        },
        "policy_evaluation": {"action": action, "reason": "Healthy"},
        "enforcement": {"applied": action == "pause"},
        "metrics": {
            "E": 0.72,
            "I": 0.79,
            "S": 0.21,
            "V": -0.02,
            "coherence": 0.48,
            "risk_score": risk,
            "verdict": "safe" if action == "proceed" else "high-risk",
            "primary_eisv_source": "behavioral",
        },
        "checkpoint": CheckpointReceipt(
            checkpoint_id="bd7fd3ae-10d7-4124-9b55-d2f5d44ed6f7",
            identity_id=41,
            seq=7,
            prev_checkpoint_id=None,
            recorded_at=datetime(2026, 12, 5, 12, 0, tzinfo=UTC),
            accepted_attempt_id="c9d2be90-f0ca-42b6-b8b6-8c00a42ff151",
            replayed=False,
            retry_safe=True,
        ).to_dict(),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("exp_id", ["off", "pilot-a", "pilot-b"])
async def test_dispatch_sync_state_reply_is_byte_identical_and_stages_once(
    monkeypatch, exp_id
):
    agent_uuid = "88d266a0-c058-4053-bc38-13f6bcfb7551"
    pred_id = "64c5d92a-fe16-46a5-93f0-4e7c2848aa06"
    mint_epoch = datetime(2026, 12, 5, 12, 0, tzinfo=UTC).timestamp()

    fake_monitor = SimpleNamespace(
        _last_prediction_id=pred_id,
        _prediction_ttl_seconds=3600.0,
        _open_predictions={pred_id: {"created_at_epoch": mint_epoch, "confidence": 0.8}},
    )
    fake_ctx = SimpleNamespace(
        agent_uuid=agent_uuid,
        agent_id=agent_uuid,
        arguments={"client_session_id": "sess-1", "recent_tool_results": [{"tool": "pytest", "summary": "ok", "is_bad": False}]},
        epistemic_class="agent_report",
        checkpoint_receipt=SimpleNamespace(
            checkpoint_id="bd7fd3ae-10d7-4124-9b55-d2f5d44ed6f7",
            replayed=False,
        ),
        checkpoint_attempt_id="c9d2be90-f0ca-42b6-b8b6-8c00a42ff151",
        result=_sample_update_payload(sub_action="guide", risk=0.45),
        response_data=_sample_update_payload(sub_action="guide", risk=0.45),
        monitor=fake_monitor,
    )

    emitted: list[dict] = []
    monkeypatch.setattr(
        ce,
        "_schedule_audit_events",
        lambda rows, *, task_name: emitted.extend(rows),
    )
    monkeypatch.setattr(
        "src.services.model_observations.attach_model_observation",
        AsyncMock(side_effect=lambda r, **_: r),
    )
    monkeypatch.setattr(
        "src.knowledge_notices.attach_notices",
        AsyncMock(side_effect=lambda name, arguments, ctx, r: r),
    )

    async def _fake_handler(arguments):
        formatted = format_response(deepcopy(fake_ctx.result), dict(arguments))
        formatted["checkpoint"] = deepcopy(fake_ctx.result["checkpoint"])
        raw = [TextContent(type="text", text=json.dumps(formatted, ensure_ascii=False))]
        ce.record_workflow_checkin_observation(fake_ctx, raw)
        return raw

    from src import mcp_handlers

    monkeypatch.setitem(mcp_handlers.TOOL_HANDLERS, "process_agent_update", _fake_handler)
    monkeypatch.setenv("UNITARES_CHECKIN_EXPERIMENT_ID", exp_id)

    async def _noop_pre(name, arguments, ctx):
        ctx.bound_agent_id = agent_uuid
        return name, arguments, ctx

    from src.mcp_handlers.middleware.params_step import resolve_alias, validate_params

    res = await run_tool_dispatch_pipeline(
        name="sync_state",
        arguments={"response_text": "verified tests", "complexity": 0.4, "confidence": 0.8},
        pre_steps=[_noop_pre, resolve_alias, validate_params],
        post_steps=[],
        post_execution_steps=POST_EXECUTION_STEPS,
    )
    assert res and len(res) == 1
    body = json.loads(res[0].text)
    assert body["schema"] == "sync_state.receipt.v1"
    assert body["sub_action"] == "guide"

    if exp_id == "off":
        assert emitted == []
    else:
        by_type = {r["event_type"]: r for r in emitted}
        assert set(by_type) == {
            ce.EXPOSURE_EVENT_TYPE,
            ce.CHECKIN_EVENT_TYPE,
            ce.FORECAST_EVENT_TYPE,
        }
        chk = by_type[ce.CHECKIN_EVENT_TYPE]["payload"]
        assert chk["invoked_tool"] == "sync_state"
        assert chk["served_mode"] == "receipt"
        assert chk["actionable_computed"] is True
        assert chk["advice_surfaced"] is True
        assert chk["submitted_tool_results"] is True
        fcast = by_type[ce.FORECAST_EVENT_TYPE]["payload"]
        assert fcast["prediction_id"] == pred_id
        assert fcast["due_at"] == "2026-12-05T13:00:00+00:00"
    return res[0].text


@pytest.mark.asyncio
async def test_enabled_vs_disabled_produces_exact_same_reply_bytes(monkeypatch):
    off_text = await test_dispatch_sync_state_reply_is_byte_identical_and_stages_once(
        monkeypatch, "off"
    )
    ce.reset_experiment_state_for_tests()
    on_text = await test_dispatch_sync_state_reply_is_byte_identical_and_stages_once(
        monkeypatch, "pilot-live"
    )
    assert off_text == on_text


def test_direct_workflow_checkin_flushes_immediately_and_replays_are_skipped(monkeypatch):
    agent_uuid = str(uuid.uuid4())
    emitted: list[dict] = []
    monkeypatch.setattr(
        ce, "_schedule_audit_events", lambda rows, *, task_name: emitted.extend(rows)
    )

    replay_ctx = SimpleNamespace(
        agent_uuid=agent_uuid,
        agent_id=agent_uuid,
        arguments={},
        epistemic_class="agent_report",
        checkpoint_receipt=SimpleNamespace(checkpoint_id="cp-replay", replayed=True),
        checkpoint_attempt_id="att-1",
        result=_sample_update_payload(),
        response_data=_sample_update_payload(),
        monitor=None,
    )
    assert ce.record_workflow_checkin_observation(replay_ctx, []) == []
    assert emitted == []

    no_pred_payload = _sample_update_payload()
    no_pred_payload.pop("prediction_id", None)
    fresh_ctx = SimpleNamespace(
        agent_uuid=agent_uuid,
        agent_id=agent_uuid,
        arguments={},
        epistemic_class="agent_report",
        checkpoint_receipt=SimpleNamespace(checkpoint_id="cp-fresh", replayed=False),
        checkpoint_attempt_id="att-2",
        result=no_pred_payload,
        response_data=no_pred_payload,
        monitor=None,
    )
    raw = [TextContent(type="text", text=json.dumps(no_pred_payload))]
    out = ce.record_workflow_checkin_observation(fresh_ctx, raw)
    assert [e["event_type"] for e in out] == [
        ce.EXPOSURE_EVENT_TYPE,
        ce.CHECKIN_EVENT_TYPE,
    ]
    assert out[1]["payload"]["invoked_tool"] == "process_agent_update"
    assert out[1]["payload"]["actionable_computed"] is False
    assert out[1]["payload"]["advice_surfaced"] is False


def test_advice_surfacing_detects_omitted_advice_on_modified_receipt():
    guided = _sample_update_payload(sub_action="guide", risk=0.44)
    formatted = format_response(deepcopy(guided), {"response_mode": "receipt"})
    receipt = build_experience_envelope(
        "sync_state", "process_agent_update", formatted, {"response_mode": "receipt"}
    )
    assert ce.inspect_reply_advice_surfaced(receipt, invoked_tool="sync_state") == (
        True,
        "receipt",
    )

    # Simulate a buggy reply variant that stripped sub_action, reason, and recovery_hint
    stripped = {
        k: v
        for k, v in receipt.items()
        if k not in {"sub_action", "reason", "recovery_hint", "next_action"}
    }
    assert ce.inspect_reply_advice_surfaced(stripped, invoked_tool="sync_state") == (
        False,
        "receipt",
    )


@pytest.mark.asyncio
async def test_persist_experiment_audit_events_is_fail_open_and_pool_guarded(monkeypatch):
    sample = [
        {
            "ts": datetime(2026, 12, 5, 12, 0, tzinfo=UTC),
            "event_id": str(uuid.uuid4()),
            "event_type": ce.EXPOSURE_EVENT_TYPE,
            "agent_id": str(uuid.uuid4()),
            "session_id": "csid:abc",
            "payload": {"schema": ce.EXPOSURE_SCHEMA},
        }
    ]
    uninit_db = SimpleNamespace(_pool=None, append_audit_event=AsyncMock())
    monkeypatch.setattr("src.db.get_db", lambda: uninit_db)
    assert await ce.persist_experiment_audit_events(sample) is False
    uninit_db.append_audit_event.assert_not_awaited()

    live_db = SimpleNamespace(_pool=object(), append_audit_event=AsyncMock(return_value=True))
    monkeypatch.setattr("src.db.get_db", lambda: live_db)
    assert await ce.persist_experiment_audit_events(sample) is True
    live_db.append_audit_event.assert_awaited_once()

    failing_db = SimpleNamespace(
        _pool=object(), append_audit_event=AsyncMock(side_effect=RuntimeError("db down"))
    )
    monkeypatch.setattr("src.db.get_db", lambda: failing_db)
    assert await ce.persist_experiment_audit_events(sample) is False


# ---------------------------------------------------------------------------
# 4. Metrics & attrition evaluation (scripts/dev/checkin_experiment_metrics.py)
# ---------------------------------------------------------------------------


def test_fixture_detail_classifier_respects_exclusion_reasons():
    # Scraped-confidence calibration_excluded stamp on a real outcome is NOT a fixture (#3180)
    assert (
        is_controlled_fixture_detail(
            {
                "calibration_excluded": True,
                "exclusion_reasons": ["scraped_confidence"],
                "corroboration_grade": "tool_observed",
            }
        )
        is False
    )
    assert (
        is_controlled_fixture_detail(
            {
                "calibration_excluded": True,
                "exclusion_reasons": ["controlled_fixture"],
            }
        )
        is True
    )
    assert is_controlled_fixture_detail({"synthetic_calibration_fixture": True}) is True


def test_compute_checkin_experiment_report_covers_zero_calls_repeats_forecasts_and_advice():
    exp = "checkin-3460-test"
    t0 = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)
    win_end = t0 + timedelta(hours=4)
    as_of = t0 + timedelta(hours=5)

    # Control sessions:
    # - c_zero: pre-onboard X-Session-ID exposure only, 0 check-ins, 1 unwarned bad outcome
    # - c_one: onboarded, 1 check-in + 2 hook check-ins (excluded) + 1 due forecast closed tool_observed
    #          + 1 not-yet-due forecast (excluded from due denominator)
    # - c_repeat: pre-onboard X-Session-ID + onboard linked into 1 session, 2 check-ins:
    #             checkin 1 has actionable advice -> agent calls request_review -> later pause (NOT missed!)
    a_c_one = str(uuid.uuid4())
    a_c_rep = str(uuid.uuid4())

    # Candidate sessions:
    # - t_zero: onboarded, 0 check-ins
    # - t_miss: onboarded, 2 check-ins:
    #           checkin 1 has actionable advice (unsurfaced!) -> NO review/recovery -> bad outcome (missed intervention!)
    #           + 1 due forecast closed claim_only (self-graded, NOT evidence-backed!)
    #           + 1 due forecast unresolved
    a_t_zero = str(uuid.uuid4())
    a_t_miss = str(uuid.uuid4())

    # Excluded sessions (attrition):
    # - resident (capability_tag:persistent), beam harness (spawn_reason), mixed-variant session
    a_res = str(uuid.uuid4())
    a_beam = str(uuid.uuid4())
    a_mixed = str(uuid.uuid4())

    exposures = [
        # Control
        {
            "ts": t0 + timedelta(minutes=1),
            "agent_id": None,
            "session_id": "xsid:c_zero",
            "payload": {"experiment_id": exp, "variant": "control", "exposure_surface": "http_tools_list"},
        },
        {
            "ts": t0 + timedelta(minutes=5),
            "agent_id": a_c_one,
            "session_id": "csid:c_one",
            "payload": {"experiment_id": exp, "variant": "control", "exposure_surface": "onboard"},
        },
        # Sessionless wrapper row for a_c_one folds into csid:c_one
        {
            "ts": t0 + timedelta(minutes=5, seconds=1),
            "agent_id": a_c_one,
            "session_id": None,
            "payload": {"experiment_id": exp, "variant": "control", "exposure_surface": "tool_call:start_session"},
        },
        {
            "ts": t0 + timedelta(minutes=10),
            "agent_id": None,
            "session_id": "xsid:c_rep_pre",
            "payload": {"experiment_id": exp, "variant": "control", "exposure_surface": "mcp_tools_list"},
        },
        {
            "ts": t0 + timedelta(minutes=11),
            "agent_id": a_c_rep,
            "session_id": "csid:c_rep",
            "payload": {
                "experiment_id": exp,
                "variant": "control",
                "transport_session_ref": "xsid:c_rep_pre",
                "exposure_surface": "onboard",
            },
        },
        # Candidate
        {
            "ts": t0 + timedelta(minutes=15),
            "agent_id": a_t_zero,
            "session_id": "csid:t_zero",
            "payload": {"experiment_id": exp, "variant": "candidate", "exposure_surface": "onboard"},
        },
        {
            "ts": t0 + timedelta(minutes=20),
            "agent_id": a_t_miss,
            "session_id": "csid:t_miss",
            "payload": {"experiment_id": exp, "variant": "candidate", "exposure_surface": "onboard"},
        },
        # Attrition rows
        {
            "ts": t0 + timedelta(minutes=25),
            "agent_id": a_res,
            "session_id": "csid:res",
            "payload": {"experiment_id": exp, "variant": "control", "exposure_surface": "onboard"},
        },
        {
            "ts": t0 + timedelta(minutes=26),
            "agent_id": a_beam,
            "session_id": "csid:beam",
            "payload": {"experiment_id": exp, "variant": "candidate", "exposure_surface": "onboard"},
        },
        {
            "ts": t0 + timedelta(minutes=27),
            "agent_id": a_mixed,
            "session_id": "csid:mixed",
            "payload": {"experiment_id": exp, "variant": "control", "exposure_surface": "onboard"},
        },
    ]

    checkins = [
        # c_one: 1 agent_report + duplicate replay of cp-1 + 2 hook substrate_interpretation rows
        {
            "ts": t0 + timedelta(minutes=12),
            "agent_id": a_c_one,
            "session_id": "csid:c_one",
            "payload": {
                "experiment_id": exp,
                "variant": "control",
                "checkpoint_id": "cp-c1",
                "epistemic_class": "agent_report",
                "has_tool_evidence": False,
                "actionable_computed": False,
                "advice_surfaced": False,
                "effective_action": "proceed",
                "raw_action": "proceed",
            },
        },
        {
            "ts": t0 + timedelta(minutes=12, seconds=5),
            "agent_id": a_c_one,
            "session_id": "csid:c_one",
            "payload": {
                "experiment_id": exp,
                "variant": "control",
                "checkpoint_id": "cp-c1",  # duplicate checkpoint_id ignored
                "epistemic_class": "agent_report",
                "actionable_computed": False,
                "advice_surfaced": False,
            },
        },
        {
            "ts": t0 + timedelta(minutes=13),
            "agent_id": a_c_one,
            "session_id": "csid:c_one",
            "payload": {
                "experiment_id": exp,
                "variant": "control",
                "checkpoint_id": "cp-hook-1",
                "epistemic_class": "substrate_interpretation",
                "actionable_computed": False,
                "advice_surfaced": False,
            },
        },
        # c_rep: 2 check-ins (actionable advice surfaced -> request_review -> later pause)
        {
            "ts": t0 + timedelta(minutes=30),
            "agent_id": a_c_rep,
            "session_id": "csid:c_rep",
            "payload": {
                "experiment_id": exp,
                "variant": "control",
                "checkpoint_id": "cp-crep-1",
                "epistemic_class": "agent_report",
                "has_tool_evidence": True,
                "actionable_computed": True,
                "advice_surfaced": True,
                "effective_action": "proceed",
                "raw_action": "proceed",
                "sub_action": "guide",
            },
        },
        {
            "ts": t0 + timedelta(minutes=50),
            "agent_id": a_c_rep,
            "session_id": "csid:c_rep",
            "payload": {
                "experiment_id": exp,
                "variant": "control",
                "checkpoint_id": "cp-crep-2",
                "epistemic_class": "agent_report",
                "has_tool_evidence": False,
                "actionable_computed": True,
                "advice_surfaced": True,
                "effective_action": "pause",
                "raw_action": "pause",
            },
        },
        # t_miss: 2 check-ins, first has unsurfaced actionable advice -> bad outcome with no intervention
        {
            "ts": t0 + timedelta(minutes=35),
            "agent_id": a_t_miss,
            "session_id": "csid:t_miss",
            "payload": {
                "experiment_id": exp,
                "variant": "candidate",
                "checkpoint_id": "cp-tmiss-1",
                "epistemic_class": "agent_report",
                "has_tool_evidence": False,
                "actionable_computed": True,
                "advice_surfaced": False,
                "effective_action": "proceed",
                "raw_action": "pause",
            },
        },
        {
            "ts": t0 + timedelta(minutes=55),
            "agent_id": a_t_miss,
            "session_id": "csid:t_miss",
            "payload": {
                "experiment_id": exp,
                "variant": "candidate",
                "checkpoint_id": "cp-tmiss-2",
                "epistemic_class": "agent_report",
                "has_tool_evidence": False,
                "actionable_computed": False,
                "advice_surfaced": False,
                "effective_action": "proceed",
                "raw_action": "proceed",
            },
        },
        # Mixed variant drift on a_mixed -> quarantined in attrition
        {
            "ts": t0 + timedelta(minutes=40),
            "agent_id": a_mixed,
            "session_id": "csid:mixed",
            "payload": {
                "experiment_id": exp,
                "variant": "candidate",
                "checkpoint_id": "cp-mixed-1",
                "epistemic_class": "agent_report",
            },
        },
    ]

    forecasts = [
        # c_one: 1 due forecast closed by authorized successor / external verifier, 1 not-yet-due
        {
            "ts": t0 + timedelta(minutes=12),
            "agent_id": a_c_one,
            "session_id": "csid:c_one",
            "payload": {
                "experiment_id": exp,
                "variant": "control",
                "prediction_id": "pred-due-verified",
                "minted_at": (t0 + timedelta(minutes=12)).isoformat(),
                "due_at": (t0 + timedelta(hours=1, minutes=12)).isoformat(),
                "epistemic_class": "agent_report",
                "source": "advertised",
            },
        },
        {
            "ts": t0 + timedelta(hours=4, minutes=30),
            "agent_id": a_c_one,
            "session_id": "csid:c_one",
            "payload": {
                "experiment_id": exp,
                "variant": "control",
                "prediction_id": "pred-not-yet-due",
                "minted_at": (t0 + timedelta(hours=4, minutes=30)).isoformat(),
                "due_at": (t0 + timedelta(hours=5, minutes=30)).isoformat(),  # > as_of!
                "epistemic_class": "agent_report",
                "source": "advertised",
            },
        },
        # t_miss: 1 due forecast closed claim_only, 1 due forecast unresolved
        {
            "ts": t0 + timedelta(minutes=35),
            "agent_id": a_t_miss,
            "session_id": "csid:t_miss",
            "payload": {
                "experiment_id": exp,
                "variant": "candidate",
                "prediction_id": "pred-self-graded",
                "minted_at": (t0 + timedelta(minutes=35)).isoformat(),
                "due_at": (t0 + timedelta(hours=1, minutes=35)).isoformat(),
                "epistemic_class": "agent_report",
                "source": "advertised",
            },
        },
        {
            "ts": t0 + timedelta(minutes=55),
            "agent_id": a_t_miss,
            "session_id": "csid:t_miss",
            "payload": {
                "experiment_id": exp,
                "variant": "candidate",
                "prediction_id": "pred-open-expired",
                "minted_at": (t0 + timedelta(minutes=55)).isoformat(),
                "due_at": (t0 + timedelta(hours=1, minutes=55)).isoformat(),
                "epistemic_class": "agent_report",
                "source": "advertised",
            },
        },
    ]

    bindings = [
        # Closed by a successor UUID (different agent_id!) with external verification -> still binds by prediction_id!
        {
            "agent_id": str(uuid.uuid4()),
            "prediction_id": "pred-due-verified",
            "canonical_outcome_ts": t0 + timedelta(minutes=45),
            "canonical_is_bad": False,
            "canonical_detail": {"corroboration_grade": "externally_verified"},
        },
        # Early closure of pred-not-yet-due MUST NOT enter due numerator/denominator before due_at <= as_of
        {
            "agent_id": a_c_one,
            "prediction_id": "pred-not-yet-due",
            "canonical_outcome_ts": t0 + timedelta(hours=4, minutes=40),
            "canonical_is_bad": False,
            "canonical_detail": {"corroboration_grade": "tool_observed"},
        },
        # Self-graded claim_only closure
        {
            "agent_id": a_t_miss,
            "prediction_id": "pred-self-graded",
            "canonical_outcome_ts": t0 + timedelta(minutes=50),
            "canonical_is_bad": False,
            "canonical_detail": {"corroboration_grade": "claim_only"},
        },
    ]

    outcomes = [
        # c_zero: unwarned corroborated bad outcome on a zero-call session
        {
            "ts": t0 + timedelta(minutes=20),
            "agent_id": None,
            "session_id": "xsid:c_zero",
            "is_bad": True,
            "detail": {"corroboration_grade": "tool_observed"},
        },
        # t_miss: corroborated bad outcome AFTER unsurfaced advice with no intervening review/recovery
        {
            "ts": t0 + timedelta(minutes=48),
            "agent_id": a_t_miss,
            "session_id": "csid:t_miss",
            "is_bad": True,
            "detail": {"corroboration_grade": "substrate_observed"},
        },
        # Auto-checkin outcome on t_zero must NOT count as a grounded outcome record
        {
            "ts": t0 + timedelta(minutes=30),
            "agent_id": a_t_zero,
            "session_id": "csid:t_zero",
            "is_bad": False,
            "detail": {"source": "auto_checkin", "corroboration_grade": "tool_observed"},
        },
    ]

    tool_calls = [
        # c_rep intervened via request_review between advice (t0+30m) and pause (t0+50m)
        {
            "ts": t0 + timedelta(minutes=40),
            "agent_id": a_c_rep,
            "session_id": "csid:c_rep",
            "tool_name": "request_review",
            "success": True,
            "payload": {"canonical_tool": "dialectic", "action": "request"},
        },
        {
            "ts": t0 + timedelta(minutes=42),
            "agent_id": a_c_rep,
            "session_id": "csid:c_rep",
            "tool_name": "store_finding",
            "success": True,
            "payload": {"canonical_tool": "knowledge", "action": "store"},
        },
    ]

    report = compute_checkin_experiment_report(
        experiment_id=exp,
        window_start=t0,
        window_end=win_end,
        as_of=as_of,
        exposures=exposures,
        checkins=checkins,
        forecasts=forecasts,
        bindings=bindings,
        outcomes=outcomes,
        tool_calls=tool_calls,
        agents_by_id={
            a_beam: {"id": a_beam, "label": "beam-1", "spawn_reason": "dispatch_beam_harness"},
        },
        identities_by_agent={
            a_res: {"agent_id": a_res, "metadata": {"tags": ["persistent", "autonomous"]}},
        },
    )

    att = report["attrition"]
    assert att["eligible_exposed_sessions"] == 5
    assert att["mixed_variant_sessions_excluded"] == 1
    assert att["non_adopter_sessions_excluded"] == {
        "capability_tag:persistent": 1,
        "spawn_reason:dispatch_beam_harness": 1,
    }

    ctrl = report["variants"]["control"]
    assert ctrl["exposed_sessions"] == 3
    assert ctrl["zero_call_sessions"] == 1
    assert ctrl["sessions_with_checkin"] == 2
    assert ctrl["agent_checkins_total"] == 3
    assert ctrl["hook_checkins_excluded"] == 1
    assert ctrl["checkins_per_calling_session_p50"] == 1.5
    assert ctrl["within_session_repeat"] == {
        "calling_sessions": 2,
        "repeat_sessions": 1,
        "conditional_repeat_rate": 0.5,
        "unconditional_repeat_rate": round(1 / 3, 4),
    }
    assert ctrl["due_forecast_closure"] == {
        "forecasts_minted_total": 2,
        "forecasts_not_yet_due": 1,
        "due_forecasts": 1,
        "evidence_backed_closed": 1,
        "evidence_backed_closure_rate": 1.0,
        "self_graded_or_unverified_closed": 0,
        "late_closed_after_due": 0,
        "fixture_closed_excluded": 0,
        "unresolved_due": 0,
    }
    assert ctrl["missed_actionable_advice"]["unsurfaced_actionable_advice"] == 0
    assert ctrl["missed_actionable_advice"]["missed_interventions"] == 0
    assert ctrl["missed_actionable_advice"]["unwarned_adverse_sessions"] == 1
    assert ctrl["grounded_records"]["sessions_with_grounded_record"] == 2
    assert ctrl["grounded_records"]["submitted_tool_result_checkins"] == 1
    assert ctrl["grounded_records"]["sessions_with_kg_write"] == 1

    cand = report["variants"]["candidate"]
    assert cand["exposed_sessions"] == 2
    assert cand["zero_call_sessions"] == 1
    assert cand["due_forecast_closure"]["due_forecasts"] == 2
    assert cand["due_forecast_closure"]["evidence_backed_closed"] == 0
    assert cand["due_forecast_closure"]["self_graded_or_unverified_closed"] == 1
    assert cand["due_forecast_closure"]["unresolved_due"] == 1
    assert cand["missed_actionable_advice"]["unsurfaced_actionable_advice"] == 1
    assert cand["missed_actionable_advice"]["missed_interventions"] == 1
    # a_t_zero's auto_checkin outcome did NOT count as grounded; a_t_miss had 1 corroborated outcome
    assert cand["grounded_records"]["sessions_with_grounded_record"] == 1

    cmp_block = report["arm_comparisons"]["candidate_vs_control"]
    assert cmp_block["directional_flags"]["missed_interventions_up"] is True
    text = format_human_report(report)
    assert "[control]" in text and "[candidate]" in text


@pytest.mark.parametrize(
    "source, change",
    [
        ("exposures", {"experiment_varies_wording": True}),
        ("checkins", {"experiment_varies_wording": True}),
        ("exposures", {"variant": "other"}),
        ("checkins", {"variant": "other"}),
        ("forecasts", {"variant": "other"}),
    ],
)
def test_report_ignores_post_cutoff_events_before_linking_and_variant_checks(source, change):
    start = datetime(2026, 12, 5, 10, tzinfo=UTC)
    cutoff = start + timedelta(hours=1)
    row = {
        "ts": start,
        "agent_id": str(uuid.uuid4()),
        "session_id": "csid:cutoff",
        "payload": {"experiment_id": "cutoff", "variant": "control", "exposure_surface": "onboard"},
    }
    inputs = dict(
        experiment_id="cutoff", window_start=start, window_end=cutoff, as_of=cutoff,
        exposures=[row], checkins=[{**row, "ts": cutoff}], forecasts=[],
    )
    expected = compute_checkin_experiment_report(**inputs)
    assert expected["variants"]["control"]["agent_checkins_total"] == 1
    inputs[source].append({
        **row,
        "ts": cutoff + timedelta(microseconds=1),
        "payload": {**row["payload"], **change},
    })
    assert compute_checkin_experiment_report(**inputs) == expected


def test_resumed_agent_with_distinct_session_ids_counts_as_separate_sessions():
    exp = "checkin-resume-split"
    t0 = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)
    agent_uuid = str(uuid.uuid4())

    exposures = [
        {
            "ts": t0 + timedelta(minutes=1),
            "agent_id": agent_uuid,
            "session_id": "csid:session-morning",
            "payload": {"experiment_id": exp, "variant": "control", "exposure_surface": "onboard"},
        },
        {
            "ts": t0 + timedelta(hours=2),
            "agent_id": agent_uuid,
            "session_id": "csid:session-afternoon",
            "payload": {"experiment_id": exp, "variant": "control", "exposure_surface": "onboard"},
        },
    ]
    report = compute_checkin_experiment_report(
        experiment_id=exp,
        window_start=t0,
        window_end=t0 + timedelta(hours=4),
        as_of=t0 + timedelta(hours=4),
        exposures=exposures,
    )
    assert report["variants"]["control"]["exposed_sessions"] == 2
    assert report["variants"]["control"]["zero_call_sessions"] == 2


def test_fetch_and_compute_report_sql_adapter_over_mock_connection():
    t0 = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)
    agent_uuid = str(uuid.uuid4())

    cursor = MagicMock()
    cursor.__enter__.return_value = cursor
    cursor.__exit__.return_value = False
    cursor.fetchall.side_effect = [
        # audit.events
        [
            {
                "ts": t0 + timedelta(minutes=1),
                "event_id": str(uuid.uuid4()),
                "agent_id": agent_uuid,
                "session_id": "csid:s1",
                "event_type": ce.EXPOSURE_EVENT_TYPE,
                "payload": {"experiment_id": "sql-pilot", "variant": "control", "exposure_surface": "onboard"},
            }
        ],
        # core.agents
        [{"id": agent_uuid, "label": "adopter-1", "spawn_reason": None}],
        # core.identities
        [{"agent_id": agent_uuid, "metadata": {"tags": ["ephemeral"]}}],
        # audit.outcome_events
        [],
        # audit.tool_usage
        [],
    ]
    conn = MagicMock()
    conn.cursor.return_value = cursor

    report = fetch_and_compute_report(
        conn,
        experiment_id="sql-pilot",
        window_start=t0,
        window_end=t0 + timedelta(hours=1),
        as_of=t0 + timedelta(hours=1),
    )
    assert report["variants"]["control"]["exposed_sessions"] == 1
    assert report["variants"]["control"]["zero_call_sessions"] == 1


def test_onboard_with_x_session_id_and_tool_usage_does_not_duplicate_exposure(monkeypatch):
    scheduled: list[list[dict[str, Any]]] = []
    monkeypatch.setattr(
        ce, "_schedule_audit_events", lambda events, *, task_name: scheduled.append(events)
    )
    agent_uuid = str(uuid.uuid4())
    signals = SessionSignals(x_session_id="req-x-sess-99")
    token = set_session_context(session_signals=signals)
    try:
        ev1 = ce.note_onboard_exposure(
            agent_id=agent_uuid,
            minted_session_id="agent-minted-99",
            signals=signals,
        )
        assert ev1 is not None
        # Outer record_tool_usage immediately after start_session passes session_id=None
        ev2 = ce.note_dispatched_tool_exposure(
            tool_name="start_session",
            agent_id=agent_uuid,
            session_id=None,
            success=True,
        )
        assert ev2 is None
        assert len(scheduled) == 1
    finally:
        reset_session_context(token)


def test_two_force_new_sessions_sharing_mcp_transport_do_not_collapse_into_repeat():
    exp = "checkin-shared-transport"
    t0 = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)
    a1 = str(uuid.uuid4())
    a2 = str(uuid.uuid4())

    exposures = [
        {
            "ts": t0 + timedelta(seconds=10),
            "agent_id": None,
            "session_id": "mcpsid:pipe-1",
            "payload": {"experiment_id": exp, "variant": "control", "exposure_surface": "mcp_tools_list"},
        },
        {
            "ts": t0 + timedelta(minutes=1),
            "agent_id": a1,
            "session_id": "csid:s1",
            "payload": {
                "experiment_id": exp,
                "variant": "control",
                "transport_session_ref": "mcpsid:pipe-1",
                "exposure_surface": "onboard",
            },
        },
        {
            "ts": t0 + timedelta(minutes=20),
            "agent_id": a2,
            "session_id": "csid:s2",
            "payload": {
                "experiment_id": exp,
                "variant": "control",
                "transport_session_ref": "mcpsid:pipe-1",
                "exposure_surface": "onboard",
            },
        },
    ]
    checkins = [
        {
            "ts": t0 + timedelta(minutes=5),
            "agent_id": a1,
            "session_id": "csid:s1",
            "payload": {
                "experiment_id": exp,
                "variant": "control",
                "checkpoint_id": "cp-s1",
                "epistemic_class": "agent_report",
            },
        },
        {
            "ts": t0 + timedelta(minutes=25),
            "agent_id": a2,
            "session_id": "csid:s2",
            "payload": {
                "experiment_id": exp,
                "variant": "control",
                "checkpoint_id": "cp-s2",
                "epistemic_class": "agent_report",
            },
        },
    ]
    report = compute_checkin_experiment_report(
        experiment_id=exp,
        window_start=t0,
        window_end=t0 + timedelta(hours=1),
        as_of=t0 + timedelta(hours=1),
        exposures=exposures,
        checkins=checkins,
    )
    ctrl = report["variants"]["control"]
    assert ctrl["exposed_sessions"] == 2
    assert ctrl["sessions_with_checkin"] == 2
    assert ctrl["within_session_repeat"]["repeat_sessions"] == 0


def test_due_forecast_partition_invariant_and_as_of_binding_cutoff():
    exp = "checkin-forecast-invariant"
    t0 = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)
    as_of = t0 + timedelta(hours=2)
    agent_uuid = str(uuid.uuid4())

    exposures = [
        {
            "ts": t0 + timedelta(minutes=1),
            "agent_id": agent_uuid,
            "session_id": "csid:s1",
            "payload": {"experiment_id": exp, "variant": "control", "exposure_surface": "onboard"},
        }
    ]
    forecasts = [
        {
            "ts": t0 + timedelta(minutes=5),
            "agent_id": agent_uuid,
            "session_id": "csid:s1",
            "payload": {
                "experiment_id": exp,
                "variant": "control",
                "prediction_id": pid,
                "minted_at": (t0 + timedelta(minutes=5)).isoformat(),
                "due_at": (t0 + timedelta(hours=1)).isoformat(),
                "epistemic_class": "agent_report",
                "source": "advertised",
            },
        }
        for pid in ("p-ev", "p-self", "p-late", "p-after-asof", "p-fixture")
    ]
    bindings = [
        {
            "agent_id": agent_uuid,
            "prediction_id": "p-ev",
            "canonical_outcome_ts": t0 + timedelta(minutes=30),
            "canonical_is_bad": False,
            "canonical_detail": {"corroboration_grade": "tool_observed"},
        },
        {
            "agent_id": agent_uuid,
            "prediction_id": "p-self",
            "canonical_outcome_ts": t0 + timedelta(minutes=40),
            "canonical_is_bad": False,
            "canonical_detail": {"corroboration_grade": "claim_only"},
        },
        {
            "agent_id": agent_uuid,
            "prediction_id": "p-late",
            "canonical_outcome_ts": t0 + timedelta(hours=1, minutes=30),  # > due_at, <= as_of
            "canonical_is_bad": False,
            "canonical_detail": {"corroboration_grade": "tool_observed"},
        },
        {
            "agent_id": agent_uuid,
            "prediction_id": "p-after-asof",
            "canonical_outcome_ts": t0 + timedelta(hours=2, minutes=30),  # > as_of -> unresolved at as_of!
            "canonical_is_bad": False,
            "canonical_detail": {"corroboration_grade": "tool_observed"},
        },
        {
            "agent_id": agent_uuid,
            "prediction_id": "p-fixture",
            "canonical_outcome_ts": t0 + timedelta(minutes=25),
            "canonical_is_bad": False,
            "canonical_detail": {"synthetic_calibration_fixture": True},
        },
    ]
    report = compute_checkin_experiment_report(
        experiment_id=exp,
        window_start=t0,
        window_end=t0 + timedelta(hours=1, minutes=30),
        as_of=as_of,
        exposures=exposures,
        forecasts=forecasts,
        bindings=bindings,
    )
    dfc = report["variants"]["control"]["due_forecast_closure"]
    assert dfc == {
        "forecasts_minted_total": 4,
        "forecasts_not_yet_due": 0,
        "due_forecasts": 4,
        "evidence_backed_closed": 1,
        "evidence_backed_closure_rate": 0.25,
        "self_graded_or_unverified_closed": 1,
        "late_closed_after_due": 1,
        "fixture_closed_excluded": 1,
        "unresolved_due": 1,
    }
    assert dfc["due_forecasts"] == (
        dfc["evidence_backed_closed"]
        + dfc["self_graded_or_unverified_closed"]
        + dfc["late_closed_after_due"]
        + dfc["unresolved_due"]
    )


def test_fleet_neutrality_renaming_agent_label_never_changes_cohort_eligibility():
    exp = "checkin-fleet-neutral"
    t0 = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)
    agent_uuid = str(uuid.uuid4())
    exposures = [
        {
            "ts": t0 + timedelta(minutes=1),
            "agent_id": agent_uuid,
            "session_id": "csid:s1",
            "payload": {"experiment_id": exp, "variant": "control", "exposure_surface": "onboard"},
        }
    ]
    for label in ("ordinary-worker", "canary_probe", "operator_shell", "scheduled-agent", "resident-alpha"):
        rep = compute_checkin_experiment_report(
            experiment_id=exp,
            window_start=t0,
            window_end=t0 + timedelta(hours=1),
            as_of=t0 + timedelta(hours=1),
            exposures=exposures,
            agents_by_id={agent_uuid: {"id": agent_uuid, "label": label, "spawn_reason": None}},
            identities_by_agent={agent_uuid: {"agent_id": agent_uuid, "metadata": {"tags": ["ephemeral"]}}},
        )
        assert rep["attrition"]["eligible_exposed_sessions"] == 1
        assert rep["attrition"]["non_adopter_sessions_excluded"] == {}


def test_assignment_continuity_survives_cache_loss_and_server_restart_with_new_transport(
    monkeypatch, tmp_path
):
    ledger_file = tmp_path / "checkin_experiment_state.jsonl"
    monkeypatch.setenv("UNITARES_CHECKIN_EXPERIMENT_STATE_FILE", str(ledger_file))

    # Case A (Codex repro): onboard with X-Session-ID (no prior tools/list), wipe
    # in-memory state AND even delete ledger, then call without X-Session-ID.
    for i in range(40):
        aid = str(uuid.UUID(int=10_000 + i))
        csid = f"agent-session-{i}"
        onboard_assign = ce.resolve_session_assignment(
            agent_id=aid,
            minted_session_id=csid,
            signals=SessionSignals(x_session_id=f"x-hdr-{i}"),
        )
        assert onboard_assign is not None
        ce.reset_experiment_state_for_tests()
        ledger_file.unlink(missing_ok=True)
        after_wipe = ce.resolve_session_assignment(agent_id=aid, session_id=csid)
        assert after_wipe is not None
        assert after_wipe.variant == onboard_assign.variant
        assert after_wipe.assignment_key == onboard_assign.assignment_key

    # Case B (Claude repro): tools/list on Mcp-Session-Id X -> onboard -> restart
    # (clear RAM) -> reconnect on NEW Mcp-Session-Id Y (calling tools/list on Y,
    # then sync_state with same client_session_id). Must keep original arm across
    # dozens of random draws so accidental 50% agreement cannot pass by luck.
    for i in range(40):
        aid = str(uuid.UUID(int=20_000 + i))
        csid = f"agent-reconnect-{i}"
        sig_x = SessionSignals(mcp_session_id=f"mcp-old-{i}")
        pre_list = ce.resolve_session_assignment(signals=sig_x)
        assert pre_list is not None
        onboard_x = ce.resolve_session_assignment(
            agent_id=aid, minted_session_id=csid, signals=sig_x
        )
        assert onboard_x is not None
        assert onboard_x.variant == pre_list.variant

        # Simulate full server restart (all in-memory caches cleared; ledger kept)
        ce.reset_experiment_state_for_tests()

        sig_y = SessionSignals(mcp_session_id=f"mcp-new-{i}")
        # Client reconnect handshake lists tools on new transport Y
        _ = ce.resolve_session_assignment(signals=sig_y)
        # Subsequent call for existing session S1 over new transport Y
        resumed = ce.resolve_session_assignment(
            agent_id=aid, session_id=csid, signals=sig_y
        )
        assert resumed is not None
        assert resumed.variant == pre_list.variant
        assert resumed.assignment_key == pre_list.assignment_key
        # Sessionless call for aid also recovers the exact arm across restart
        sessionless = ce.resolve_session_assignment(agent_id=aid)
        assert sessionless is not None
        assert sessionless.variant == pre_list.variant


def test_earlier_or_unmatched_session_outcomes_never_contaminate_later_exposed_session():
    exp = "checkin-session-boundary"
    t0 = datetime(2026, 12, 5, 0, 0, tzinfo=UTC)
    agent_uuid = str(uuid.uuid4())

    # Exposure of new session starts at 01:00
    exposures = [
        {
            "ts": t0 + timedelta(hours=1),
            "agent_id": agent_uuid,
            "session_id": "csid:new-session",
            "payload": {"experiment_id": exp, "variant": "control", "exposure_surface": "onboard"},
        }
    ]
    outcomes = [
        # Old session bad outcome at 00:10 with unmatched explicit session_id
        {
            "ts": t0 + timedelta(minutes=10),
            "agent_id": agent_uuid,
            "session_id": "csid:old-session",
            "is_bad": True,
            "detail": {"corroboration_grade": "tool_observed"},
        },
        # Sessionless bad outcome at 00:20 BEFORE the 01:00 exposure
        {
            "ts": t0 + timedelta(minutes=20),
            "agent_id": agent_uuid,
            "session_id": None,
            "is_bad": True,
            "detail": {"corroboration_grade": "tool_observed"},
        },
        # Concurrent other-session bad outcome at 01:30 with foreign session_id
        {
            "ts": t0 + timedelta(hours=1, minutes=30),
            "agent_id": agent_uuid,
            "session_id": "csid:foreign-session",
            "is_bad": True,
            "detail": {"corroboration_grade": "tool_observed"},
        },
    ]
    report = compute_checkin_experiment_report(
        experiment_id=exp,
        window_start=t0,
        window_end=t0 + timedelta(hours=2),
        as_of=t0 + timedelta(hours=2),
        exposures=exposures,
        outcomes=outcomes,
    )
    ctrl = report["variants"]["control"]
    assert ctrl["exposed_sessions"] == 1
    assert ctrl["missed_actionable_advice"]["unwarned_adverse_sessions"] == 0
    assert ctrl["grounded_records"]["grounded_outcome_records"] == 0
    assert ctrl["grounded_records"]["sessions_with_grounded_record"] == 0


def test_direct_get_governance_metrics_counts_as_intervention_after_advice():
    exp = "checkin-direct-metrics-intervention"
    t0 = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)
    agent_uuid = str(uuid.uuid4())

    exposures = [
        {
            "ts": t0 + timedelta(minutes=1),
            "agent_id": agent_uuid,
            "session_id": "csid:s1",
            "payload": {"experiment_id": exp, "variant": "control", "exposure_surface": "onboard"},
        }
    ]
    checkins = [
        {
            "ts": t0 + timedelta(minutes=10),
            "agent_id": agent_uuid,
            "session_id": "csid:s1",
            "payload": {
                "experiment_id": exp,
                "variant": "control",
                "checkpoint_id": "cp-1",
                "epistemic_class": "agent_report",
                "actionable_computed": True,
                "advice_surfaced": True,
                "effective_action": "proceed",
                "raw_action": "proceed",
                "sub_action": "guide",
            },
        },
        {
            "ts": t0 + timedelta(minutes=30),
            "agent_id": agent_uuid,
            "session_id": "csid:s1",
            "payload": {
                "experiment_id": exp,
                "variant": "control",
                "checkpoint_id": "cp-2",
                "epistemic_class": "agent_report",
                "actionable_computed": True,
                "advice_surfaced": True,
                "effective_action": "pause",
                "raw_action": "pause",
            },
        },
    ]
    # Direct canonical call to get_governance_metrics has empty payload (no canonical_tool key)
    tool_calls = [
        {
            "ts": t0 + timedelta(minutes=20),
            "agent_id": agent_uuid,
            "session_id": "csid:s1",
            "tool_name": "get_governance_metrics",
            "success": True,
            "payload": {},
        }
    ]
    report = compute_checkin_experiment_report(
        experiment_id=exp,
        window_start=t0,
        window_end=t0 + timedelta(hours=1),
        as_of=t0 + timedelta(hours=1),
        exposures=exposures,
        checkins=checkins,
        tool_calls=tool_calls,
    )
    ctrl = report["variants"]["control"]
    assert ctrl["missed_actionable_advice"]["sessions_with_actionable_advice"] == 1
    assert ctrl["missed_actionable_advice"]["missed_interventions"] == 0


@pytest.mark.asyncio
async def test_exposure_dedup_commits_only_after_db_persistence_succeeds(monkeypatch, tmp_path):
    ledger_file = tmp_path / "exposure_commit_state.jsonl"
    monkeypatch.setenv("UNITARES_CHECKIN_EXPERIMENT_STATE_FILE", str(ledger_file))

    agent_uuid = str(uuid.uuid4())
    assign = ce.resolve_session_assignment(agent_id=agent_uuid, minted_session_id="agent-s-db")
    assert assign is not None

    # 1. Prepare exposure and simulate failed DB write (returns False)
    ev1 = ce.prepare_exposure_event(assign, exposure_surface="onboard")
    assert ev1 is not None
    down_db = SimpleNamespace(_pool=object(), append_audit_event=AsyncMock(return_value=False))
    monkeypatch.setattr("src.db.get_db", lambda: down_db)
    assert await ce.persist_experiment_audit_events([ev1]) is False

    # Reservation was released -> retry emits the exposure event again!
    ev2 = ce.prepare_exposure_event(assign, exposure_surface="tool_call:sync_state")
    assert ev2 is not None

    # Even after simulated restart before any successful DB write, exposure is NOT suppressed
    ce.reset_experiment_state_for_tests()
    assign_after = ce.resolve_session_assignment(agent_id=agent_uuid, session_id="agent-s-db")
    assert assign_after is not None
    ev3 = ce.prepare_exposure_event(assign_after, exposure_surface="tool_call:sync_state")
    assert ev3 is not None

    # 2. Now DB write succeeds -> exposure commits to RAM and durable ledger
    up_db = SimpleNamespace(_pool=object(), append_audit_event=AsyncMock(return_value=True))
    monkeypatch.setattr("src.db.get_db", lambda: up_db)
    assert await ce.persist_experiment_audit_events([ev3]) is True

    # Subsequent exposure on same session/transport is deduplicated, even across restart
    assert ce.prepare_exposure_event(assign_after, exposure_surface="tool_call:sync_state") is None
    ce.reset_experiment_state_for_tests()
    assign_reloaded = ce.resolve_session_assignment(agent_id=agent_uuid, session_id="agent-s-db")
    assert assign_reloaded is not None
    assert ce.prepare_exposure_event(assign_reloaded, exposure_surface="tool_call:sync_state") is None


@pytest.mark.asyncio
async def test_reconnecting_session_on_new_mcp_transport_links_transport_without_phantom_session(
    monkeypatch,
):
    persisted_rows: list[dict[str, Any]] = []

    async def _append(audit_ev):
        persisted_rows.append(
            {
                "ts": audit_ev.ts,
                "event_id": audit_ev.event_id,
                "event_type": audit_ev.event_type,
                "agent_id": audit_ev.agent_id,
                "session_id": audit_ev.session_id,
                "payload": audit_ev.payload,
            }
        )
        return True

    live_db = SimpleNamespace(_pool=object(), append_audit_event=_append)
    monkeypatch.setattr("src.db.get_db", lambda: live_db)
    # Fixed-wording stage (Step 2 / Step 4): reconnecting across opposite arms
    # serves identical wording so no mixed-wording drift occurs.
    monkeypatch.setenv("UNITARES_CHECKIN_EXPERIMENT_ID", ce.STEP2_EXPERIMENT_ID)
    monkeypatch.setenv("UNITARES_CHECKIN_EXPERIMENT_VARIANTS", ce.STEP2_VARIANT_SPEC)

    t0 = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)
    # Pick two MCP transport IDs that hash to DIFFERENT arms so we exercise cross-arm reconnect!
    sig_old = SessionSignals(mcp_session_id="mcp-conn-alpha-1")
    a_old = ce.resolve_session_assignment(signals=sig_old)
    assert a_old is not None
    for idx in range(100):
        candidate_sig = SessionSignals(mcp_session_id=f"mcp-conn-beta-{idx}")
        tref = ce.transport_session_digest(candidate_sig)
        spec = ce.assign_checkin_variant(
            a_old.experiment_id, f"transport:{tref}", ce.resolve_experiment_config().variants
        )
        if spec.name != a_old.variant:
            sig_new = candidate_sig
            break
    else:  # pragma: no cover
        raise AssertionError("could not find opposite-arm transport id")

    agent_uuid = str(uuid.uuid4())
    csid = "agent-reconnect-session-1"

    # Initial connection: tools/list + onboard on sig_old
    ev_list_1 = ce.prepare_exposure_event(a_old, exposure_surface="mcp_tools_list", now=t0 + timedelta(seconds=5))
    a_onboard = ce.resolve_session_assignment(agent_id=agent_uuid, minted_session_id=csid, signals=sig_old)
    assert a_onboard is not None
    ev_onboard = ce.prepare_exposure_event(a_onboard, exposure_surface="onboard", now=t0 + timedelta(seconds=10))
    assert ev_list_1 is not None and ev_onboard is not None
    await ce.persist_experiment_audit_events([ev_list_1, ev_onboard])

    # Reconnect on sig_new: MCP transport lists tools BEFORE client_session_id is sent,
    # then resumes existing client_session_id on sig_new
    a_new_list = ce.resolve_session_assignment(signals=sig_new)
    assert a_new_list is not None
    assert a_new_list.variant != a_onboard.variant
    ev_list_2 = ce.prepare_exposure_event(a_new_list, exposure_surface="mcp_tools_list", now=t0 + timedelta(minutes=10))
    assert ev_list_2 is not None

    a_resumed = ce.resolve_session_assignment(agent_id=agent_uuid, session_id=csid, signals=sig_new)
    assert a_resumed is not None
    assert a_resumed.variant == a_onboard.variant
    ev_link = ce.prepare_exposure_event(a_resumed, exposure_surface="tool_call:sync_state", now=t0 + timedelta(minutes=11))
    # Transport-link exposure MUST be emitted so sig_new folds into the resumed session!
    assert ev_link is not None
    await ce.persist_experiment_audit_events([ev_list_2, ev_link])

    exposures = [r for r in persisted_rows if r["event_type"] == ce.EXPOSURE_EVENT_TYPE]
    report = compute_checkin_experiment_report(
        experiment_id=a_onboard.experiment_id,
        window_start=t0,
        window_end=t0 + timedelta(hours=1),
        as_of=t0 + timedelta(hours=1),
        exposures=exposures,
    )
    assert report["attrition"]["total_linked_sessions_seen"] == 1
    assert report["attrition"]["eligible_exposed_sessions"] == 1
    assert report["attrition"]["mixed_variant_sessions_excluded"] == 0
    assert list(report["variants"].keys()) == [a_onboard.variant]
    assert report["variants"][a_onboard.variant]["exposed_sessions"] == 1


def test_first_checkin_forecast_not_dropped_by_exposure_timestamp_ordering(monkeypatch):
    monkeypatch.setenv("UNITARES_CHECKIN_EXPERIMENT_ID", ce.STEP2_EXPERIMENT_ID)
    monkeypatch.setenv("UNITARES_CHECKIN_EXPERIMENT_VARIANTS", ce.STEP2_VARIANT_SPEC)
    t0 = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)
    agent_uuid = str(uuid.uuid4())
    minted_epoch = (t0 + timedelta(minutes=5)).timestamp()
    monitor = SimpleNamespace(
        _last_prediction_id="pred-first-call",
        _prediction_ttl_seconds=1800.0,
        _open_predictions={"pred-first-call": {"created_at_epoch": minted_epoch}},
    )
    ctx = SimpleNamespace(
        agent_uuid=agent_uuid,
        agent_id="adopter-first",
        arguments={"client_session_id": "agent-first-forecast"},
        epistemic_class="agent_report",
        checkpoint_receipt=SimpleNamespace(checkpoint_id="cp-first-1", replayed=False),
        checkpoint_attempt_id="att-first-1",
        result=_sample_update_payload(),
        response_data=_sample_update_payload(),
        monitor=monitor,
    )
    pending = ce.build_pending_checkin_observation(ctx)
    assert pending is not None
    # prepare_checkin_events runs 50ms AFTER prediction_minted_at
    events = ce.prepare_checkin_events(
        pending,
        invoked_tool="sync_state",
        final_result={
            "schema": "sync_state.receipt.v1",
            "action": "proceed",
            "sub_action": "approve",
            "prediction_id": "pred-first-call",
        },
        now=t0 + timedelta(minutes=5, milliseconds=50),
    )
    exposures = [e for e in events if e["event_type"] == ce.EXPOSURE_EVENT_TYPE]
    checkins = [e for e in events if e["event_type"] == ce.CHECKIN_EVENT_TYPE]
    forecasts = [e for e in events if e["event_type"] == ce.FORECAST_EVENT_TYPE]
    assert len(exposures) == 1 and len(checkins) == 1 and len(forecasts) == 1
    assert exposures[0]["ts"] <= forecasts[0]["ts"]

    report = compute_checkin_experiment_report(
        experiment_id=exposures[0]["payload"]["experiment_id"],
        window_start=t0,
        window_end=t0 + timedelta(hours=1),
        as_of=t0 + timedelta(hours=2),
        exposures=exposures,
        checkins=checkins,
        forecasts=forecasts,
    )
    assert report["attrition"]["pre_window_or_unlinked_events_excluded"] == 0
    arm = next(iter(report["variants"].values()))
    assert arm["due_forecast_closure"]["due_forecasts"] == 1
    assert arm["due_forecast_closure"]["unresolved_due"] == 1


def test_inherited_assignment_survives_self_keyed_lru_eviction_and_compaction(
    monkeypatch, tmp_path
):
    ledger_file = tmp_path / "compact_state.jsonl"
    monkeypatch.setenv("UNITARES_CHECKIN_EXPERIMENT_STATE_FILE", str(ledger_file))
    monkeypatch.setattr(ce, "_ASSIGNMENT_CACHE_MAX", 8)
    monkeypatch.setattr(ce, "_LEDGER_COMPACT_BYTES", 256)

    sig = SessionSignals(mcp_session_id="mcp-seed-transport")
    pre = ce.resolve_session_assignment(signals=sig)
    assert pre is not None
    aid = str(uuid.uuid4())
    csid = "agent-inherited-keep"
    onb = ce.resolve_session_assignment(agent_id=aid, minted_session_id=csid, signals=sig)
    assert onb is not None and onb.variant == pre.variant

    # Churn > _ASSIGNMENT_CACHE_MAX self-keyed transport sessions + force compaction
    for idx in range(30):
        ce.resolve_session_assignment(signals=SessionSignals(mcp_session_id=f"churn-{idx}"))

    # Simulate restart after compaction + self-keyed LRU eviction
    ce.reset_experiment_state_for_tests()
    recovered = ce.resolve_session_assignment(agent_id=aid, session_id=csid)
    assert recovered is not None
    assert recovered.variant == pre.variant
    assert recovered.assignment_key == pre.assignment_key


def test_server_injected_and_transport_header_tool_calls_attach_to_session():
    exp = "checkin-injected-sid-join"
    t0 = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)
    a_rest = str(uuid.uuid4())
    a_mcp = str(uuid.uuid4())
    mcp_tref = ce.transport_session_digest(SessionSignals(mcp_session_id="raw-mcp-77"))
    assert mcp_tref is not None

    exposures = [
        # REST session exposed with minted csid, subsequent REST calls omit client_session_id
        {
            "ts": t0 + timedelta(minutes=1),
            "agent_id": a_rest,
            "session_id": "csid:rest-minted",
            "payload": {"experiment_id": exp, "variant": "control", "exposure_surface": "onboard"},
        },
        # MCP session exposed via Mcp-Session-Id digest
        {
            "ts": t0 + timedelta(minutes=2),
            "agent_id": a_mcp,
            "session_id": mcp_tref,
            "payload": {
                "experiment_id": exp,
                "variant": "control",
                "transport_session_ref": mcp_tref,
                "exposure_surface": "mcp_tools_list",
            },
        },
    ]
    checkins = [
        {
            "ts": t0 + timedelta(minutes=5),
            "agent_id": a_rest,
            "session_id": "csid:rest-minted",
            "payload": {
                "experiment_id": exp,
                "variant": "control",
                "checkpoint_id": "cp-rest-1",
                "epistemic_class": "agent_report",
                "actionable_computed": True,
                "advice_surfaced": True,
                "effective_action": "proceed",
                "raw_action": "proceed",
                "sub_action": "guide",
            },
        },
        {
            "ts": t0 + timedelta(minutes=25),
            "agent_id": a_rest,
            "session_id": "csid:rest-minted",
            "payload": {
                "experiment_id": exp,
                "variant": "control",
                "checkpoint_id": "cp-rest-2",
                "epistemic_class": "agent_report",
                "actionable_computed": True,
                "advice_surfaced": True,
                "effective_action": "pause",
                "raw_action": "pause",
            },
        },
    ]
    tool_calls = [
        # Real REST _extract_client_session_id format f"http:{host}:{str(uuid4())[:12]}"
        # (including hyphen at index 8 AND unbracketed IPv6 ::1!)
        {
            "ts": t0 + timedelta(minutes=12),
            "agent_id": a_rest,
            "session_id": f"http:127.0.0.1:{str(uuid.uuid4())[:12]}",
            "tool_name": "consult",
            "success": True,
            "payload": {"purpose": "critique"},
        },
        # IPv6 http fallback + IPv6 ip_ua_fingerprint -> attaches via a_rest!
        {
            "ts": t0 + timedelta(minutes=15),
            "agent_id": a_rest,
            "session_id": f"http:::1:{str(uuid.uuid4())[:12]}",
            "tool_name": "store_finding",
            "success": True,
            "payload": {"canonical_tool": "knowledge", "action": "store"},
        },
        {
            "ts": t0 + timedelta(minutes=16),
            "agent_id": a_rest,
            "session_id": "::1:deadbe:0123abcd",
            "tool_name": "get_governance_metrics",
            "success": True,
            "payload": {},
        },
        # MCP derive_session_key recorded mcp:<raw> -> matches mcpsid:<digest>!
        {
            "ts": t0 + timedelta(minutes=18),
            "agent_id": None,
            "session_id": "mcp:raw-mcp-77",
            "tool_name": "store_finding",
            "success": True,
            "payload": {"canonical_tool": "knowledge", "action": "store"},
        },
    ]
    report = compute_checkin_experiment_report(
        experiment_id=exp,
        window_start=t0,
        window_end=t0 + timedelta(hours=1),
        as_of=t0 + timedelta(hours=1),
        exposures=exposures,
        checkins=checkins,
        tool_calls=tool_calls,
    )
    ctrl = report["variants"]["control"]
    assert ctrl["missed_actionable_advice"]["missed_interventions"] == 0
    assert ctrl["grounded_records"]["sessions_with_kg_write"] == 2


def test_self_reported_recent_tool_results_do_not_inflate_grounded_records(monkeypatch):
    monkeypatch.setenv("UNITARES_CHECKIN_EXPERIMENT_ID", ce.STEP2_EXPERIMENT_ID)
    monkeypatch.setenv("UNITARES_CHECKIN_EXPERIMENT_VARIANTS", ce.STEP2_VARIANT_SPEC)
    agent_uuid = str(uuid.uuid4())
    ctx = SimpleNamespace(
        agent_uuid=agent_uuid,
        agent_id="adopter-unverified",
        arguments={
            "client_session_id": "agent-self-report",
            "recent_tool_results": [{"tool": "pytest", "exit_code": 0}],
        },
        epistemic_class="agent_report",
        checkpoint_receipt=SimpleNamespace(checkpoint_id="cp-sr-1", replayed=False),
        checkpoint_attempt_id="att-sr-1",
        result={**_sample_update_payload(), "evidence_status": "ignored:flag_off"},
        response_data=_sample_update_payload(),
        monitor=None,
    )
    pending = ce.build_pending_checkin_observation(ctx)
    assert pending is not None
    assert pending.submitted_tool_results is True
    assert pending.tool_results_recorded is False

    t0 = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)
    events = ce.prepare_checkin_events(
        pending,
        invoked_tool="sync_state",
        final_result={"schema": "sync_state.receipt.v1", "action": "proceed", "sub_action": "approve"},
        now=t0 + timedelta(minutes=2),
    )
    exposures = [e for e in events if e["event_type"] == ce.EXPOSURE_EVENT_TYPE]
    checkins = [e for e in events if e["event_type"] == ce.CHECKIN_EVENT_TYPE]
    report = compute_checkin_experiment_report(
        experiment_id=exposures[0]["payload"]["experiment_id"],
        window_start=t0,
        window_end=t0 + timedelta(hours=1),
        as_of=t0 + timedelta(hours=1),
        exposures=exposures,
        checkins=checkins,
    )
    arm = next(iter(report["variants"].values()))
    assert arm["grounded_records"]["submitted_tool_result_checkins"] == 1
    assert arm["grounded_records"]["sessions_with_grounded_record"] == 0
    assert arm["grounded_records"]["grounded_record_session_rate"] == 0.0


def test_early_intervention_does_not_mask_subsequent_missed_intervention():
    exp = "checkin-multi-episode-advice"
    t0 = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)
    agent_uuid = str(uuid.uuid4())

    exposures = [
        {
            "ts": t0 + timedelta(minutes=1),
            "agent_id": agent_uuid,
            "session_id": "csid:s1",
            "payload": {"experiment_id": exp, "variant": "control", "exposure_surface": "onboard"},
        }
    ]
    # Episode 1: advice (t+10m) -> verify (t+15m) -> pause (t+20m) [intervened]
    # Episode 2: advice (t+30m) -> NO verify -> pause (t+40m) [MISSED!]
    checkins = [
        {
            "ts": t0 + timedelta(minutes=10),
            "agent_id": agent_uuid,
            "session_id": "csid:s1",
            "payload": {
                "experiment_id": exp,
                "variant": "control",
                "checkpoint_id": "cp-1",
                "epistemic_class": "agent_report",
                "actionable_computed": True,
                "advice_surfaced": True,
                "effective_action": "proceed",
                "raw_action": "proceed",
                "sub_action": "guide",
            },
        },
        {
            "ts": t0 + timedelta(minutes=20),
            "agent_id": agent_uuid,
            "session_id": "csid:s1",
            "payload": {
                "experiment_id": exp,
                "variant": "control",
                "checkpoint_id": "cp-2",
                "epistemic_class": "agent_report",
                "actionable_computed": True,
                "advice_surfaced": True,
                "effective_action": "pause",
                "raw_action": "pause",
            },
        },
        {
            "ts": t0 + timedelta(minutes=30),
            "agent_id": agent_uuid,
            "session_id": "csid:s1",
            "payload": {
                "experiment_id": exp,
                "variant": "control",
                "checkpoint_id": "cp-3",
                "epistemic_class": "agent_report",
                "actionable_computed": True,
                "advice_surfaced": True,
                "effective_action": "proceed",
                "raw_action": "proceed",
                "sub_action": "guide",
            },
        },
        {
            "ts": t0 + timedelta(minutes=40),
            "agent_id": agent_uuid,
            "session_id": "csid:s1",
            "payload": {
                "experiment_id": exp,
                "variant": "control",
                "checkpoint_id": "cp-4",
                "epistemic_class": "agent_report",
                "actionable_computed": True,
                "advice_surfaced": True,
                "effective_action": "pause",
                "raw_action": "pause",
            },
        },
    ]
    tool_calls = [
        {
            "ts": t0 + timedelta(minutes=15),
            "agent_id": agent_uuid,
            "session_id": "csid:s1",
            "tool_name": "check_working_state",
            "success": True,
            "payload": {},
        }
    ]
    report = compute_checkin_experiment_report(
        experiment_id=exp,
        window_start=t0,
        window_end=t0 + timedelta(hours=1),
        as_of=t0 + timedelta(hours=1),
        exposures=exposures,
        checkins=checkins,
        tool_calls=tool_calls,
    )
    assert report["variants"]["control"]["missed_actionable_advice"]["missed_interventions"] == 1


def test_ledger_compaction_growth_guard_prevents_back_to_back_rewrite_thrash(
    monkeypatch, tmp_path
):
    ledger_file = tmp_path / "no_thrash.jsonl"
    monkeypatch.setenv("UNITARES_CHECKIN_EXPERIMENT_STATE_FILE", str(ledger_file))
    monkeypatch.setattr(ce, "_LEDGER_COMPACT_BYTES", 300)
    monkeypatch.setattr(ce, "_LEDGER_MIN_GROWTH_FOR_COMPACT", 600)

    snapshots_taken = 0
    orig_snap = ce._snapshot_for_compaction

    def _counted_snap():
        nonlocal snapshots_taken
        snapshots_taken += 1
        return orig_snap()

    monkeypatch.setattr(ce, "_snapshot_for_compaction", _counted_snap)

    # Grow past 600B (~3-4 records at ~185B each) so first compaction fires once,
    # then verify subsequent writes below the 600B growth guard do NOT re-compact
    # even though the compacted file itself remains > 300B.
    for idx in range(4):
        ce.resolve_session_assignment(signals=SessionSignals(mcp_session_id=f"thrash-{idx}"))
    assert snapshots_taken == 1
    ce.resolve_session_assignment(signals=SessionSignals(mcp_session_id="thrash-after"))
    assert snapshots_taken == 1


@pytest.mark.asyncio
async def test_sync_no_event_loop_releases_inflight_reservation_so_later_async_call_emits(
    monkeypatch,
):
    import threading

    agent_uuid = str(uuid.uuid4())
    csid = "agent-sync-thread-1"

    def _sync_worker_call():
        # No event loop in this thread -> _schedule_audit_events cannot persist,
        # so it MUST release _INFLIGHT_EXPOSURES rather than leaking it!
        ce.note_onboard_exposure(agent_id=agent_uuid, minted_session_id=csid)

    worker = threading.Thread(target=_sync_worker_call)
    worker.start()
    worker.join()
    assert len(ce._INFLIGHT_EXPOSURES) == 0
    assert len(ce._RECORDED_EXPOSURES) == 0

    # Subsequent call on an active event loop still emits and persists the exposure!
    live_db = SimpleNamespace(_pool=object(), append_audit_event=AsyncMock(return_value=True))
    monkeypatch.setattr("src.db.get_db", lambda: live_db)
    ev = ce.note_dispatched_tool_exposure(
        tool_name="check_working_state",
        agent_id=agent_uuid,
        session_id=csid,
        success=True,
    )
    assert ev is not None
    await asyncio.sleep(0)
    live_db.append_audit_event.assert_awaited_once()
    assert len(ce._RECORDED_EXPOSURES) == 1


@pytest.mark.asyncio
async def test_mcp_transport_context_with_raw_x_session_id_does_not_double_count_discovery(
    monkeypatch,
):
    persisted: list[dict[str, Any]] = []

    async def _append(audit_ev):
        persisted.append(
            {
                "ts": audit_ev.ts,
                "event_id": audit_ev.event_id,
                "event_type": audit_ev.event_type,
                "agent_id": audit_ev.agent_id,
                "session_id": audit_ev.session_id,
                "payload": audit_ev.payload,
            }
        )
        return True

    live_db = SimpleNamespace(_pool=object(), append_audit_event=_append)
    monkeypatch.setattr("src.db.get_db", lambda: live_db)
    # Fixed-wording stage (Step 2 / Step 4): reconnecting across opposite arms
    # serves identical wording so no mixed-wording drift occurs.
    monkeypatch.setenv("UNITARES_CHECKIN_EXPERIMENT_ID", ce.STEP2_EXPERIMENT_ID)
    monkeypatch.setenv("UNITARES_CHECKIN_EXPERIMENT_VARIANTS", ce.STEP2_VARIANT_SPEC)

    t0 = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)
    raw_x_sid = "mcp-header-x-session-42"
    signals = SessionSignals(
        x_session_id=raw_x_sid,
        x_client_id="claude-code",
        ip_ua_fingerprint="127.0.0.1:deadbe",
        transport="mcp",
    )
    # Mirror src/services/mcp_transport_service.py:472-476 verbatim!
    sig_tok = set_session_signals(signals)
    ctx_tok = set_session_context(
        session_key="127.0.0.1:deadbe",
        client_session_id=raw_x_sid,
    )
    try:
        ev_disc = ce.record_surface_listing_exposure(
            "mcp_tools_list",
            listed_names=["start_session", "sync_state"],
            signals=signals,
        )
        assert ev_disc is not None
        assert ev_disc["session_id"].startswith("xsid:")
        assert raw_x_sid not in json.dumps(ev_disc, default=str)
        await asyncio.sleep(0)

        agent_uuid = str(uuid.uuid4())
        ev_onb = ce.note_onboard_exposure(
            agent_id=agent_uuid,
            minted_session_id="agent-minted-from-mcp",
            signals=signals,
        )
        assert ev_onb is not None
        await asyncio.sleep(0)
    finally:
        reset_session_context(ctx_tok)
        reset_session_signals(sig_tok)

    for row in persisted:
        row["ts"] = t0 + timedelta(minutes=1)
    report = compute_checkin_experiment_report(
        experiment_id=persisted[0]["payload"]["experiment_id"],
        window_start=t0,
        window_end=t0 + timedelta(hours=1),
        as_of=t0 + timedelta(hours=1),
        exposures=persisted,
    )
    assert report["attrition"]["total_linked_sessions_seen"] == 1
    assert report["attrition"]["eligible_exposed_sessions"] == 1


def test_reused_transport_across_two_caller_sessions_attributes_later_activity_by_time():
    exp = "checkin-reused-transport-same-agent"
    t0 = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)
    agent_uuid = str(uuid.uuid4())
    mcp_tref = ce.transport_session_digest(SessionSignals(mcp_session_id="shared-pipe-7"))
    assert mcp_tref is not None

    exposures = [
        {
            "ts": t0 + timedelta(minutes=1),
            "agent_id": agent_uuid,
            "session_id": "csid:first-session",
            "payload": {
                "experiment_id": exp,
                "variant": "control",
                "transport_session_ref": mcp_tref,
                "exposure_surface": "onboard",
            },
        },
        {
            "ts": t0 + timedelta(minutes=20),
            "agent_id": agent_uuid,
            "session_id": "csid:second-session",
            "payload": {
                "experiment_id": exp,
                "variant": "candidate",
                "transport_session_ref": mcp_tref,
                "exposure_surface": "onboard",
            },
        },
    ]
    # KG write at t+25m carries (agent_uuid, mcp:shared-pipe-7) -> must attach to
    # second-session (candidate), NOT first-session (control)!
    tool_calls = [
        {
            "ts": t0 + timedelta(minutes=25),
            "agent_id": agent_uuid,
            "session_id": "mcp:shared-pipe-7",
            "tool_name": "store_finding",
            "success": True,
            "payload": {"canonical_tool": "knowledge", "action": "store"},
        }
    ]
    report = compute_checkin_experiment_report(
        experiment_id=exp,
        window_start=t0,
        window_end=t0 + timedelta(hours=1),
        as_of=t0 + timedelta(hours=1),
        exposures=exposures,
        tool_calls=tool_calls,
    )
    assert report["variants"]["control"]["grounded_records"]["sessions_with_kg_write"] == 0
    assert report["variants"]["candidate"]["grounded_records"]["sessions_with_kg_write"] == 1


def test_sql_query_includes_sha256_transport_digest_matching_for_null_agent_rows():
    t0 = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)
    mcp_tref = ce.transport_session_digest(SessionSignals(mcp_session_id="sql-mcp-99"))
    assert mcp_tref is not None

    cursor = MagicMock()
    cursor.__enter__.return_value = cursor
    cursor.__exit__.return_value = False
    cursor.fetchall.side_effect = [
        # audit.events: transport-only exposure (agent_id=None!)
        [
            {
                "ts": t0 + timedelta(minutes=1),
                "event_id": str(uuid.uuid4()),
                "agent_id": None,
                "session_id": mcp_tref,
                "event_type": ce.EXPOSURE_EVENT_TYPE,
                "payload": {
                    "experiment_id": "sql-transport-join",
                    "variant": "control",
                    "transport_session_ref": mcp_tref,
                    "exposure_surface": "mcp_tools_list",
                },
            }
        ],
        # audit.outcome_events
        [],
        # audit.tool_usage: agent_id=None, session_id="mcp:sql-mcp-99" returned by SQL sha256 predicate
        [
            {
                "ts": t0 + timedelta(minutes=5),
                "agent_id": None,
                "session_id": "mcp:sql-mcp-99",
                "tool_name": "store_finding",
                "success": True,
                "payload": {"canonical_tool": "knowledge", "action": "store"},
            }
        ],
    ]
    conn = MagicMock()
    conn.cursor.return_value = cursor

    report = fetch_and_compute_report(
        conn,
        experiment_id="sql-transport-join",
        window_start=t0,
        window_end=t0 + timedelta(hours=1),
        as_of=t0 + timedelta(hours=1),
    )
    # Verify SQL query passed transport_refs and sha256(decode(...)) predicate
    tool_sql, tool_params = cursor.execute.call_args_list[2].args
    assert "sha256(decode(%(mcp_domain_hex)s, 'hex')" in tool_sql
    assert tool_params["has_transport_refs"] is True
    assert mcp_tref in tool_params["transport_refs"]
    assert report["variants"]["control"]["grounded_records"]["sessions_with_kg_write"] == 1


def test_minimal_mode_advice_surfacing_and_unadvertised_forecast_exclusion(monkeypatch):
    monkeypatch.setenv("UNITARES_CHECKIN_EXPERIMENT_ID", ce.STEP2_EXPERIMENT_ID)
    monkeypatch.setenv("UNITARES_CHECKIN_EXPERIMENT_VARIANTS", ce.STEP2_VARIANT_SPEC)
    t0 = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)
    agent_uuid = str(uuid.uuid4())

    # Build a real minimal-mode response with action="pause", sub_action="reject",
    # safe behavioral verdict, AND a minted prediction_id (which _format_minimal omits!)
    raw_update = _sample_update_payload(action="pause", sub_action="reject", risk=0.22)
    minimal_reply = format_response(deepcopy(raw_update), {"response_mode": "minimal"})
    assert minimal_reply.get("_mode") == "minimal"
    assert "prediction_id" not in minimal_reply

    surfaced, mode = ce.inspect_reply_advice_surfaced(
        minimal_reply, invoked_tool="process_agent_update"
    )
    assert mode == "minimal"
    assert surfaced is True

    # Routine minimal reply with action="proceed", sub_action="approve" stays False
    routine_minimal = format_response(deepcopy(_sample_update_payload()), {"response_mode": "minimal"})
    assert ce.inspect_reply_advice_surfaced(
        routine_minimal, invoked_tool="process_agent_update"
    ) == (False, "minimal")

    # Minted forecast omitted by minimal reply gets source="unadvertised" and stays out of due_forecasts
    minted_epoch = (t0 + timedelta(minutes=5)).timestamp()
    pred_id = raw_update["prediction_id"]
    monitor = SimpleNamespace(
        _last_prediction_id=pred_id,
        _prediction_ttl_seconds=1800.0,
        _open_predictions={pred_id: {"created_at_epoch": minted_epoch}},
    )
    ctx = SimpleNamespace(
        agent_uuid=agent_uuid,
        agent_id="adopter-minimal",
        arguments={"client_session_id": "agent-minimal-1", "response_mode": "minimal"},
        epistemic_class="agent_report",
        checkpoint_receipt=SimpleNamespace(checkpoint_id="cp-min-1", replayed=False),
        checkpoint_attempt_id="att-min-1",
        result=raw_update,
        response_data=raw_update,
        monitor=monitor,
    )
    pending = ce.build_pending_checkin_observation(ctx)
    assert pending is not None
    events = ce.prepare_checkin_events(
        pending,
        invoked_tool="process_agent_update",
        final_result=minimal_reply,
        now=t0 + timedelta(minutes=5, seconds=1),
    )
    exposures = [e for e in events if e["event_type"] == ce.EXPOSURE_EVENT_TYPE]
    checkins = [e for e in events if e["event_type"] == ce.CHECKIN_EVENT_TYPE]
    forecasts = [e for e in events if e["event_type"] == ce.FORECAST_EVENT_TYPE]
    assert forecasts[0]["payload"]["source"] == "unadvertised"
    assert checkins[0]["payload"]["advice_surfaced"] is True

    report = compute_checkin_experiment_report(
        experiment_id=exposures[0]["payload"]["experiment_id"],
        window_start=t0,
        window_end=t0 + timedelta(hours=1),
        as_of=t0 + timedelta(hours=2),
        exposures=exposures,
        checkins=checkins,
        forecasts=forecasts,
    )
    assert report["attrition"]["non_advertised_forecasts_excluded"] == 1
    arm = next(iter(report["variants"].values()))
    assert arm["due_forecast_closure"]["due_forecasts"] == 0


@pytest.mark.asyncio
async def test_checkpoint_accepted_assessment_failure_records_checkin_observation(monkeypatch):
    from src.mcp_handlers.updates import phases as uphases
    from src.services import update_workflow_service as uws

    agent_uuid = str(uuid.uuid4())
    emitted: list[dict[str, Any]] = []
    monkeypatch.setattr(
        ce, "_schedule_audit_events", lambda rows, *, task_name: emitted.extend(rows)
    )
    monkeypatch.setattr(uws, "capture_checkpoint_request", lambda ctx: None)
    monkeypatch.setattr(uphases, "resolve_identity_and_guards", AsyncMock(return_value=None))
    monkeypatch.setattr(uphases, "handle_onboarding_and_resume", AsyncMock(return_value=None))
    monkeypatch.setattr(uphases, "transform_inputs", lambda ctx: None)

    async def _accept_then_fail(ctx):
        ctx.checkpoint_receipt = SimpleNamespace(checkpoint_id="cp-fail-1", replayed=False)
        raise RuntimeError("assessment boom after checkpoint accepted")

    monkeypatch.setattr(uphases, "prepare_unlocked_inputs", _accept_then_fail)
    monkeypatch.setattr(uws, "finish_checkpoint_assessment", AsyncMock())
    monkeypatch.setattr(
        uws,
        "checkpoint_boundary_response",
        lambda ctx, **kw: [TextContent(type="text", text=json.dumps({"success": True, "code": kw["code"]}))],
    )

    ctx = SimpleNamespace(
        agent_uuid=agent_uuid,
        agent_id=agent_uuid,
        arguments={"client_session_id": "agent-cp-fail"},
        epistemic_class="agent_report",
        checkpoint_receipt=None,
        checkpoint_attempt_id="att-fail-1",
        result={},
        response_data={},
        monitor=None,
    )
    res = await uws.run_process_update_workflow(ctx)
    assert json.loads(res[0].text)["code"] == "CHECKPOINT_ASSESSMENT_FAILED"
    assert {e["event_type"] for e in emitted} == {
        ce.EXPOSURE_EVENT_TYPE,
        ce.CHECKIN_EVENT_TYPE,
    }


@pytest.mark.asyncio
async def test_first_call_record_result_backdates_exposure_before_handler_outcome(monkeypatch):
    monkeypatch.setenv("UNITARES_CHECKIN_EXPERIMENT_ID", ce.STEP2_EXPERIMENT_ID)
    monkeypatch.setenv("UNITARES_CHECKIN_EXPERIMENT_VARIANTS", ce.STEP2_VARIANT_SPEC)
    live_db = SimpleNamespace(_pool=object(), append_audit_event=AsyncMock(return_value=True))
    monkeypatch.setattr("src.db.get_db", lambda: live_db)

    agent_uuid = str(uuid.uuid4())
    # Outcome row written inside record_result 20ms before record_tool_usage runs
    outcome_ts = datetime.now(UTC) - timedelta(milliseconds=20)
    ev = ce.note_dispatched_tool_exposure(
        tool_name="record_result",
        agent_id=agent_uuid,
        session_id="csid:first-outcome-sess",
        success=True,
        latency_ms=40,
    )
    assert ev is not None
    assert ev["ts"] <= outcome_ts

    t0 = outcome_ts - timedelta(minutes=1)
    report = compute_checkin_experiment_report(
        experiment_id=ev["payload"]["experiment_id"],
        window_start=t0,
        window_end=outcome_ts + timedelta(minutes=5),
        as_of=outcome_ts + timedelta(minutes=5),
        exposures=[ev],
        outcomes=[
            {
                "ts": outcome_ts,
                "agent_id": agent_uuid,
                "session_id": "csid:first-outcome-sess",
                "is_bad": True,
                "detail": {"corroboration_grade": "tool_observed"},
            }
        ],
    )
    arm = next(iter(report["variants"].values()))
    assert arm["grounded_records"]["grounded_outcome_records"] == 1
    assert arm["missed_actionable_advice"]["unwarned_adverse_sessions"] == 1


@pytest.mark.asyncio
async def test_compaction_merges_on_disk_records_from_other_processes(monkeypatch, tmp_path):
    ledger_file = tmp_path / "multiprocess_state.jsonl"
    monkeypatch.setenv("UNITARES_CHECKIN_EXPERIMENT_STATE_FILE", str(ledger_file))
    await ce.warm_experiment_ledger_async()

    # Simulate another process appending an inherited assignment directly to disk
    other_aid = str(uuid.uuid4())
    other_record = {
        "k": "assign",
        "e": ce.DEFAULT_EXPERIMENT_ID,
        "t": "csid:csid:otherproc1234567890abcdef",
        "ak": "transport:mcpsid:otherpipe1234567890abcdef",
        "ak_kind": "transport_session",
    }
    ledger_file.write_text(json.dumps(other_record) + "\n", encoding="utf-8")

    # Force compaction in THIS process (which did not have other_record in RAM!)
    monkeypatch.setattr(ce, "_LEDGER_COMPACT_BYTES", 100)
    monkeypatch.setattr(ce, "_LEDGER_MIN_GROWTH_FOR_COMPACT", 100)
    for idx in range(4):
        ce.resolve_session_assignment(signals=SessionSignals(mcp_session_id=f"local-{idx}"))

    # Wait for background writer and reload from compacted file: other_record MUST survive!
    ce.reset_experiment_state_for_tests()
    recovered = ce.resolve_session_assignment(
        agent_id=other_aid,
        pre_resolved_session_ref="csid:otherproc1234567890abcdef",
    )
    assert recovered is not None
    assert recovered.assignment_key == "transport:mcpsid:otherpipe1234567890abcdef"


def test_agent_only_call_followed_by_first_csid_keeps_same_variant():
    for idx in range(40):
        aid = str(uuid.UUID(int=90_000 + idx))
        first = ce.resolve_session_assignment(agent_id=aid)
        assert first is not None
        second = ce.resolve_session_assignment(agent_id=aid, session_id=f"late-csid-{idx}")
        assert second is not None
        assert second.variant == first.variant
        assert second.assignment_key == first.assignment_key


def test_compaction_preserves_newer_agent_binding_from_other_process(monkeypatch, tmp_path):
    ledger_file = tmp_path / "multiprocess_overwrite.jsonl"
    monkeypatch.setenv("UNITARES_CHECKIN_EXPERIMENT_STATE_FILE", str(ledger_file))

    agent_a = str(uuid.UUID(int=123_456))
    # Process P1 binds agent A to session X in memory and on disk
    p1_initial = ce.resolve_session_assignment(agent_id=agent_a, session_id="session-X")
    assert p1_initial is not None
    session_y_ref = ce._session_audit_ref("session-Y", trusted_minted=False)
    assert session_y_ref is not None
    session_y_ak = ce._assignment_key_for_session_ref("csid", session_y_ref)

    # Drain P1's initial write so the file exists with P1's u_1 timestamp
    pending = list(ce._PENDING_LEDGER_FUTURES)
    if pending:
        import concurrent.futures

        concurrent.futures.wait(pending, timeout=2.0)

    # Simulate Process P2 later binding agent A to session Y on disk (newer u_2)
    newer_u = ce._next_ledger_ns() + 10_000
    p2_records = [
        {
            "k": "agent_ref",
            "e": ce.DEFAULT_EXPERIMENT_ID,
            "a": agent_a,
            "c": session_y_ref,
            "tr": None,
            "u": newer_u,
        },
        {
            "k": "assign",
            "e": ce.DEFAULT_EXPERIMENT_ID,
            "t": f"agent:{agent_a}",
            "ak": session_y_ak,
            "ak_kind": "caller_session",
            "u": newer_u + 1,
        },
    ]
    with ledger_file.open("a", encoding="utf-8") as fh:
        for rec in p2_records:
            fh.write(json.dumps(rec, separators=(",", ":")) + "\n")

    # P1 still holds stale A -> session-X in memory when unrelated traffic triggers compaction
    monkeypatch.setattr(ce, "_LEDGER_COMPACT_BYTES", 100)
    monkeypatch.setattr(ce, "_LEDGER_MIN_GROWTH_FOR_COMPACT", 100)
    for idx in range(5):
        ce.resolve_session_assignment(signals=SessionSignals(mcp_session_id=f"p1-other-{idx}"))

    # Restart and verify A resolves to P2's newer session Y rather than rolling back to X
    ce.reset_experiment_state_for_tests()
    reloaded = ce.resolve_session_assignment(agent_id=agent_a)
    assert reloaded is not None
    assert reloaded.session_ref == session_y_ref
    assert reloaded.assignment_key == session_y_ak


@pytest.mark.asyncio
async def test_cold_async_entrypoints_preload_ledger_off_event_loop(monkeypatch, tmp_path):
    import threading
    from types import SimpleNamespace
    from src.tool_mode_listing import mode_filtered_server_class

    ledger_file = tmp_path / "cold_preload.jsonl"
    seed = {
        "k": "assign",
        "e": ce.DEFAULT_EXPERIMENT_ID,
        "t": "csid:csid:preloaded1234567890abcdef",
        "ak": "transport:mcpsid:preloadedpipe1234567890ab",
        "ak_kind": "transport_session",
        "u": 42,
    }
    ledger_file.write_text(json.dumps(seed) + "\n", encoding="utf-8")
    monkeypatch.setenv("UNITARES_CHECKIN_EXPERIMENT_STATE_FILE", str(ledger_file))

    event_loop_thread = threading.current_thread()
    load_threads: list[threading.Thread] = []
    real_ensure = ce._ensure_ledger_loaded

    def _tracked_ensure():
        if ce._LEDGER_LOADED_PATH != ledger_file:
            load_threads.append(threading.current_thread())
        return real_ensure()

    monkeypatch.setattr(ce, "_ensure_ledger_loaded", _tracked_ensure)

    class _BaseServer:
        async def list_tools(self):
            return [SimpleNamespace(name="sync_state")]

    Filtered = mode_filtered_server_class(_BaseServer)
    srv = Filtered()
    await srv.list_tools()

    assert ce._LEDGER_LOADED_PATH == ledger_file
    assert len(load_threads) == 1
    assert load_threads[0] is not event_loop_thread


def test_fetch_and_compute_report_survives_stubbed_or_missing_psycopg2(monkeypatch):
    import sys
    import types
    from scripts.dev.checkin_experiment_metrics import fetch_and_compute_report

    t0 = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)

    for stub_mode in ("bare_module_stub", "missing_psycopg2"):
        if stub_mode == "bare_module_stub":
            monkeypatch.setitem(sys.modules, "psycopg2", types.ModuleType("psycopg2"))
            monkeypatch.setitem(sys.modules, "psycopg2.extras", types.ModuleType("psycopg2.extras"))
        else:
            monkeypatch.setitem(sys.modules, "psycopg2", None)
            monkeypatch.setitem(sys.modules, "psycopg2.extras", None)

        cursor = MagicMock()
        cursor.__enter__.return_value = cursor
        cursor.__exit__.return_value = False
        cursor.description = None
        cursor.fetchall.return_value = [
            (
                t0 + timedelta(minutes=1),
                str(uuid.uuid4()),
                None,
                "xsid:stubbed1234567890abcdef01",
                ce.EXPOSURE_EVENT_TYPE,
                {
                    "experiment_id": "stub-pg-exp",
                    "variant": "control",
                    "transport_session_ref": "xsid:stubbed1234567890abcdef01",
                    "exposure_surface": "http_tools_list",
                },
            )
        ]
        # Subsequent queries return empty
        cursor.fetchall.side_effect = [
            cursor.fetchall.return_value,
            [],
            [],
        ]
        conn = MagicMock()
        conn.cursor.return_value = cursor

        report = fetch_and_compute_report(
            conn,
            experiment_id="stub-pg-exp",
            window_start=t0,
            window_end=t0 + timedelta(hours=1),
            as_of=t0 + timedelta(hours=1),
        )
        assert report["variants"]["control"]["exposed_sessions"] == 1









