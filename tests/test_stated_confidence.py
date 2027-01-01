"""The stated-confidence trace: recorded, shown back, read by nothing else."""

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from src.mcp_handlers.response_formatter import (
    _format_compact,
    _format_minimal,
    _format_mirror,
    _format_standard,
)
from src.mcp_handlers.updates.context import UpdateContext
from src.mcp_handlers.updates.enrichments import enrich_stated_confidence
from src.stated_confidence import (
    HISTORY_ATTR,
    HISTORY_MAX,
    NEEDS_RESTORE_ATTR,
    NOTE,
    STATE_KEY,
    build_trace,
    classify_statement,
    compact_trace,
    history_of,
    mirror_line,
    record_statement,
    reference_level,
    restore_from_state,
    snapshot_for_persistence,
    trace_for_monitor,
)
from tests import eisv_preservation_driver as driver
from tests.helpers import parse_result

REPO_ROOT = Path(__file__).resolve().parents[1]
AT = "2026-12-23T12:00:00+00:00"


@pytest.fixture(autouse=True)
def _switch_off(monkeypatch):
    """These tests describe the intake with the estimator switch off, whatever
    the default or the environment says; the cases about the switch set it."""
    monkeypatch.setenv("UNITARES_STATED_CONFIDENCE_ESTIMATOR_INERT", "0")


def _stated(value, at=AT):
    return classify_statement(value, value, capped=False, confidence_source=None, at=at)


def _monitor_with(*values):
    monitor = SimpleNamespace()
    for value in values:
        assert record_statement(monitor, _stated(value))
    return monitor


# --- reference and deviation ------------------------------------------------


@pytest.mark.parametrize("previous", [[], [0.8], [0.8, 0.7]])
def test_reference_is_none_below_three_previous_statements(previous):
    monitor = _monitor_with(*previous)
    trace = build_trace(history_of(monitor), _stated(0.6))
    assert trace["reference"] is None
    assert trace["deviation"] is None
    assert trace["value"] == 0.6
    assert trace["statements"] == len(previous) + 1


def test_reference_is_the_median_of_previous_statements_excluding_the_current():
    monitor = _monitor_with(0.9, 0.5, 0.8)
    assert reference_level(history_of(monitor)) == 0.8
    # The current statement does not move its own reference.
    assert build_trace(history_of(monitor), _stated(0.1))["reference"] == 0.8


def test_reference_uses_only_the_most_recent_twenty():
    monitor = _monitor_with(*([0.1] * 10 + [0.9] * 20))
    assert reference_level(history_of(monitor)) == 0.9
    monitor = _monitor_with(*([0.1] * 11 + [0.9] * 9))
    assert reference_level(history_of(monitor)) == 0.1


@pytest.mark.parametrize("value,deviation", [(0.6, -0.2), (0.95, 0.15), (0.8, 0.0)])
def test_deviation_is_signed_and_rounded(value, deviation):
    monitor = _monitor_with(0.8, 0.8, 0.7, 0.9)
    trace = build_trace(history_of(monitor), _stated(value))
    assert trace["reference"] == 0.8
    assert trace["deviation"] == deviation


def test_statement_shape():
    monitor = _monitor_with(*([0.8] * 13))
    trace = build_trace(history_of(monitor), _stated(0.6))
    assert trace == {
        "value": 0.6,
        "source": "stated",
        "reference": 0.8,
        "deviation": -0.2,
        "statements": 14,
        "recent": [0.8] * 7 + [0.6],
        "note": NOTE,
    }


# --- sources ----------------------------------------------------------------


def test_capped_keeps_the_stated_value_as_the_trace_value():
    record = classify_statement(0.9, 0.55, capped=True, confidence_source=None, at=AT)
    assert record == {
        "value": 0.9, "at": AT, "source": "capped", "stated_value": 0.9, "capped_to": 0.55,
    }
    monitor = _monitor_with(0.8, 0.8, 0.8)
    trace = build_trace(history_of(monitor), record)
    assert (trace["value"], trace["source"]) == (0.9, "capped")
    assert (trace["stated_value"], trace["capped_to"]) == (0.9, 0.55)
    assert trace["deviation"] == 0.1
    assert record_statement(monitor, record)
    assert history_of(monitor)[-1]["value"] == 0.9


