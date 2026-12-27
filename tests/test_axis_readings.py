"""Every shown E/I/S/V number says where it comes from."""

import json
from types import SimpleNamespace

import pytest

from src.behavioral_state import STALE_AFTER_UPDATES, BehavioralEISV
from src.http_routes.residents import _durable_row_axis_readings, _extract_eisv_fields
from src.http_routes.telemetry import _compact_eisv_event
from src.mcp_handlers.response_formatter import (
    _format_compact,
    _format_minimal,
    _format_mirror,
    _format_standard,
)
from src.mcp_handlers.updates.enrichments import enrich_axis_readings
from src.reading_coverage import (
    axis_readings,
    axis_readings_for_monitor,
    axis_readings_for_response,
    axis_readings_for_stored_state,
    held_axes,
    held_axes_for_response,
    mark_source_change,
    source_change_line,
)


def _state(i_readings, blind_checkins):
    state = BehavioralEISV()
    state.hold_unread = True
    for _ in range(i_readings):
        state.update(0.8, 0.7, 0.2)
    for _ in range(blind_checkins):
        state.update(0.8, None, 0.2)
    return state


def _response(state, source="behavioral"):
    return {
        "metrics": {
            "E": state.E, "I": state.I, "S": state.S, "V": state.V,
            "coherence": 0.5, "risk_score": 0.1, "verdict": "safe",
            "primary_eisv_source": source,
        },
        "decision": {"action": "proceed"},
        "behavioral": {"state": state.to_dict()},
    }


def _statuses(readings):
    return {axis: entry["status"] for axis, entry in readings["axes"].items()}


def test_read_and_held_axes_under_the_behavioral_source():
    readings = axis_readings(_state(5, 3).to_dict(), "behavioral")
    assert readings["shown_from"] == "behavioral"
    assert readings["axes"] == {
        "E": {"status": "read", "checkins_since_read": 0},
        "I": {"status": "held", "checkins_since_read": 3},
        "S": {"status": "read", "checkins_since_read": 0},
        "V": {"status": "held", "checkins_since_read": 3},
    }
    assert "never_read" in readings["note"]


def test_never_read_axis_is_a_placeholder_with_no_count():
    readings = axis_readings(_state(0, 4).to_dict(), "behavioral")
    assert readings["axes"]["I"] == {"status": "never_read", "checkins_since_read": None}
    assert readings["axes"]["V"] == {"status": "never_read", "checkins_since_read": None}
    assert readings["axes"]["E"]["status"] == "read"


def test_stale_starts_at_the_limit_the_assessment_uses():
    below = axis_readings(_state(5, STALE_AFTER_UPDATES - 1).to_dict(), "behavioral")
    at = axis_readings(_state(5, STALE_AFTER_UPDATES).to_dict(), "behavioral")
    assert below["axes"]["I"]["status"] == "held"
    assert at["axes"]["I"] == {"status": "stale", "checkins_since_read": STALE_AFTER_UPDATES}
    # The same boundary the assessment scores by.
    state = _state(5, STALE_AFTER_UPDATES)
    assert not state.is_scored("I")


def test_persisted_form_gives_the_same_answer():
    state = _state(5, 3)
    assert axis_readings(state.to_dict_for_persistence(), "behavioral") == axis_readings(
        state.to_dict(), "behavioral"
    )


def test_ode_fallback_marks_every_axis_prior_and_keeps_the_behavioral_status():
    readings = axis_readings(_state(0, 4).to_dict(), "ode_fallback")
    assert readings["shown_from"] == "ode_fallback"
    assert _statuses(readings) == dict.fromkeys("EISV", "prior")
    assert {axis: entry["behavioral"] for axis, entry in readings["axes"].items()} == {
        "E": "read", "I": "never_read", "S": "read", "V": "never_read",
    }
    assert readings["axes"]["E"]["checkins_since_read"] == 0
    assert readings["axes"]["I"]["checkins_since_read"] is None
    assert "prior" in readings["note"]


