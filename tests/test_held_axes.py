"""A held axis is marked wherever its number is published, on every check-in."""

import copy

import pytest

from src.behavioral_state import BehavioralEISV
from src.http_routes.residents import _extract_eisv_fields
from src.http_routes.telemetry import _compact_eisv_event
from src.mcp_handlers.response_formatter import (
    _format_compact,
    _format_minimal,
    _format_mirror,
    _format_standard,
)
from src.reading_coverage import held_axes, held_axes_for_response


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


def test_counts_check_ins_since_the_last_reading():
    # V needs both E and I, so it is held with I.
    assert held_axes(_state(5, 3).to_dict()) == {"I": 3, "V": 3}


def test_never_read_axis_is_null_not_zero():
    assert held_axes(_state(0, 4).to_dict()) == {"I": None, "V": None}


def test_a_new_reading_clears_the_marker():
    state = _state(5, 3)
    state.update(0.8, 0.7, 0.2)
    assert held_axes(state.to_dict()) == {}


def test_persisted_form_gives_the_same_answer():
    assert held_axes(_state(5, 3).to_dict_for_persistence()) == {"I": 3, "V": 3}


def test_hold_off_marks_nothing():
    state = _state(5, 3).to_dict()
    state["hold_unread"] = False
    assert held_axes(state) == {}


@pytest.mark.parametrize("bad", [None, {}, [], {"hold_unread": True}])
def test_unusable_state_marks_nothing(bad):
    assert held_axes(bad) == {}


def test_ode_fallback_numbers_are_not_marked():
    assert held_axes_for_response(_response(_state(0, 2), source="ode_fallback")) == {}


FORMATTERS = [
    lambda r: _format_minimal(r, False, None),
    lambda r: _format_compact(r, False, None),
    lambda r: _format_mirror(r, None),
    lambda r: _format_standard(r, "mixed"),
]


@pytest.mark.parametrize("fmt", FORMATTERS, ids=["minimal", "compact", "mirror", "standard"])
def test_every_filtered_mode_marks_held_axes_on_every_check_in(fmt):
    # Two consecutive blind check-ins: the second is not "news", still marked.
    for blind in (1, 2):
        response = _response(_state(5, blind))
        assert fmt(copy.deepcopy(response))["held_axes"] == {"I": blind, "V": blind}
    assert "held_axes" not in fmt(_response(_state(5, 0)))


def test_marker_reaches_the_dashboard_feeds():
    event = {"type": "eisv_update", "eisv": {"E": 0.8, "I": 0.7, "S": 0.2, "V": 0.1},
             "held_axes": {"I": 3}}
    assert _compact_eisv_event(event)["held_axes"] == {"I": 3}
    assert _extract_eisv_fields(event)["held_axes"] == {"I": 3}
    # An event from before the marker says nothing, rather than "not held".
    assert _extract_eisv_fields({"eisv": {}})["held_axes"] is None


def test_default_receipt_does_not_name_axes_it_does_not_publish():
    from src.mcp_handlers.middleware.envelope_helpers import _project_sync_receipt

    envelope = {
        "success": True, "tool": "sync_state",
        "state_summary": {"action": "proceed", "risk_score": 0.1},
        "reading_coverage": {"changed": True},
        "held_axes": {"I": 3},
    }
    receipt = _project_sync_receipt(envelope, {}, None, stop_guidance=False)
    assert "held_axes" not in receipt
    assert receipt["reading_coverage"] == {"changed": True}