def test_gateway_default_is_reported_and_not_stored():
    record = classify_statement(
        0.7, 0.7, capped=False, confidence_source="gateway_default", at=AT
    )
    assert record == {"source": "defaulted"}
    monitor = _monitor_with(0.8, 0.8, 0.8)
    trace = build_trace(history_of(monitor), record)
    assert trace["source"] == "defaulted"
    assert trace["value"] is None
    assert trace["reference"] == 0.8
    assert trace["statements"] == 3
    assert "deviation" not in trace and "recent" not in trace
    assert record_statement(monitor, record) is False
    assert len(history_of(monitor)) == 3


def test_gateway_default_with_no_history_still_names_the_source():
    trace = build_trace([], {"source": "defaulted"})
    assert trace["source"] == "defaulted"
    assert trace["statements"] == 0
    assert trace["last_stated_at"] is None


def test_an_unknown_marker_is_a_statement():
    record = classify_statement(0.7, 0.7, capped=False, confidence_source="mine", at=AT)
    assert record["source"] == "stated"


def test_not_stated_shape():
    monitor = _monitor_with(0.8, 0.6, 0.7)
    trace = build_trace(history_of(monitor), None)
    assert trace == {
        "value": None,
        "source": "not_stated",
        "reference": 0.7,
        "statements": 3,
        "last_stated_at": AT,
        "note": trace["note"],
    }
    assert trace_for_monitor(monitor) == trace


def test_field_is_omitted_when_never_stated():
    assert classify_statement(None, None, capped=False, confidence_source=None, at=AT) is None
    assert build_trace([], None) is None
    assert trace_for_monitor(SimpleNamespace()) is None


@pytest.mark.parametrize("bad", [float("nan"), 1.5, -0.1, "0.5", True])
def test_a_value_outside_the_unit_interval_is_not_a_statement(bad):
    assert classify_statement(bad, bad, capped=False, confidence_source=None, at=AT) is None


def test_history_is_capped_at_fifty():
    monitor = _monitor_with(*[round(i / 100, 2) for i in range(60)])
    history = history_of(monitor)
    assert len(history) == HISTORY_MAX == 50
    assert history[0]["value"] == 0.1
    assert history[-1]["value"] == 0.59
    trace = build_trace(history, _stated(0.6))
    assert trace["statements"] == 50
    assert len(trace["recent"]) == 8


def test_constant_flag_needs_five_identical_statements():
    monitor = _monitor_with(0.7, 0.7, 0.7)
    assert "constant" not in build_trace(history_of(monitor), _stated(0.7))
    monitor = _monitor_with(0.7, 0.7, 0.7, 0.7)
    assert build_trace(history_of(monitor), _stated(0.7))["constant"] is True
    assert "constant" not in build_trace(history_of(monitor), _stated(0.71))
    record_statement(monitor, _stated(0.7))
    assert trace_for_monitor(monitor)["constant"] is True


def test_wording_grades_nothing():
    monitor = _monitor_with(0.9, 0.9, 0.9, 0.9, 0.9)
    texts = [
        json.dumps(build_trace(history_of(monitor), _stated(0.05))),
        json.dumps(build_trace(history_of(monitor), None)),
        json.dumps(build_trace(history_of(monitor), {"source": "defaulted"})),
        mirror_line(build_trace(history_of(monitor), _stated(0.05))),
    ]
    for text in texts:
        lowered = text.lower()
        for word in ("low", "high", "warn", "poor", "good", "bad", "over", "under", "should"):
            assert word not in lowered, (word, text)


# --- persistence ------------------------------------------------------------


def test_persistence_round_trip():
    monitor = _monitor_with(0.8, 0.6)
    record_statement(
        monitor, classify_statement(0.9, 0.55, capped=True, confidence_source=None, at=AT)
    )
    state_json = json.loads(json.dumps({STATE_KEY: snapshot_for_persistence(monitor)}))

    restored = SimpleNamespace()
    assert restore_from_state(restored, state_json) is True
    assert history_of(restored) == history_of(monitor)
    assert trace_for_monitor(restored) == trace_for_monitor(monitor)
    # A history already on the monitor is not replaced.
    assert restore_from_state(monitor, {STATE_KEY: {"history": []}}) is False
    assert snapshot_for_persistence(SimpleNamespace()) is None
    assert restore_from_state(SimpleNamespace(), {"other": 1}) is False