def test_legacy_state_is_computed_on_every_axis():
    state = _state(5, 3).to_dict()
    state["hold_unread"] = False
    readings = axis_readings(state, "behavioral")
    assert readings["axes"] == dict.fromkeys(
        "EISV", {"status": "computed", "checkins_since_read": None}
    )
    assert "computed" in readings["note"]
    # A row from before reading counters existed.
    assert _statuses(axis_readings({"E": 0.7, "confidence": 0.9}, "behavioral")) == dict.fromkeys(
        "EISV", "computed"
    )


def test_legacy_state_under_the_fallback_is_still_prior():
    state = _state(5, 3).to_dict()
    state["hold_unread"] = False
    readings = axis_readings(state, "ode_fallback")
    assert readings["axes"]["I"] == {
        "status": "prior", "checkins_since_read": None, "behavioral": "computed",
    }


def test_other_source_is_passed_through_and_not_called_a_reading():
    readings = axis_readings(_state(5, 0).to_dict(), "physical_sensor")
    assert readings["shown_from"] == "physical_sensor"
    assert _statuses(readings) == dict.fromkeys("EISV", "unknown")
    assert axis_readings(_state(5, 0).to_dict(), None)["shown_from"] == "unknown"


@pytest.mark.parametrize("bad", [None, [], "state", 3])
def test_no_state_mapping_gives_none(bad):
    assert axis_readings(bad, "behavioral") is None


def test_response_helper_reads_source_and_state():
    state = _state(5, 3)
    assert axis_readings_for_response(_response(state)) == axis_readings(
        state.to_dict(), "behavioral"
    )
    assert axis_readings_for_response(_response(state, "ode_fallback"))["shown_from"] == "ode_fallback"
    assert axis_readings_for_response(None) is None
    assert axis_readings_for_response({"metrics": {}}) is None


def test_held_axes_is_unchanged_for_the_same_inputs():
    cases = [
        (_state(5, 3), "behavioral", '{"I": 3, "V": 3}'),
        (_state(0, 4), "behavioral", '{"I": null, "V": null}'),
        (_state(5, 0), "behavioral", "{}"),
        (_state(5, 3), "ode_fallback", "{}"),
        (_state(0, 4), "ode_fallback", "{}"),
    ]
    for state, source, expected in cases:
        response = _response(state, source)
        before = json.dumps(held_axes_for_response(response))
        axis_readings_for_response(response)
        assert before == expected
        assert json.dumps(held_axes_for_response(response)) == expected
    assert json.dumps(held_axes(_state(5, 3).to_dict())) == '{"I": 3, "V": 3}'
    legacy = _state(5, 3).to_dict()
    legacy["hold_unread"] = False
    assert held_axes(legacy) == {}


@pytest.mark.parametrize("fmt", [
    lambda d: _format_minimal(d, False, None),
    lambda d: _format_compact(d, False, None),
    lambda d: _format_mirror(d, None),
    lambda d: _format_standard(d, None),
])
@pytest.mark.parametrize("source", ["behavioral", "ode_fallback"])
def test_every_filtered_mode_carries_axis_readings_under_both_sources(fmt, source):
    state = _state(0, 4)
    result = fmt(_response(state, source))
    assert result["axis_readings"] == axis_readings(state.to_dict(), source)
    # held_axes keeps its meaning: empty (absent) under the fallback.
    assert result.get("held_axes", {}) == (
        {"I": None, "V": None} if source == "behavioral" else {}
    )


def test_formatters_leave_the_numbers_as_numbers():
    state = _state(0, 4)
    result = _format_minimal(_response(state), False, None)
    for axis in "EISV":
        assert isinstance(result[axis], float)
    assert result["primary_eisv_source"] == "behavioral"


def _ctx(response, monitor):
    return SimpleNamespace(response_data=response, monitor=monitor)


