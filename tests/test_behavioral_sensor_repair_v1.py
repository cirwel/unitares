"""Verification and replay tests for UNITARES_BEHAVIORAL_SENSOR_REPAIR_V1.

Covers each of the four primary-source behavioral sensor repairs both
independently and jointly under the opt-in switch, while verifying that
with the switch off (the default) current instrument behavior, config_hash,
and RK1 reconstruction remain untouched.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from config import governance_config as gc
from src import eisv_instrument
from src.behavioral_sensor import (
    OUTCOME_E_FLOOR,
    OUTCOME_E_SPAN,
    REPAIRED_OUTCOME_E_SPAN,
    compute_behavioral_sensor_components,
    compute_behavioral_sensor_eisv,
    effective_outcome_e_span,
)
from src.behavioral_state import STALE_AFTER_UPDATES, BehavioralEISV
from src.dual_log.continuity import ContinuityLayer, should_exclude_template_divergence
from src.governance_monitor import UNITARESMonitor
from src.outcomes_in_e import build_outcomes_in_e
from tests import eisv_preservation_driver as driver


@pytest.fixture(autouse=True)
def _reset_instrument_caches():
    eisv_instrument.reset_caches()
    yield
    eisv_instrument.reset_caches()


def test_switch_defaults_off_and_shifts_instrument_config_hash_only_when_on(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.delenv("UNITARES_BEHAVIORAL_SENSOR_REPAIR_V1", raising=False)
    eisv_instrument.reset_caches()
    assert gc.behavioral_sensor_repair_v1_enabled() is False
    cfg_off = eisv_instrument.effective_config()
    assert "behavioral_sensor_repair_v1" not in cfg_off
    hash_off = eisv_instrument.config_hash(cfg_off)

    monkeypatch.setenv("UNITARES_BEHAVIORAL_SENSOR_REPAIR_V1", "1")
    eisv_instrument.reset_caches()
    assert gc.behavioral_sensor_repair_v1_enabled() is True
    cfg_on = eisv_instrument.effective_config()
    assert cfg_on["behavioral_sensor_repair_v1"] == gc.BEHAVIORAL_SENSOR_REPAIR_V1_MODE
    assert eisv_instrument.config_hash(cfg_on) != hash_off


@pytest.mark.asyncio
async def test_warm_monitor_lag_eliminated_under_repair_v1(
    monkeypatch: pytest.MonkeyPatch,
):
    """Defect 1: Without repair v1, _prepare_behavioral_sensor_inputs evaluates
    populate_behavioral_sensor_state against monitor._last_continuity_metrics (t - 1),
    causing a warm authored check-in right after an automatic Stop hook to inherit
    the Stop hook's template_divergence_excluded=True (wiping out check-in t's own
    complexity_calibration). With repair v1 on, warm monitors defer into process_update
    and consume check-in t's own continuity_metrics.
    """
    from src.mcp_handlers.updates.context import UpdateContext
    from src.mcp_handlers.updates.phases import _prepare_behavioral_sensor_inputs

    with driver.injected_environment():
        driver._Clock.now = driver.START
        monitor = UNITARESMonitor("warm-lag-agent", load_state=False)
        # Warm up monitor over 5 check-ins, ending on an automatic Stop hook (check-in t - 1).
        for i in range(4):
            driver._step(
                monitor,
                seconds=30,
                text=f"authored step {i}: edited module and verified unit tests",
                complexity=0.45,
                confidence=0.75,
                extra={"epistemic_class": "agent_report"},
            )
        # Check-in t - 1: automatic Stop hook -> template_divergence_excluded is True!
        driver._step(
            monitor,
            seconds=30,
            text="Turn summary: 2 tool calls (edit_file, run_command); response excerpt: ok",
            complexity=0.20,
            confidence=None,
            extra={"epistemic_class": "substrate_interpretation"},
        )
        assert monitor._last_continuity_metrics.template_divergence_excluded is True

        mcp_server = SimpleNamespace(monitors={"warm-lag-agent": monitor})

        def _make_authored_ctx() -> UpdateContext:
            ctx = UpdateContext(
                arguments={
                    "response_text": "Implemented the parser fix and added three unit tests.",
                    "complexity": 0.40,
                    "epistemic_class": "agent_report",
                }
            )
            ctx.agent_id = "warm-lag-agent"
            ctx.agent_uuid = "00000000-0000-4000-8000-000000000001"
            ctx.mcp_server = mcp_server
            ctx.response_text = "Implemented the parser fix and added three unit tests."
            ctx.complexity = 0.40
            ctx.epistemic_class = "agent_report"
            ctx.agent_state = {
                "response_text": ctx.response_text,
                "complexity": ctx.complexity,
                "epistemic_class": ctx.epistemic_class,
                "ethical_drift": [0.0, 0.0, 0.0],
            }
            ctx._calibration_signal = None
            return ctx

        # 1) Default (flag OFF): warm shortcut fires using t - 1's excluded Stop-hook cm!
        monkeypatch.setenv("UNITARES_BEHAVIORAL_SENSOR_REPAIR_V1", "0")
        ctx_off = _make_authored_ctx()
        with patch("src.db.get_db", return_value=None):
            await _prepare_behavioral_sensor_inputs(ctx_off, mcp_server)
        assert "sensor_eisv" in ctx_off.agent_state
        e_comps_off = ctx_off.agent_state["_eisv_derivation"]["components"]["dimensions"]["E"]["components"]
        cal_term_off = next(c for c in e_comps_off if c["name"] == "complexity_calibration")
        assert cal_term_off["observed"] is False  # wiped out by t - 1 automatic Stop hook!

        # 2) Repair v1 (flag ON): defers to process_update, consuming check-in t's own authored cm!
        monkeypatch.setenv("UNITARES_BEHAVIORAL_SENSOR_REPAIR_V1", "1")
        ctx_on = _make_authored_ctx()
        with patch("src.db.get_db", return_value=None):
            await _prepare_behavioral_sensor_inputs(ctx_on, mcp_server)
        assert "sensor_eisv" not in ctx_on.agent_state
        assert "_behavioral_sensor_context" in ctx_on.agent_state

        driver._Clock.now = driver._Clock.now + driver._dt.timedelta(seconds=30)
        monitor.process_update(ctx_on.agent_state, confidence=0.80, task_type="mixed")
        e_comps_on = ctx_on.agent_state["_eisv_derivation"]["components"]["dimensions"]["E"]["components"]
        cal_term_on = next(c for c in e_comps_on if c["name"] == "complexity_calibration")
        assert cal_term_on["observed"] is True

        # A failed DB outcome fetch (outcome_history=None in _behavioral_sensor_context)
        # must NOT score stale _cached_outcome_history as current observed evidence!
        monitor._cached_outcome_history = [
            {"outcome_type": "test_passed", "is_bad": False, "verification_source": "external_signal"}
            for _ in range(4)
        ]
        ctx_db_fail = _make_authored_ctx()
        ctx_db_fail.agent_state["_behavioral_sensor_context"] = {
            "calibration_error": None,
            "calibration_signal": None,
            "agent_calibration_channel": None,
            "outcome_history": None,
            "tool_error_rate": None,
            "tool_call_velocity": None,
            "unique_tools_ratio": None,
        }
        driver._Clock.now = driver._Clock.now + driver._dt.timedelta(seconds=30)
        monitor.process_update(ctx_db_fail.agent_state, confidence=0.80, task_type="mixed")
        e_comps_fail = ctx_db_fail.agent_state["_eisv_derivation"]["components"]["dimensions"]["E"]["components"]
        assert all(c["name"] != "outcome_success" for c in e_comps_fail)


def test_non_degenerate_automatic_hooks_exclude_complexity_divergence_under_repair_v1(
    monkeypatch: pytest.MonkeyPatch,
):
    """Defect 2: An automatic Stop hook whose excerpt contains '?', code fences, or tool
    names clears continuity_degenerate, leaking synthetic divergence when repair v1 is off.
    With repair v1 on, all automatic_or_rollup check-ins exclude complexity_divergence,
    while genuine authored agent_report check-ins remain observed.
    """
    layer = ContinuityLayer("auto-punct-agent", redis_client=None)
    hook_text = (
        "Turn summary: 3 tool calls (read_file, edit_file, run_command); "
        "response excerpt: Should we keep `pytest` in ```bash\npytest -q\n```?"
    )
    cm_auto = layer.process_update(
        response_text=hook_text,
        self_complexity=0.30,
        self_confidence=None,
        epistemic_class="substrate_interpretation",
    )
    assert cm_auto.automatic_or_rollup is True
    assert cm_auto.continuity_degenerate is False  # question + code fence + tool names

    monkeypatch.setenv("UNITARES_BEHAVIORAL_SENSOR_REPAIR_V1", "0")
    assert (
        should_exclude_template_divergence(
            cm_auto, response_text=hook_text, epistemic_class="substrate_interpretation"
        )
        is False
    )

    monkeypatch.setenv("UNITARES_BEHAVIORAL_SENSOR_REPAIR_V1", "1")
    assert (
        should_exclude_template_divergence(
            cm_auto, response_text=hook_text, epistemic_class="substrate_interpretation"
        )
        is True
    )
    assert should_exclude_template_divergence(cm_auto) is True

    # Authored agent_report with questions and code blocks is NEVER excluded.
    authored_text = "Fixed the bug in ```python\ndef f(): return 1\n``` — ready to ship?"
    cm_authored = layer.process_update(
        response_text=authored_text,
        self_complexity=0.40,
        self_confidence=0.80,
        epistemic_class="agent_report",
    )
    assert cm_authored.automatic_or_rollup is False
    assert (
        should_exclude_template_divergence(
            cm_authored, response_text=authored_text, epistemic_class="agent_report"
        )
        is False
    )


def test_non_authored_substrate_ticks_mark_held_immediately_and_expire_at_bounded_rate(
    monkeypatch: pytest.MonkeyPatch,
):
    """Defect 3: Under mixed clocks, an unread passive substrate_interpretation tick
    right after a reading must immediately advance since_reading to 1 (so axis_readings
    reports 'held' and held_axes includes the axis, never claiming 'read' on the hook
    tick), keep the reading scored across normal 10-35 turn coding stretches, and still
    expire deterministically after 40 passive ticks (40 * 0.25 = 10.0) or mixed ticks.
    """
    from src.reading_coverage import axis_readings, held_axes

    with driver.injected_environment():
        driver._Clock.now = driver.START
        monkeypatch.setenv("UNITARES_BEHAVIORAL_SENSOR_REPAIR_V1", "1")
        monitor = UNITARESMonitor("mixed-clock-agent", load_state=False)

        driver._step(
            monitor,
            seconds=30,
            text="initial authored calibration reading",
            complexity=0.40,
            confidence=0.80,
            extra={
                "epistemic_class": "agent_report",
                "sensor_eisv": {"E": 0.78, "I": 0.84, "S": 0.16},
                "sensor_eisv_source": "physical",
            },
        )
        beh: BehavioralEISV = monitor._behavioral_state
        assert beh.is_scored("I") is True
        assert beh.since_reading["I"] == 0
        assert axis_readings(beh.to_dict(), "behavioral")["axes"]["I"] == {
            "status": "read",
            "checkins_since_read": 0,
        }
        assert "I" not in held_axes(beh.to_dict())

        # Very first unread substrate_interpretation tick MUST report 'held' (age 1), NEVER 'read'!
        driver._step(
            monitor,
            seconds=30,
            text="Turn summary: 1 tool calls (read_file); response excerpt: tick 0",
            complexity=0.10,
            confidence=None,
            extra={"epistemic_class": "substrate_interpretation"},
        )
        assert beh.since_reading["I"] == 1
        assert beh.is_scored("I") is True
        assert axis_readings(beh.to_dict(), "behavioral")["axes"]["I"] == {
            "status": "held",
            "checkins_since_read": 1,
        }
        assert held_axes(beh.to_dict())["I"] == 1
        assert held_axes(beh.to_dict())["V"] == 1

        # 15 more passive ticks (16 total -> effective age 4.0 < 10): still held and scored!
        for i in range(1, 16):
            driver._step(
                monitor,
                seconds=30,
                text=f"Turn summary: 1 tool calls (read_file); response excerpt: tick {i}",
                complexity=0.10,
                confidence=None,
                extra={"epistemic_class": "substrate_interpretation"},
            )
        assert beh.since_reading["I"] == 16
        assert beh.is_scored("I") is True
        assert axis_readings(beh.to_dict(), "behavioral")["axes"]["I"] == {
            "status": "held",
            "checkins_since_read": 16,
        }

        # Persistence round-trip preserves passive_hold_ticks and effective staleness age,
        # while flipping the switch OFF immediately restores the legacy 1.0/tick expiry rule!
        restored = BehavioralEISV.from_dict(beh.to_dict_for_persistence())
        assert restored.is_scored("I") is True
        assert restored.staleness_age("I") == pytest.approx(4.0)
        monkeypatch.setenv("UNITARES_BEHAVIORAL_SENSOR_REPAIR_V1", "0")
        assert restored.staleness_age("I") == pytest.approx(16.0)
        assert restored.is_scored("I") is False
        assert axis_readings(restored.to_dict(), "behavioral")["axes"]["I"]["status"] == "stale"
        monkeypatch.setenv("UNITARES_BEHAVIORAL_SENSOR_REPAIR_V1", "1")

        # Hook-only / stopped-authoring agent: 24 more passive ticks (40 total -> 40 * 0.25 = 10.0)
        # deterministically expires the axis so stale values never keep verdict authority forever!
        for i in range(16, 40):
            driver._step(
                monitor,
                seconds=30,
                text=f"Turn summary: 1 tool calls (read_file); response excerpt: tick {i}",
                complexity=0.10,
                confidence=None,
                extra={"epistemic_class": "substrate_interpretation"},
            )
        assert beh.since_reading["I"] == 40
        assert beh.is_scored("I") is False
        assert axis_readings(beh.to_dict(), "behavioral")["axes"]["I"] == {
            "status": "stale",
            "checkins_since_read": 40,
        }


def test_outcome_e_ceiling_reaches_one_and_matches_outcomes_in_e_account(
    monkeypatch: pytest.MonkeyPatch,
):
    """Defect 4: With repair v1 off, 100% passing outcomes cap outcome_e at 0.90,
    pulling E below a well-calibrated cal_e=0.98 and manufacturing a +0.04 jump when
    outcomes age out. With repair v1 on, 100% passing outcomes reach 1.00 and
    outcomes_in_e reports the matching [0.30, 1.00]-scaled term_range.
    """
    from src.eisv_telemetry import build_behavioral_derivation

    decisions = ["approve", "approve", "approve", "approve"]
    coherences = [0.50, 0.50, 0.50, 0.50]
    regimes = ["EXPLORATION"] * 4
    hist = [0.75, 0.75, 0.75, 0.75]
    perfect_outcomes = [
        {"outcome_type": "test_passed", "is_bad": False, "verification_source": "external_signal"}
        for _ in range(5)
    ]

    # Legacy (flag OFF): 100% passing outcomes map to 0.90 < cal_e (0.98).
    monkeypatch.setenv("UNITARES_BEHAVIORAL_SENSOR_REPAIR_V1", "0")
    assert effective_outcome_e_span() == pytest.approx(OUTCOME_E_SPAN)
    comps_off = compute_behavioral_sensor_components(
        decisions, coherences, regimes, hist, hist, hist, hist,
        complexity_divergence=0.02,
        outcome_history=perfect_outcomes,
        neutralize_self_loops=True,
        drop_continuity_e_blend=True,
    )
    e_no_outcomes = compute_behavioral_sensor_eisv(
        decisions, coherences, regimes, hist, hist, hist, hist,
        complexity_divergence=0.02,
        outcome_history=None,
        neutralize_self_loops=True,
        drop_continuity_e_blend=True,
    )["E"]
    out_term_off = next(
        c for c in comps_off["dimensions"]["E"]["components"] if c["name"] == "outcome_success"
    )
    assert out_term_off["value"] == pytest.approx(0.90)
    assert comps_off["dimensions"]["E"]["value"] < e_no_outcomes  # 100% passing depressed E!

    # Repaired (flag ON): 100% passing outcomes map to 1.00 (OUTCOME_E_FLOOR + 0.70 = 1.00).
    monkeypatch.setenv("UNITARES_BEHAVIORAL_SENSOR_REPAIR_V1", "1")
    assert effective_outcome_e_span() == pytest.approx(REPAIRED_OUTCOME_E_SPAN)
    comps_on = compute_behavioral_sensor_components(
        decisions, coherences, regimes, hist, hist, hist, hist,
        complexity_divergence=0.02,
        outcome_history=perfect_outcomes,
        neutralize_self_loops=True,
        drop_continuity_e_blend=True,
    )
    out_term_on = next(
        c for c in comps_on["dimensions"]["E"]["components"] if c["name"] == "outcome_success"
    )
    assert out_term_on["value"] == pytest.approx(OUTCOME_E_FLOOR + REPAIRED_OUTCOME_E_SPAN)
    assert out_term_on["value"] == pytest.approx(1.00)
    assert comps_on["dimensions"]["E"]["value"] >= e_no_outcomes

    # outcomes_in_e account stays strictly aligned with the active span.
    derivation = build_behavioral_derivation(
        decision_history=decisions,
        coherence_history=coherences,
        regime_history=regimes,
        E_history=hist,
        I_history=hist,
        S_history=hist,
        V_history=hist,
        complexity_divergence=0.02,
        outcome_history=perfect_outcomes,
        computed={"E": comps_on["dimensions"]["E"]["value"], "I": 0.5, "S": 0.2, "V": 0.0},
    )
    account = build_outcomes_in_e(derivation)
    assert account is not None
    # Share is 0.50 (both cal_e and outcome_success observed, no continuity adjustment):
    # term_range should be [0.5 * 0.30, 0.5 * 1.00] = [0.15, 0.50].
    assert account["term_range"] == [0.15, 0.5]


def test_offline_replay_and_freshness_readers_preserve_repair_v1_scoring(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
):
    """Offline replay helpers (adopt_reading_record, coherence_gate_shadow_read,
    and eisv_response_chart) must reproduce repair-v1 scoring accurately even when
    invoked from a flag-off shell or via deferred _behavioral_sensor_context.
    """
    import json
    from scripts.analysis import coherence_gate_shadow_read as shadow_reader
    from scripts.analysis import eisv_response_chart as chart

    # 1) adopt_reading_record replays a repair-v1 persisted row accurately from a flag-off shell,
    #    while still honoring post-rollback unscored snapshots.
    monkeypatch.setenv("UNITARES_BEHAVIORAL_SENSOR_REPAIR_V1", "1")
    live = BehavioralEISV()
    live.update(0.80, 0.85, 0.15)
    for _ in range(16):
        live.update(None, None, None, advance_staleness=False)
    persisted_repair_on = live.to_dict_for_persistence()
    assert "I" not in persisted_repair_on["unscored"]

    monkeypatch.setenv("UNITARES_BEHAVIORAL_SENSOR_REPAIR_V1", "0")
    persisted_after_rollback = live.to_dict_for_persistence()
    assert "I" in persisted_after_rollback["unscored"]

    rebuilt_on = BehavioralEISV(hold_unread=False)
    rebuilt_on.adopt_reading_record(persisted_repair_on)
    assert rebuilt_on.is_scored("I") is True
    assert rebuilt_on.staleness_age("I") == pytest.approx(4.0)

    rebuilt_rolled_back = BehavioralEISV(hold_unread=False)
    rebuilt_rolled_back.adopt_reading_record(persisted_after_rollback)
    assert rebuilt_rolled_back.is_scored("I") is False
    assert rebuilt_rolled_back.staleness_age("I") == pytest.approx(16.0)

    # Synthetic record carrying passive_hold_ticks without an explicit unscored list:
    synthetic_record = {
        k: v for k, v in persisted_repair_on.items() if k != "unscored"
    }
    rebuilt_synth = BehavioralEISV(hold_unread=False)
    rebuilt_synth.adopt_reading_record(synthetic_record)
    assert rebuilt_synth.is_scored("I") is True
    assert rebuilt_synth.staleness_age("I") == pytest.approx(4.0)

    # 2) coherence_gate_shadow_read.classify_v_freshness classifies held-but-scored V
    #    under repair-v1 (since_reading=16, unscored=[] / passive_hold_ticks=16) as recent.
    base_rec = {
        "agent_id": "a1",
        "payload": {
            "statistic_version": shadow_reader.STATISTIC_VERSION,
            "eligible": True,
            "v_deviation_magnitude": 0.5,
            "current_v": 0.0500,
        },
        "matched_state": True,
        "sensor_class": "behavioral",
        "hold_unread_raw": "true",
        "v_readings_raw": "5",
        "v_since_raw": "16",
        "v_unscored_raw": False,
        "v_passive_hold_raw": "16",
        "state_beh_v_raw": "0.0500",
        "strictly_bracketed": True,
        "bracketed_state_count": 1,
        "cur_updates_raw": 21,
        "prev_updates_raw": 20,
    }
    assert (
        shadow_reader.classify_v_freshness(shadow_reader._row_from_record(base_rec))
        == "v_held_recent_lt10"
    )
    expired_rec = dict(base_rec, v_since_raw="40", v_unscored_raw=True, v_passive_hold_raw="40")
    assert (
        shadow_reader.classify_v_freshness(shadow_reader._row_from_record(expired_rec))
        == "v_held_stale_ge10"
    )

    # 3) eisv_response_chart.main forwards UNITARES_BEHAVIORAL_SENSOR_REPAIR_V1 to
    #    worker subprocesses, captures deferred _behavioral_reading, and labels summary/render.
    monkeypatch.setenv("UNITARES_BEHAVIORAL_SENSOR_REPAIR_V1", "1")
    out_json = tmp_path / "chart_streams.json"
    sum_json = tmp_path / "chart_summary.json"
    monkeypatch.setattr(
        "sys.argv",
        [
            "eisv_response_chart.py",
            "--seeds",
            "1",
            "--jobs",
            "1",
            "--only",
            "a_control",
            "--out",
            str(out_json),
            "--summary",
            str(sum_json),
        ],
    )
    assert chart.main() == 0
    data = json.loads(out_json.read_text(encoding="utf-8"))
    summary_data = json.loads(sum_json.read_text(encoding="utf-8"))
    assert summary_data["behavioral_sensor_repair_v1"] is True
    assert "behavioral_sensor_repair_v1: True" in chart.render(summary_data)
    stream = data["a_control"][0]
    # After SENSOR_MIN_HISTORY (5 steps), authored check-ins populate deferred _behavioral_reading.
    assert any(step["read"] is not None and step["read"]["E"] is True for step in stream[5:15])

    # With repair-v1 unset/off, raw streams omit _behavioral_sensor_repair_v1 so
    # published default-off stream checksums stay bit-for-bit reproducible.
    monkeypatch.delenv("UNITARES_BEHAVIORAL_SENSOR_REPAIR_V1", raising=False)
    out_off_json = tmp_path / "chart_streams_off.json"
    chart._worker(str(out_off_json), 1, ["a_control"])
    data_off = json.loads(out_off_json.read_text(encoding="utf-8"))
    assert "_behavioral_sensor_repair_v1" not in data_off
    assert chart.summarize(data_off)["behavioral_sensor_repair_v1"] is False