@pytest.mark.asyncio
async def test_record_agent_state_writes_the_key_into_state_json():
    from src import agent_storage

    db = SimpleNamespace(
        get_identity=AsyncMock(return_value=SimpleNamespace(identity_id=7)),
        record_agent_state=AsyncMock(return_value=1),
    )
    snapshot = snapshot_for_persistence(_monitor_with(0.8))
    with patch.object(agent_storage, "get_db", return_value=db):
        for stated in (snapshot, None):
            await agent_storage.record_agent_state(
                agent_id="a", E=0.7, I=0.8, S=0.1, V=0.0, regime="EXPLORATION",
                coherence=0.5, stated_confidence=stated,
            )
    with_key, without_key = (
        call.kwargs["state_json"] for call in db.record_agent_state.await_args_list
    )
    assert with_key[STATE_KEY] == snapshot
    assert STATE_KEY not in without_key
    # The key is the only difference between the two rows.
    assert {k: v for k, v in with_key.items() if k != STATE_KEY} == without_key


@pytest.mark.asyncio
async def test_hydration_restores_the_history_once_from_the_newest_row_that_has_it():
    from src import agent_monitor_state

    snapshot = snapshot_for_persistence(_monitor_with(0.8, 0.6, 0.7))
    latest = SimpleNamespace(state_json={STATE_KEY: snapshot})
    monitor = SimpleNamespace(state=SimpleNamespace(update_count=4))
    setattr(monitor, NEEDS_RESTORE_ATTR, True)
    with patch(
        "src.agent_storage.get_latest_state_json_block",
        new=AsyncMock(return_value=latest.state_json[STATE_KEY]),
    ) as read:
        assert await agent_monitor_state.ensure_hydrated(monitor, "a") is False
        assert [r["value"] for r in history_of(monitor)] == [0.8, 0.6, 0.7]
        assert getattr(monitor, NEEDS_RESTORE_ATTR) is False
        await agent_monitor_state.ensure_hydrated(monitor, "a")
        await agent_monitor_state.hydrate_stated_confidence_if_missing(monitor, "a")
        assert read.await_count == 1


@pytest.mark.asyncio
async def test_hydration_without_a_mark_reads_nothing():
    from src import agent_monitor_state

    with patch("src.agent_storage.get_latest_agent_state", new=AsyncMock()) as read:
        monitor = SimpleNamespace(state=SimpleNamespace(update_count=4))
        assert await agent_monitor_state.hydrate_stated_confidence_if_missing(monitor, "a") is False
        assert read.await_count == 0
        assert not hasattr(monitor, HISTORY_ATTR)


def test_a_new_monitor_skips_restore_only_for_known_zero_activity():
    from src import agent_lifecycle

    for total_updates, expected in ((3, True), (0, False), (None, True)):
        agent_id = f"stated-confidence-mark-{total_updates}"
        meta = SimpleNamespace(total_updates=total_updates)
        cached = {} if total_updates is None else {agent_id: meta}
        with patch.object(agent_lifecycle, "agent_metadata", cached), \
             patch.object(agent_lifecycle, "get_or_create_metadata", return_value=meta), \
             patch.object(agent_lifecycle, "load_monitor_state", return_value=None), \
             patch.dict(agent_lifecycle.monitors, {}, clear=False):
            monitor = agent_lifecycle.get_or_create_monitor(agent_id)
            agent_lifecycle.monitors.pop(agent_id, None)
        assert getattr(monitor, NEEDS_RESTORE_ATTR) is expected


# --- check-in path ----------------------------------------------------------


def _transform(arguments, tier="strong"):
    from src.mcp_handlers.updates.phases import transform_inputs

    ctx = UpdateContext(
        arguments={"response_text": "did the work", "complexity": 0.5, **arguments},
        identity_assurance={"tier": tier, "session_source": "test"},
    )
    assert transform_inputs(ctx) is None
    return ctx