def test_first_check_in_carries_no_source_change():
    monitor = SimpleNamespace()
    ctx = _ctx(_response(_state(0, 4), "ode_fallback"), monitor)
    enrich_axis_readings(ctx)
    assert ctx.response_data["axis_readings"]["shown_from"] == "ode_fallback"
    assert "source_changed" not in ctx.response_data["axis_readings"]
    assert monitor._axis_readings_shown_from == "ode_fallback"


def test_unchanged_source_carries_no_notice():
    monitor = SimpleNamespace()
    for _ in range(2):
        ctx = _ctx(_response(_state(5, 0), "behavioral"), monitor)
        enrich_axis_readings(ctx)
    assert "source_changed" not in ctx.response_data["axis_readings"]
    assert "source" not in " ".join(_format_mirror(ctx.response_data, None)["mirror"])


def test_source_change_is_marked_and_said_once():
    monitor = SimpleNamespace()
    enrich_axis_readings(_ctx(_response(_state(0, 4), "ode_fallback"), monitor))
    ctx = _ctx(_response(_state(5, 0), "behavioral"), monitor)
    enrich_axis_readings(ctx)
    readings = ctx.response_data["axis_readings"]
    assert readings["source_changed"] == {"from": "ode_fallback", "to": "behavioral"}

    mirror = _format_mirror(ctx.response_data, None)
    assert mirror["axis_readings"]["source_changed"] == {"from": "ode_fallback", "to": "behavioral"}
    lines = [line for line in mirror["mirror"] if "change of source, not of state" in line]
    assert lines == [
        "The E, I, S and V shown now come from behavioral readings; last check-in "
        "they came from the legacy estimator (ODE fallback), so a jump between the "
        "two is a change of source, not of state."
    ]
    for fmt in (_format_minimal, _format_compact):
        assert fmt(ctx.response_data, False, None)["axis_readings"]["source_changed"]

    # The next check-in on the same source says nothing.
    ctx = _ctx(_response(_state(5, 0), "behavioral"), monitor)
    enrich_axis_readings(ctx)
    assert "source_changed" not in ctx.response_data["axis_readings"]


def test_enrichment_without_a_behavioral_block_adds_nothing():
    ctx = _ctx({"metrics": {"primary_eisv_source": "ode_fallback"}}, SimpleNamespace())
    enrich_axis_readings(ctx)
    assert "axis_readings" not in ctx.response_data


def test_mark_source_change_and_line_are_pure():
    readings = axis_readings(_state(5, 0).to_dict(), "behavioral")
    assert "source_changed" not in mark_source_change(dict(readings), None)
    assert "source_changed" not in mark_source_change(dict(readings), "behavioral")
    assert source_change_line(readings) is None
    assert source_change_line(None) is None


def test_monitor_helper_applies_the_selection_rule():
    state = _state(5, 3)

    def monitor(confidence):
        return SimpleNamespace(
            _behavioral_state=SimpleNamespace(confidence=confidence, to_dict=state.to_dict)
        )

    assert axis_readings_for_monitor(monitor(0.3)) == (
        "behavioral", axis_readings(state.to_dict(), "behavioral"),
    )
    source, readings = axis_readings_for_monitor(monitor(0.29))
    assert source == "ode_fallback"
    assert _statuses(readings) == dict.fromkeys("EISV", "prior")
    assert axis_readings_for_monitor(SimpleNamespace()) == (None, None)


def test_get_metrics_names_the_source_of_the_values_it_picked():
    from src.governance_monitor import UNITARESMonitor

    monitor = UNITARESMonitor("axis-readings-test", load_state=False)
    metrics = monitor.get_metrics()
    confident = monitor._behavioral_state.confidence >= 0.3
    assert metrics["primary_eisv_source"] == ("behavioral" if confident else "ode_fallback")
    assert (metrics["E"], metrics["I"], metrics["S"], metrics["V"]) == monitor.get_primary_eisv()


def test_stored_row_uses_the_source_the_row_recorded():
    state = _state(0, 4).to_dict_for_persistence()
    row = {
        "behavioral_eisv": state,
        "eisv_telemetry": {"measurement": {"primary": {"source": "ode_fallback"}}},
    }
    source, readings = axis_readings_for_stored_state(row)
    assert source == "ode_fallback"
    assert readings == axis_readings(state, "ode_fallback")
    assert axis_readings_for_stored_state({"behavioral_eisv": state}) == (None, None)
    assert axis_readings_for_stored_state(
        {"eisv_telemetry": {"measurement": {"primary": {"source": "behavioral"}}}}
    ) == ("behavioral", None)


def test_durable_resident_row_carries_source_and_readings():
    state = _state(0, 4).to_dict_for_persistence()
    source, readings = _durable_row_axis_readings(
        {"eisv_source": "behavioral", "behavioral_eisv": json.dumps(state)}
    )
    assert source == "behavioral"
    assert readings["axes"]["I"]["status"] == "never_read"
    # A row from a query without the columns, or without a recorded source.
    assert _durable_row_axis_readings({"e": 0.5}) == (None, None)
    assert _durable_row_axis_readings({"eisv_source": None, "behavioral_eisv": state}) == (None, None)


def test_marker_reaches_the_dashboard_feeds():
    state = _state(0, 4)
    readings = axis_readings(state.to_dict(), "ode_fallback")
    event = {
        "type": "eisv_update",
        "eisv": {"E": 0.5, "I": 0.5, "S": 0.2, "V": 0.0},
        "held_axes": {},
        "axis_readings": readings,
        "metrics": {"primary_eisv_source": "ode_fallback"},
    }
    flat = _extract_eisv_fields(event)
    assert flat["axis_readings"] == readings
    assert flat["eisv_source"] == "ode_fallback"
    assert _compact_eisv_event(event)["axis_readings"] == readings


def _live_monitor():
    from src.governance_monitor import UNITARESMonitor

    monitor = UNITARESMonitor("axis-readings-surfaces", load_state=False)
    monitor._behavioral_state = _state(0, 4)
    return monitor


def test_metrics_read_carries_axis_readings_and_unread_axes():
    from src.services.runtime_queries import build_eisv_semantics

    monitor = _live_monitor()
    view = build_eisv_semantics(monitor.get_metrics(include_state=False), monitor)
    state = monitor._behavioral_state.to_dict()
    assert view["axis_readings"] == axis_readings(state, view["primary_eisv_source"])
    assert view["behavioral_eisv"]["unread"] == state["unread"] == ["I", "V"]
    assert view["behavioral_eisv"]["unscored"] == state["unscored"]


def test_metrics_envelope_state_summary_carries_axis_readings_with_the_numbers():
    from src.mcp_handlers.middleware.envelope_helpers import _metrics_state_summary

    readings = axis_readings(_state(0, 4).to_dict(), "ode_fallback")
    payload = {"E": 0.5, "primary_eisv_source": "ode_fallback", "axis_readings": readings}
    assert _metrics_state_summary(payload)["axis_readings"] == readings
    assert "axis_readings" not in _metrics_state_summary(payload, operational_only=True)


def test_observe_current_state_carries_source_and_axis_readings():
    from src.pattern_analysis import analyze_agent_patterns

    monitor = _live_monitor()
    current = analyze_agent_patterns(monitor)["current_state"]
    source, readings = axis_readings_for_monitor(monitor)
    assert current["primary_eisv_source"] == source
    assert current["axis_readings"] == readings
    assert (current["E"], current["I"], current["S"], current["V"]) == monitor.get_primary_eisv()


def test_source_tracking_enrichment_runs_on_minimal_check_ins():
    """The enrichment keeps the previous source, so the minimal skip must not apply."""
    import src.mcp_handlers.updates.enrichments  # noqa: F401 - registers enrichments
    from src.mcp_handlers.updates.pipeline import _ENRICHMENTS

    entry = next(e for e in _ENRICHMENTS if e.name == "enrich_axis_readings")
    assert entry.lite_safe is False