def test_transform_inputs_classifies_each_source():
    stated = _transform({"confidence": 0.9})
    assert stated.confidence == 0.9
    assert stated.stated_confidence["source"] == "stated"
    assert stated.stated_confidence["value"] == 0.9

    capped = _transform({"confidence": 0.9}, tier="weak")
    assert capped.confidence == 0.55 and capped.confidence_dampened is True
    assert capped.stated_confidence["source"] == "capped"
    assert capped.stated_confidence["value"] == 0.9
    assert capped.stated_confidence["capped_to"] == 0.55

    # Weak identity, but the value is already under the cap: nothing changed.
    assert _transform({"confidence": 0.4}, tier="weak").stated_confidence["source"] == "stated"

    defaulted = _transform({"confidence": 0.7, "confidence_source": "gateway_default"})
    assert defaulted.confidence == 0.7
    assert defaulted.stated_confidence == {"source": "defaulted"}
    assert defaulted.confidence_defaulted is True
    assert stated.confidence_defaulted is False

    assert _transform({}).stated_confidence is None
    assert _transform({}).confidence_defaulted is False


def test_a_relay_default_is_capped_only_while_the_switch_is_off(monkeypatch):
    """With the switch on a relay default is an omission: nothing to cap."""
    from src.confidence import STATED_CONFIDENCE_ESTIMATOR_INERT_ENV

    default = {"confidence": 0.7, "confidence_source": "gateway_default"}
    monkeypatch.setenv(STATED_CONFIDENCE_ESTIMATOR_INERT_ENV, "0")
    off = _transform(default, tier="weak")
    assert off.confidence == 0.55 and off.confidence_dampened is True
    assert any("dampened" in w for w in off.warnings)

    monkeypatch.setenv(STATED_CONFIDENCE_ESTIMATOR_INERT_ENV, "1")
    on = _transform(default, tier="weak")
    # Cleared at intake, so the checkpoint-only prediction and evidence
    # recording, which read ctx.confidence, see an omission too.
    assert on.confidence is None and on.confidence_dampened is False
    assert on.stated_confidence == {"source": "defaulted"}
    assert _transform(default).confidence is None
    assert not any("dampened" in w for w in on.warnings)
    assert on.confidence_defaulted is True
    # A real statement is still capped with the switch on.
    stated = _transform({"confidence": 0.9}, tier="weak")
    assert stated.confidence == 0.55 and stated.confidence_dampened is True


def test_the_marker_leaves_every_other_transformed_input_unchanged():
    plain = _transform({"confidence": 0.7})
    marked = _transform({"confidence": 0.7, "confidence_source": "gateway_default"})
    # The marker itself is carried in two places: the trace and the flag.
    skip = {"arguments", "stated_confidence", "confidence_defaulted"}
    for name in UpdateContext.__dataclass_fields__:
        if name not in skip:
            assert getattr(plain, name) == getattr(marked, name), name


def test_the_checkin_schema_accepts_the_marker_without_declaring_it():
    from src.mcp_handlers.schemas.core import ProcessAgentUpdateParams

    assert "confidence_source" not in ProcessAgentUpdateParams.model_fields
    args = {"response_text": "x", "confidence": 0.7, "confidence_source": "gateway_default"}
    validated = ProcessAgentUpdateParams.model_validate(args)
    assert validated.confidence == 0.7


def test_the_marker_reaches_the_handler_through_sync_state():
    """The alias the gateway calls passes undeclared arguments on, as its target does."""
    from src.tool_registration import EXTRA_ARGUMENT_PASSTHROUGH_TOOLS
    from src.mcp_handlers.tool_stability import resolve_tool_alias

    actual, _ = resolve_tool_alias("sync_state")
    assert actual == "process_agent_update"
    assert actual in EXTRA_ARGUMENT_PASSTHROUGH_TOOLS


@pytest.mark.asyncio
async def test_gateway_marks_only_its_own_default():
    from src.gateway.tools import handle_checkin

    client = SimpleNamespace(call_tool=AsyncMock(return_value={"action": "proceed"}))
    await handle_checkin(client, summary="s")
    await handle_checkin(client, summary="s", confidence=0.7)
    defaulted, stated = (call.args[1] for call in client.call_tool.await_args_list)
    assert defaulted == {
        "summary": "s", "complexity": 0.5, "confidence": 0.7,
        "confidence_source": "gateway_default",
    }
    assert stated == {"summary": "s", "complexity": 0.5, "confidence": 0.7}


def test_enrichment_is_registered_and_not_lite_safe():
    from src.mcp_handlers.updates.pipeline import _ENRICHMENTS

    entry = next(e for e in _ENRICHMENTS if e.name == "enrich_stated_confidence")
    assert entry.lite_safe is False


def test_enrichment_attaches_the_trace_or_nothing():
    trace = build_trace([], _stated(0.6))
    ctx = SimpleNamespace(response_data={}, stated_confidence_trace=trace)
    enrich_stated_confidence(ctx)
    assert ctx.response_data["stated_confidence"] == trace
    ctx = SimpleNamespace(response_data={}, stated_confidence_trace=None)
    enrich_stated_confidence(ctx)
    assert ctx.response_data == {}


async def _run_checkin(arguments, *, source="explicit_client_session_id", monitor_history=()):
    from src.services.update_workflow_service import run_process_update_workflow
    from tests.test_update_workflow_service import (
        _make_real_spine_harness,
        _patch_real_spine_edges,
    )

    harness = _make_real_spine_harness(response_text="Implemented the isolated change.")
    harness.ctx.arguments.pop("confidence", None)
    harness.ctx.arguments.update(arguments)
    for value in monitor_history:
        record_statement(harness.monitor, _stated(value))
    with _patch_real_spine_edges(harness), patch(
        "src.mcp_handlers.context.get_session_resolution_source", return_value=source,
    ), patch(
        "src.mcp_handlers.context.get_session_proof_origin", return_value="caller_asserted",
    ):
        data = parse_result(await run_process_update_workflow(harness.ctx))
    return harness, data


@pytest.mark.asyncio
async def test_checkin_shows_the_trace_and_persists_the_statement(monkeypatch):
    monkeypatch.setenv("UNITARES_PHASE5_EVIDENCE_WRITE", "off")
    harness, data = await _run_checkin({"confidence": 0.6}, monitor_history=[0.8] * 13)
    trace = data["stated_confidence"]
    assert trace["value"] == 0.6 and trace["source"] == "stated"
    assert trace["reference"] == 0.8 and trace["deviation"] == -0.2
    assert trace["statements"] == 14
    row = harness.storage.record_agent_state.await_args.kwargs
    assert [r["value"] for r in row["stated_confidence"]["history"]] == [0.8] * 13 + [0.6]
    estimate = harness.server.process_update_authenticated_async.await_args.kwargs
    assert estimate["confidence"] == 0.6
    assert "stated_confidence" not in estimate["agent_state"]


@pytest.mark.asyncio
async def test_checkin_without_a_statement(monkeypatch):
    monkeypatch.setenv("UNITARES_PHASE5_EVIDENCE_WRITE", "off")
    harness, data = await _run_checkin({})
    assert "stated_confidence" not in data
    assert harness.storage.record_agent_state.await_args.kwargs["stated_confidence"] is None

    harness, data = await _run_checkin({}, monitor_history=[0.8, 0.6, 0.7])
    assert data["stated_confidence"]["source"] == "not_stated"
    assert data["stated_confidence"]["reference"] == 0.7
    assert len(history_of(harness.monitor)) == 3


@pytest.mark.asyncio
async def test_checkin_with_a_capped_statement_and_a_gateway_default(monkeypatch):
    monkeypatch.setenv("UNITARES_PHASE5_EVIDENCE_WRITE", "off")
    harness, data = await _run_checkin({"confidence": 0.93}, source="ip_ua_fingerprint")
    assert data["stated_confidence"]["source"] == "capped"
    assert data["stated_confidence"]["value"] == 0.93
    assert data["stated_confidence"]["capped_to"] == 0.55
    estimate = harness.server.process_update_authenticated_async.await_args.kwargs
    assert estimate["confidence"] == 0.55

    harness, data = await _run_checkin(
        {"confidence": 0.7, "confidence_source": "gateway_default"}
    )
    assert data["stated_confidence"]["source"] == "defaulted"
    assert history_of(harness.monitor) == []
    assert harness.storage.record_agent_state.await_args.kwargs["stated_confidence"] is None
    # What the default does to the check-in itself is unchanged.
    estimate = harness.server.process_update_authenticated_async.await_args.kwargs
    assert estimate["confidence"] == 0.7


# --- surfaces ---------------------------------------------------------------