def test_receipt_check_in_does_not_consume_source_changed_notice():
    """sync_state receipt replies omit E/I/S/V and defer source_changed; direct process_agent_update keeps it."""
    from src.mcp_handlers.response_formatter import format_response
    from src.mcp_handlers.support.param_normalization import (
        ALIAS_RESPONSE_MODE_KEY,
        SYNC_STATE_ALIAS_KEY,
    )

    monitor = SimpleNamespace()
    # Check-in 1: compact check-in shows ode_fallback.
    enrich_axis_readings(
        SimpleNamespace(
            response_data=_response(_state(0, 2), "ode_fallback"),
            monitor=monitor,
            arguments={"response_mode": "compact"},
            meta=None,
        )
    )
    assert monitor._axis_readings_shown_from == "ode_fallback"

    # Check-in 5: sync_state receipt (default or explicit response_mode='receipt') crosses to behavioral without showing E/I/S/V.
    for receipt_args in (
        {ALIAS_RESPONSE_MODE_KEY: "receipt", SYNC_STATE_ALIAS_KEY: True},
        {"response_mode": "receipt", SYNC_STATE_ALIAS_KEY: True},
    ):
        receipt_ctx = SimpleNamespace(
            response_data=_response(_state(0, 6), "behavioral"),
            monitor=monitor,
            arguments=receipt_args,
            meta=None,
        )
        enrich_axis_readings(receipt_ctx)
        assert receipt_ctx.response_data["axis_readings"]["shown_from"] == "behavioral"
        assert "source_changed" not in receipt_ctx.response_data["axis_readings"]
        assert monitor._axis_readings_shown_from == "ode_fallback"

    # Check-in 6: mirror check-in shows behavioral E/I/S/V, marks after_receipt, and says "when last shown".
    shown_ctx = SimpleNamespace(
        response_data=_response(_state(0, 7), "behavioral"),
        monitor=monitor,
        arguments={"response_mode": "mirror"},
        meta=None,
    )
    enrich_axis_readings(shown_ctx)
    formatted_mirror = format_response(shown_ctx.response_data, {"response_mode": "mirror"})
    assert formatted_mirror["axis_readings"]["source_changed"] == {
        "from": "ode_fallback",
        "to": "behavioral",
        "after_receipt": True,
    }
    assert any(
        "when last shown they came from the legacy estimator (ODE fallback)" in line
        for line in formatted_mirror["mirror"]
    )
    assert not any("last check-in they came from" in line for line in formatted_mirror["mirror"])
    assert monitor._axis_readings_shown_from == "behavioral"

    # Check-in 7: subsequent shown check-in does not repeat source_changed.
    next_ctx = SimpleNamespace(
        response_data=_response(_state(0, 8), "behavioral"),
        monitor=monitor,
        arguments={"response_mode": "compact"},
        meta=None,
    )
    enrich_axis_readings(next_ctx)
    assert "source_changed" not in next_ctx.response_data["axis_readings"]

    # Direct canonical process_agent_update(response_mode="receipt") publishes compact E/I/S/V and emits source_changed immediately.
    direct_monitor = SimpleNamespace()
    enrich_axis_readings(
        SimpleNamespace(
            response_data=_response(_state(0, 2), "ode_fallback"),
            monitor=direct_monitor,
            arguments={"response_mode": "receipt"},
            meta=None,
        )
    )
    direct_switch = SimpleNamespace(
        response_data=_response(_state(0, 6), "behavioral"),
        monitor=direct_monitor,
        arguments={"response_mode": "receipt"},
        meta=None,
    )
    enrich_axis_readings(direct_switch)
    direct_formatted = format_response(direct_switch.response_data, {"response_mode": "receipt"})
    assert direct_formatted["_mode"] == "receipt"
    assert direct_formatted["metrics"]["E"] is not None
    assert direct_formatted["axis_readings"]["source_changed"] == {
        "from": "ode_fallback",
        "to": "behavioral",
    }
    assert direct_monitor._axis_readings_shown_from == "behavioral"