def _response(trace):
    response = {
        "metrics": {
            "E": 0.7, "I": 0.8, "S": 0.2, "V": 0.0, "coherence": 0.5,
            "risk_score": 0.1, "verdict": "safe", "primary_eisv_source": "ode_fallback",
        },
        "decision": {"action": "proceed"},
    }
    if trace is not None:
        response["stated_confidence"] = trace
    return response


_FORMATTERS = [
    lambda d: _format_minimal(d, False, None),
    lambda d: _format_compact(d, False, None),
    lambda d: _format_mirror(d, None),
    lambda d: _format_standard(d, None),
]


@pytest.mark.parametrize("fmt", _FORMATTERS)
def test_every_filtered_mode_carries_the_trace_and_leaves_the_rest_alone(fmt):
    trace = build_trace(history_of(_monitor_with(0.8, 0.8, 0.8)), _stated(0.6))
    with_trace = fmt(_response(trace))
    without = fmt(_response(None))
    assert with_trace["stated_confidence"] == trace
    assert "stated_confidence" not in without
    rest = {k: v for k, v in with_trace.items() if k not in ("stated_confidence", "mirror")}
    assert rest == {k: v for k, v in without.items() if k != "mirror"}


def test_mirror_sentence_needs_a_statement_and_a_reference():
    history = history_of(_monitor_with(0.8, 0.8, 0.8))
    line = "You stated confidence 0.60; your recent level is 0.80 (-0.20)."
    assert mirror_line(build_trace(history, _stated(0.6))) == line
    assert mirror_line(build_trace(history, _stated(0.95))).endswith("(+0.15).")

    def lines(trace):
        mirror = _format_mirror(_response(trace), None).get("mirror") or []
        return [text for text in mirror if "You stated confidence" in text]

    assert lines(build_trace(history, _stated(0.6))) == [line]
    assert lines(build_trace(history[:2], _stated(0.6))) == []  # no reference yet
    assert lines(build_trace(history, None)) == []  # no statement
    assert lines(build_trace(history, {"source": "defaulted"})) == []
    assert lines(None) == []


def test_envelopes_carry_the_trace_without_the_recent_list():
    from src.mcp_handlers.middleware.envelope_helpers import _metrics_state_summary

    trace = build_trace(history_of(_monitor_with(0.8, 0.8, 0.8)), _stated(0.6))
    compact = compact_trace(trace)
    assert "recent" not in compact
    assert compact == {k: v for k, v in trace.items() if k != "recent"}
    payload = {"E": 0.5, "stated_confidence": trace}
    assert _metrics_state_summary(payload)["stated_confidence"] == compact
    assert "stated_confidence" not in _metrics_state_summary(payload, operational_only=True)
    assert "stated_confidence" not in _metrics_state_summary({"E": 0.5})
    assert compact_trace(None) is None


# --- no consumer ------------------------------------------------------------

_NO_CONSUMER_FILES = [
    "src/governance_monitor.py",
    "src/behavioral_sensor.py",
    "src/behavioral_state.py",
    "src/behavioral_assessment.py",
    "src/monitor_decision.py",
    "src/eisv/adapter.py",
    "src/agent_loop_detection.py",
    "src/pattern_analysis.py",
    "src/calibration.py",
    "src/monitor_prediction.py",
    "src/monitor_calibration.py",
]


def test_nothing_that_computes_state_reads_the_trace():
    files = [REPO_ROOT / name for name in _NO_CONSUMER_FILES]
    files += sorted((REPO_ROOT / "governance_core").rglob("*.py"))
    for path in files:
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8")
        for needle in ("stated_confidence", "confidence_source=", NEEDS_RESTORE_ATTR):
            if needle == "confidence_source=" and "stated_confidence" not in text:
                # ``confidence_source`` is also an unrelated estimator label.
                continue
            assert needle not in text, f"{path.relative_to(REPO_ROOT)} mentions {needle}"