@pytest.mark.asyncio
async def test_middleware_stamps_sync_state_alias_key_for_explicit_receipt_and_not_direct_update():
    """resolve_alias + validate_params stamp SYNC_STATE_ALIAS_KEY on sync_state(response_mode='receipt') only."""
    from src.mcp_handlers.middleware import DispatchContext
    from src.mcp_handlers.middleware.params_step import resolve_alias, validate_params
    from src.mcp_handlers.support.param_normalization import SYNC_STATE_ALIAS_KEY

    sync_args = {"response_text": "step", "complexity": 0.5, "response_mode": "receipt"}
    name, sync_args, ctx = await resolve_alias("sync_state", sync_args, DispatchContext())
    name, sync_args, ctx = await validate_params(name, sync_args, ctx)
    assert name == "process_agent_update"
    assert sync_args.get(SYNC_STATE_ALIAS_KEY) is True

    direct_args = {"response_text": "step", "complexity": 0.5, "response_mode": "receipt", SYNC_STATE_ALIAS_KEY: True}
    name2, direct_args, ctx2 = await resolve_alias("process_agent_update", direct_args, DispatchContext())
    name2, direct_args, ctx2 = await validate_params(name2, direct_args, ctx2)
    assert SYNC_STATE_ALIAS_KEY not in direct_args


def test_full_mode_carries_held_axes_parity():
    from src.mcp_handlers.response_formatter import format_response

    beh_full = format_response(_response(_state(0, 4), "behavioral"), {"response_mode": "full"})
    assert beh_full["held_axes"] == {"I": None, "V": None}

    ode_full = format_response(_response(_state(0, 4), "ode_fallback"), {"response_mode": "full"})
    assert "held_axes" not in ode_full