def test_the_only_readers_of_the_history_are_the_trace_module_and_its_callers():
    allowed = {
        "src/stated_confidence.py",
        # The CI1 switch's mode string and the keys that mark, on a derived
        # confidence's metadata, that a statement was made. It reads no history.
        "src/confidence.py",
        "src/agent_storage.py",
        "src/agent_monitor_state.py",
        "src/agent_lifecycle.py",
        "src/gateway/tools.py",  # a comment naming the trace; sends the marker
        "src/mcp_handlers/updates/context.py",
        "src/mcp_handlers/updates/phases.py",
        "src/mcp_handlers/updates/enrichments.py",
        "src/mcp_handlers/response_formatter.py",
        "src/mcp_handlers/middleware/envelope_step.py",
        "src/mcp_handlers/middleware/envelope_helpers.py",
        "src/mcp_handlers/observability/handlers.py",
        "src/mcp_handlers/updates/post_update_helpers.py",
        "src/services/runtime_queries.py",
        "src/db/mixins/state.py",
        "src/http_routes/overview.py",
    }
    found = set()
    for root in ("src", "governance_core"):
        for path in (REPO_ROOT / root).rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            if "stated_confidence" in text or "_needs_stated_confidence" in text:
                found.add(str(path.relative_to(REPO_ROOT)))
    assert found == allowed


_COMPARE_SCRIPT = r"""
import json
from tests import eisv_preservation_driver as d
from src.stated_confidence import classify_statement, record_statement, build_trace, history_of

def run(confidence, trace):
    d._reset_process_global_state()
    captured = []
    with d.injected_environment():
        d._Clock.now = d.START
        monitor = d._new_monitor("stated-confidence-compare")
        for i in range(12):
            if trace:
                record = classify_statement(
                    confidence, confidence, capped=False, confidence_source=None,
                    at="2026-01-01T12:00:00+00:00",
                )
                build_trace(history_of(monitor), record)
                record_statement(monitor, record)
            captured.append(d._step(
                monitor, seconds=30, complexity=0.5, confidence=confidence,
                text=f"step {i}: implemented the change and ran the tests",
            ))
        touched = hasattr(monitor, "_stated_confidence_history")
    return captured, touched

def flat(value, prefix=""):
    if isinstance(value, dict):
        for key, item in value.items():
            yield from flat(item, f"{prefix}.{key}" if prefix else key)
    else:
        yield prefix, value

stated, stated_touched = run(0.8, False)
traced, _ = run(0.8, True)
omitted, _ = run(None, False)
differing = {}
for index, (a, b) in enumerate(zip(stated, omitted)):
    fa, fb = dict(flat(a)), dict(flat(b))
    for key in fa:
        if fa[key] != fb.get(key):
            differing.setdefault(key, [index, fa[key], fb.get(key)])
print(json.dumps({
    "trace_changes_nothing": stated == traced,
    "estimator_set_the_history": stated_touched,
    "stating_vs_omitting": differing,
}))
"""


def test_the_trace_changes_no_estimator_output():
    """Twelve check-ins through the real estimator, with and without the trace.

    Recording the trace on the monitor leaves every captured output equal.
    Stating a confidence versus omitting it is NOT asserted equal: it already
    differs today, before this trace existed (an omitted confidence is derived
    from state inside the estimator), and that behaviour is not changed here.
    The differing keys are returned so the comparison stays easy to rerun.
    """
    env = driver.strip_config_env(dict(os.environ))
    env["PYTHONPATH"] = str(REPO_ROOT)
    completed = subprocess.run(
        [sys.executable, "-c", _COMPARE_SCRIPT],
        cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=300,
    )
    assert completed.returncode == 0, completed.stderr[-4000:]
    result = json.loads(completed.stdout.strip().splitlines()[-1])
    assert result["trace_changes_nothing"] is True
    assert result["estimator_set_the_history"] is False
    # Recorded, not asserted equal: what a stated confidence already changes.
    assert isinstance(result["stating_vs_omitting"], dict)


def test_restore_merges_with_a_statement_recorded_while_it_was_pending():
    """A check-in may append before a slow restore finishes; older rows go back in front."""
    from types import SimpleNamespace

    from src import stated_confidence as sc

    monitor = SimpleNamespace()
    newer = {"value": 0.4, "at": "2026-12-24T10:00:00+00:00", "source": "stated"}
    setattr(monitor, sc.HISTORY_ATTR, [newer])
    stored = [
        {"value": 0.8, "at": "2026-12-23T10:00:00+00:00", "source": "stated"},
        {"value": 0.7, "at": "2026-12-23T11:00:00+00:00", "source": "stated"},
        {"value": 0.9, "at": "2026-12-23T12:00:00+00:00", "source": "stated"},
    ]
    state_json = {sc.STATE_KEY: {"history": stored}}

    assert sc.restore_from_state(monitor, state_json) is True
    assert [r["value"] for r in sc.history_of(monitor)] == [0.8, 0.7, 0.9, 0.4]
    # Restoring the same row again adds nothing.
    assert sc.restore_from_state(monitor, state_json) is False
    assert len(sc.history_of(monitor)) == 4


def test_concurrent_callers_share_one_restore_and_a_failed_read_is_retried(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from src import agent_monitor_state, agent_storage
    from src import stated_confidence as sc

    stored = [
        {"value": 0.8, "at": "2026-12-23T10:00:00+00:00", "source": "stated"},
        {"value": 0.7, "at": "2026-12-23T11:00:00+00:00", "source": "stated"},
    ]
    calls = {"n": 0, "fail": True}

    async def fake_block(agent_id, key):
        calls["n"] += 1
        await asyncio.sleep(0.01)
        if calls["fail"]:
            raise RuntimeError("database unavailable")
        assert key == sc.STATE_KEY
        return {"history": stored}

    monkeypatch.setattr(agent_storage, "get_latest_state_json_block", fake_block)

    async def scenario():
        monitor = SimpleNamespace()
        setattr(monitor, sc.NEEDS_RESTORE_ATTR, True)

        # A failed read restores nothing and leaves the mark set.
        assert await agent_monitor_state.hydrate_stated_confidence_if_missing(monitor, "a") is False
        assert getattr(monitor, sc.NEEDS_RESTORE_ATTR) is True

        # While the restore is owed, a statement made meanwhile is kept in
        # memory but no replacement block is written to the row.
        sc.record_statement(
            monitor,
            {"value": 0.4, "at": "2026-12-24T10:00:00+00:00", "source": "stated"},
        )
        assert sc.snapshot_for_persistence(monitor) is None

        # Two callers arriving together wait on one read; both see the history.
        calls["fail"] = False
        before = calls["n"]
        first, second = await asyncio.gather(
            agent_monitor_state.hydrate_stated_confidence_if_missing(monitor, "a"),
            agent_monitor_state.hydrate_stated_confidence_if_missing(monitor, "a"),
        )
        assert calls["n"] == before + 1
        assert first is True and second is True
        assert [r["value"] for r in sc.history_of(monitor)] == [0.8, 0.7, 0.4]
        assert getattr(monitor, sc.NEEDS_RESTORE_ATTR) is False
        # Restored: the full history is written again.
        assert [r["value"] for r in sc.snapshot_for_persistence(monitor)["history"]] == [0.8, 0.7, 0.4]

        # Drained: no further read.
        assert await agent_monitor_state.hydrate_stated_confidence_if_missing(monitor, "a") is False
        assert calls["n"] == before + 1

    asyncio.run(scenario())


def test_keyed_lookup_selects_the_newest_row_that_carries_the_block():
    """The query filters on the key, so rows without the block cannot hide it."""
    import asyncio
    from contextlib import asynccontextmanager

    from src.db.mixins.state import StateMixin

    seen = {}

    class _Conn:
        async def fetchval(self, sql, *args):
            seen["sql"], seen["args"] = sql, args
            return '{"history": [{"value": 0.8, "at": "t", "source": "stated"}]}'

    class _Db(StateMixin):
        @asynccontextmanager
        async def acquire(self):
            yield _Conn()

    block = asyncio.run(_Db().get_latest_state_json_block(7, "stated_confidence"))
    assert block == {"history": [{"value": 0.8, "at": "t", "source": "stated"}]}
    assert "s.state_json ? $3" in seen["sql"] and "ORDER BY s.recorded_at DESC" in seen["sql"]
    assert "s.synthetic = false" in seen["sql"]
    assert seen["args"][0] == 7 and seen["args"][2] == "stated_confidence"


def test_observe_restores_the_history_before_reading_it():
    """A read surface must not show an empty trace while a restore is owed."""
    import inspect

    from src.mcp_handlers.observability import handlers

    source = inspect.getsource(handlers)
    restore = source.index("await hydrate_stated_confidence_if_missing(monitor, agent_id)")
    read = source.index("stated_confidence = trace_for_monitor(monitor)")
    assert restore < read