def test_unscored_behavioral_axes_do_not_fabricate_boundary_basin():
    from datetime import datetime, timezone
    from src.db.base import AgentStateRecord
    from src.governance_monitor import UNITARESMonitor
    from src.mcp_handlers.lifecycle.query import _persisted_state_metrics

    # 1. Live monitor.get_metrics(): behavioral E/S read and healthy, I/V never read (I=0.50).
    monitor = UNITARESMonitor("unscored-basin-test", load_state=False)
    monitor.state.update_count = 8
    monitor._last_resolved_risk = 0.12
    beh = BehavioralEISV()
    beh.hold_unread = True
    for _ in range(8):
        beh.update(0.80, None, 0.16)
    assert beh.confidence >= 0.3
    assert not beh.is_scored("I")
    monitor._behavioral_state = beh

    metrics = monitor.get_metrics(include_state=False)
    assert metrics["primary_eisv_source"] == "behavioral"
    assert metrics["I"] == pytest.approx(0.50)
    assert metrics["unitares_v41"]["basin"] == "high"
    # Convergence distance uses ODE fallback I rather than unread I=0.50 placeholder.
    eq = metrics["unitares_v41"]["equilibrium"]
    expected_eq_dist = ((eq["I_target"] - float(monitor.state.I)) ** 2 + (float(beh.S) - eq["S_target"]) ** 2) ** 0.5
    assert metrics["unitares_v41"]["convergence"]["equilibrium_distance"] == pytest.approx(expected_eq_dist, rel=1e-4)

    # Scored behavioral |V| > 0.30 does not override ODE V=state.V in get_monitor_metrics.
    beh_high_v = BehavioralEISV()
    beh_high_v.hold_unread = True
    for _ in range(8):
        beh_high_v.update(0.95, 0.72, 0.16)
    beh_high_v.V = 0.35
    monitor._behavioral_state = beh_high_v
    assert abs(monitor.state.V) <= 0.15
    assert monitor.get_metrics(include_state=False)["unitares_v41"]["basin"] == "high"
    monitor._behavioral_state = beh

    # 2. _format_standard: state.basin uses ODE fallback for never-read I while metrics.I stays 0.50.
    resp = _response(beh, "behavioral")
    resp["metrics"]["ode"] = {"E": 0.76, "I": 0.81, "S": 0.15, "V": -0.02}
    standard = _format_standard(resp, "mixed", None)
    assert standard["metrics"]["I"] == pytest.approx(0.50)
    assert standard["state"]["basin"] == "high"

    # 3. _persisted_state_metrics: evicted durable row keeps I=0.50, reports eisv_source + axis_readings,
    # and classifies basin on scored axes + ODE fallback rather than unread I=0.50.
    persisted_record = AgentStateRecord(
        state_id=1,
        identity_id=7,
        agent_id="evicted-agent",
        recorded_at=datetime.now(timezone.utc),
        energy=beh.E,
        integrity=beh.I,
        entropy=beh.S,
        void=beh.V,
        regime="STABLE",
        coherence=0.52,
        epistemic_class="agent_report",
        state_json={
            "E": beh.E,
            "risk_score": 0.12,
            "risk_score_source": "resolved",
            "health_status": "healthy",
            "verdict": "safe",
            "behavioral_eisv": beh.to_dict_for_persistence(),
            "eisv_telemetry": {
                "measurement": {
                    "primary": {"source": "behavioral"},
                    "ode": {"values": {"E": 0.76, "I": 0.81, "S": 0.15, "V": -0.02}},
                }
            },
        },
    )
    _, projected = _persisted_state_metrics(persisted_record)
    assert projected["I"] == pytest.approx(0.50)
    assert projected["eisv_source"] == "behavioral"
    assert projected["axis_readings"]["axes"]["I"]["status"] == "never_read"
    assert projected["basin"] == "high"

    # Control: when I IS actually read at 0.55 (< 0.70), basin truthfully reports "boundary".
    beh_read_low_i = BehavioralEISV()
    beh_read_low_i.hold_unread = True
    for _ in range(8):
        beh_read_low_i.update(0.80, 0.55, 0.16)
    assert beh_read_low_i.is_scored("I")
    monitor._behavioral_state = beh_read_low_i
    assert monitor.get_metrics(include_state=False)["unitares_v41"]["basin"] == "boundary"


@pytest.mark.asyncio
async def test_convergence_guidance_suppresses_ode_fallback_and_skips_unscored_axes():
    from src.mcp_handlers.updates.enrichments import enrich_convergence_guidance

    meta = SimpleNamespace(total_updates=5)
    mcp_server = SimpleNamespace(agent_metadata={"a1": meta})

    # 1. Under ode_fallback, behavioral threshold guidance is suppressed honestly.
    ode_ctx = SimpleNamespace(
        agent_id="a1",
        mcp_server=mcp_server,
        response_data=_response(_state(0, 2), "ode_fallback"),
    )
    await enrich_convergence_guidance(ode_ctx)
    assert ode_ctx.response_data["convergence_guidance"]["suppressed"] is True
    assert ode_ctx.response_data["convergence_guidance"]["primary_eisv_source"] == "ode_fallback"

    # 2. Under behavioral source, unread I/V placeholders never trigger false I or V coaching,
    # while scored S > 0.3 still surfaces.
    beh = _state(0, 6)
    beh.I = 0.30  # unscored placeholder even if below 0.4
    beh.V = -0.35  # unscored because I was never read
    beh.S = 0.42  # scored and above 0.3
    beh_ctx = SimpleNamespace(
        agent_id="a1",
        mcp_server=mcp_server,
        response_data=_response(beh, "behavioral"),
    )
    await enrich_convergence_guidance(beh_ctx)
    items = beh_ctx.response_data["convergence_guidance"]["guidance"]
    metrics_coached = [item["metric"] for item in items]
    assert metrics_coached == ["S (Entropy)"]
