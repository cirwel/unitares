"""Agent-facing account of which behavioral axes were measured this check-in.

Each of E, I and S is built from one or more base terms. When none of an
axis's base terms was supplied, the formula substitutes a mid-range default.
Under the hold (``behavioral_sensor.hold_unread_axes_enabled``) the behavioral
state does not consume that default and keeps the axis's last reading, but the
published number is still a number, and with the hold off it is the default
itself. This account says, per check-in, which axes were read.

This module reads the derivation the check-in already built
(``eisv_telemetry.build_behavioral_derivation``) and restates, per axis,
whether any base term was observed. It computes no new signal and changes no
input: the flags come from the same component record the formula produced, so
the account cannot drift from what was scored. Measurement-only; nothing in
the policy path reads it.

An axis counts as measured when at least one of its base terms is flagged
``observed``. The later blend adjustments are not enough on their own: they
adjust a reading, and with a defaulted base there is no reading to adjust. V is
derived from E and I, so it is reported as resting on defaults whenever either
of them does.

The account is a lower bound on emptiness. A term flagged observed can still
sit at a clip bound or arrive as the same constant on every check-in, which a
single check-in cannot show.
"""

from __future__ import annotations

from typing import Any, Mapping

AXES = ("E", "I", "S")

# What each base term reads, stated as mechanism. Keyed by the component names
# ``behavioral_sensor`` writes; an unlisted name is reported without a gloss.
TERM_READS = {
    "complexity_calibration": (
        "the gap between the complexity you report and the complexity "
        "estimated from your report text"
    ),
    "outcome_success": "the share of your recent recorded outcomes that were not adverse",
    "calibration_accuracy": "your recent confidence-and-outcome pairs",
    "outcome_score_consistency": "the spread of at least three recent outcome scores",
    "uncalibrated_base_fallback": (
        "your recent confidence-and-outcome pairs, or the spread of at least "
        "three recent outcome scores"
    ),
    "drift_norm": "the drift reading for this check-in",
    "complexity_divergence": (
        "the gap between the complexity you report and the complexity "
        "estimated from your report text"
    ),
}

NOTE = (
    "A defaulted axis is a placeholder, not a low or high reading. It says "
    "nothing about how the work went."
)


def build_reading_coverage(derivation: Any) -> dict[str, Any] | None:
    """Return which axes were measured for a behavioral derivation, or None.

    None when the observation is not behavioral or carries no component record
    (fewer than three history entries), since there is then no per-term record
    to restate.
    """
    if not isinstance(derivation, Mapping) or derivation.get("kind") != "behavioral_sensor":
        return None
    components = derivation.get("components")
    dimensions = components.get("dimensions") if isinstance(components, Mapping) else None
    if not isinstance(dimensions, Mapping):
        return None

    measured: list[str] = []
    defaulted: dict[str, list[str]] = {}
    for axis in AXES:
        record = dimensions.get(axis)
        base_terms = record.get("components") if isinstance(record, Mapping) else None
        if not isinstance(base_terms, list) or not base_terms:
            return None
        if any(isinstance(term, Mapping) and term.get("observed") is True for term in base_terms):
            measured.append(axis)
        else:
            defaulted[axis] = [
                str(term.get("name")) for term in base_terms if isinstance(term, Mapping)
            ]

    share = derivation.get("unobserved_share")
    by_dimension = share.get("by_dimension") if isinstance(share, Mapping) else None
    return {
        "measured": measured,
        "defaulted": defaulted,
        "v_rests_on_defaults": "E" in defaulted or "I" in defaulted,
        "unobserved_share": (
            {axis: round(float(by_dimension[axis]), 4) for axis in AXES}
            if isinstance(by_dimension, Mapping)
            and all(isinstance(by_dimension.get(axis), (int, float)) for axis in AXES)
            else None
        ),
        "note": NOTE,
    }


def held_axes(behavioral_state: Any) -> dict[str, int | None]:
    """Axes whose published number is held, with check-ins since the last reading.

    ``behavioral_state`` is ``BehavioralEISV.to_dict()`` or its persisted form.
    ``None`` as a value means the axis has never been read, so its number is a
    placeholder. Empty when every axis was read on this check-in, or when the
    state was not kept under the hold (every number is then a computed step).

    Unlike the coverage account, which is news only when it changes, this
    travels with the numbers on every check-in: a held number looks exactly
    like a steady one, so the marker has to be where the number is.
    """
    if not isinstance(behavioral_state, Mapping) or behavioral_state.get("hold_unread") is not True:
        return {}
    readings = behavioral_state.get("readings")
    since = behavioral_state.get("since_reading")
    if not isinstance(readings, Mapping) or not isinstance(since, Mapping):
        return {}
    held: dict[str, int | None] = {}
    for axis in (*AXES, "V"):
        if not readings.get(axis):
            held[axis] = None
        elif since.get(axis):
            held[axis] = int(since[axis])
    return held


def held_axes_for_response(response_data: Any) -> dict[str, int | None]:
    """``held_axes`` for the published E/I/S/V of one check-in response.

    Empty while the published numbers come from the ODE fallback: those are
    not the behavioral values the reading counters describe.
    """
    if not isinstance(response_data, Mapping):
        return {}
    metrics = response_data.get("metrics")
    behavioral = response_data.get("behavioral")
    if not isinstance(metrics, Mapping) or not isinstance(behavioral, Mapping):
        return {}
    if metrics.get("primary_eisv_source") != "behavioral":
        return {}
    return held_axes(behavioral.get("state"))


AXIS_READINGS_NOTES = {
    "behavioral": (
        "read means measured on this check-in. held means the last reading, "
        "carried forward. stale means a held reading too old for the "
        "assessment to score. never_read means the number is a placeholder, "
        "not a reading."
    ),
    "ode_fallback": (
        "prior means the number comes from the legacy estimator, not a "
        "behavioral reading, because behavioral confidence is below 0.3. "
        "behavioral says what the behavioral channel holds for that axis."
    ),
    "computed": (
        "computed means this state keeps no per-axis reading record, so "
        "every number is a computed step."
    ),
    "other": (
        "unknown means the source of the shown number is not one the reading "
        "record describes. behavioral says what the behavioral channel holds "
        "for that axis."
    ),
}


def _behavioral_axis(behavioral_state: Mapping[str, Any], axis: str) -> tuple[str, int | None]:
    """Status of the behavioral channel's number for one axis, and its age."""
    from src.behavioral_state import (
        PASSIVE_SUBSTRATE_STALENESS_STEP,
        STALE_AFTER_UPDATES,
    )

    readings = behavioral_state.get("readings")
    since = behavioral_state.get("since_reading")
    if (
        behavioral_state.get("hold_unread") is not True
        or not isinstance(readings, Mapping)
        or not isinstance(since, Mapping)
    ):
        return "computed", None
    if not readings.get(axis):
        return "never_read", None
    age = int(since.get(axis) or 0)
    if age == 0:
        return "read", 0
    unscored = behavioral_state.get("unscored")
    if isinstance(unscored, (list, tuple, set, frozenset)):
        return ("stale" if axis in unscored else "held"), age
    passive_map = behavioral_state.get("passive_hold_ticks")
    if isinstance(passive_map, Mapping):
        from config.governance_config import behavioral_sensor_repair_v1_enabled

        if behavioral_sensor_repair_v1_enabled():
            passive = min(age, max(0, int(passive_map.get(axis, 0) or 0)))
            effective_age = (age - passive) + PASSIVE_SUBSTRATE_STALENESS_STEP * passive
            return ("held" if effective_age < STALE_AFTER_UPDATES - 1e-9 else "stale"), age
    return ("held" if age < STALE_AFTER_UPDATES else "stale"), age


def axis_readings(behavioral_state: Any, primary_source: Any) -> dict[str, Any] | None:
    """Where each shown E/I/S/V number comes from. None without a state mapping.

    ``behavioral_state`` is ``BehavioralEISV.to_dict()`` or its persisted form;
    ``primary_source`` is the ``primary_eisv_source`` of the shown vector.
    Each axis's ``status`` describes the shown number:

    - shown from ``behavioral``: ``read`` (measured on this check-in),
      ``held`` (an earlier reading, carried forward), ``stale`` (held past
      ``behavioral_state.STALE_AFTER_UPDATES``, so the assessment no longer
      scores it) or ``never_read`` (a placeholder default).
    - shown from ``ode_fallback``: ``prior`` on every axis, since the number is
      the legacy estimator's. ``behavioral`` on each axis then carries the
      status above for the behavioral channel, so sensed movement stays
      visible while the fallback is shown.
    - a state not kept under the hold: ``computed`` on every axis.

    ``checkins_since_read`` counts check-ins since the behavioral reading for
    the axis; None when there is none on record. Display only: it restates the
    counters the state already keeps and nothing in the policy path reads it.
    Unlike ``held_axes`` it is present under the ODE fallback too.
    """
    if not isinstance(behavioral_state, Mapping):
        return None
    shown_from = primary_source if isinstance(primary_source, str) and primary_source else "unknown"
    axes: dict[str, dict[str, Any]] = {}
    tracked = False
    for axis in (*AXES, "V"):
        status, age = _behavioral_axis(behavioral_state, axis)
        tracked = tracked or status != "computed"
        if shown_from == "behavioral":
            axes[axis] = {"status": status, "checkins_since_read": age}
        else:
            axes[axis] = {
                "status": "prior" if shown_from == "ode_fallback" else "unknown",
                "checkins_since_read": age,
                "behavioral": status,
            }
    if shown_from == "behavioral":
        note = AXIS_READINGS_NOTES["behavioral" if tracked else "computed"]
    elif shown_from == "ode_fallback":
        note = AXIS_READINGS_NOTES["ode_fallback"]
    else:
        note = AXIS_READINGS_NOTES["other"]
    return {"shown_from": shown_from, "axes": axes, "note": note}


def axis_readings_for_response(response_data: Any) -> dict[str, Any] | None:
    """``axis_readings`` for the published E/I/S/V of one check-in response.

    The response's own account when its builder already attached one (it then
    carries any ``source_changed`` notice); otherwise built from
    ``metrics.primary_eisv_source`` and ``behavioral.state``.
    """
    if not isinstance(response_data, Mapping):
        return None
    attached = response_data.get("axis_readings")
    if isinstance(attached, Mapping) and isinstance(attached.get("axes"), Mapping):
        return dict(attached)
    metrics = response_data.get("metrics")
    behavioral = response_data.get("behavioral")
    if not isinstance(metrics, Mapping) or not isinstance(behavioral, Mapping):
        return None
    return axis_readings(behavioral.get("state"), metrics.get("primary_eisv_source"))


def axis_readings_for_monitor(monitor: Any) -> tuple[str | None, dict[str, Any] | None]:
    """Source and ``axis_readings`` for a live monitor's primary E/I/S/V.

    Applies the rule the monitor's own primary-vector selection uses
    (behavioral at confidence 0.3 or above, else the ODE fallback) without
    choosing any value. ``(None, None)`` when the monitor has no numeric
    behavioral confidence to apply it to.
    """
    beh = getattr(monitor, "_behavioral_state", None)
    confidence = getattr(beh, "confidence", None)
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        return None, None
    source = "behavioral" if confidence >= 0.3 else "ode_fallback"
    try:
        state = beh.to_dict()
    except Exception:
        state = None
    return source, axis_readings(state, source)


def axis_readings_for_stored_state(state_json: Any) -> tuple[str | None, dict[str, Any] | None]:
    """Source and ``axis_readings`` for the E/I/S/V of one stored state row.

    The source is the one the row's own telemetry envelope recorded
    (``eisv_telemetry.measurement.primary.source``). It is not re-derived
    from the stored confidence, which is rounded. ``(None, None)`` when the row
    records no source; ``(source, None)`` when it has no behavioral state.
    """
    if not isinstance(state_json, Mapping):
        return None, None
    telemetry = state_json.get("eisv_telemetry")
    measurement = telemetry.get("measurement") if isinstance(telemetry, Mapping) else None
    primary = measurement.get("primary") if isinstance(measurement, Mapping) else None
    source = primary.get("source") if isinstance(primary, Mapping) else None
    if not isinstance(source, str) or not source or source == "unknown":
        return None, None
    return source, axis_readings(state_json.get("behavioral_eisv"), source)


def mark_source_change(
    readings: dict[str, Any],
    previous_shown_from: Any,
    *,
    after_receipt: bool = False,
) -> dict[str, Any]:
    """Add ``source_changed`` when the shown source differs from the last source shown.

    ``previous_shown_from`` is the ``shown_from`` of the same agent's last
    check-in response that published ``axis_readings``; anything but a string
    (no prior shown vector in this process) adds nothing. ``after_receipt``
    records that one or more ``sync_state`` receipt replies intervened without
    showing ``E/I/S/V``.
    """
    current = readings.get("shown_from")
    if isinstance(previous_shown_from, str) and previous_shown_from != current:
        notice: dict[str, Any] = {"from": previous_shown_from, "to": current}
        if after_receipt:
            notice["after_receipt"] = True
        readings["source_changed"] = notice
    return readings


_SOURCE_NAMES = {
    "behavioral": "behavioral readings",
    "ode_fallback": "the legacy estimator (ODE fallback)",
}


def source_change_line(readings: Any) -> str | None:
    """One mirror sentence for a ``source_changed`` notice, or None."""
    changed = readings.get("source_changed") if isinstance(readings, Mapping) else None
    if not isinstance(changed, Mapping):
        return None
    to = _SOURCE_NAMES.get(changed.get("to"), str(changed.get("to")))
    source = _SOURCE_NAMES.get(changed.get("from"), str(changed.get("from")))
    when = "when last shown" if changed.get("after_receipt") else "last check-in"
    return (
        f"The E, I, S and V shown now come from {to}; {when} they came "
        f"from {source}, so a jump between the two is a change of source, not "
        "of state."
    )


def evidence_key(coverage: Mapping[str, Any]) -> tuple:
    """What has to change for the account to be news to the agent."""
    defaulted = coverage.get("defaulted") or {}
    return tuple(sorted((axis, tuple(terms)) for axis, terms in defaulted.items()))


def _join(items: list[str]) -> str:
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " and " + items[-1]


def mirror_line(coverage: Mapping[str, Any]) -> str:
    defaulted = coverage.get("defaulted") or {}
    measured = list(coverage.get("measured") or [])
    axes = [axis for axis in AXES if axis in defaulted]
    if not axes:
        return f"Reading coverage: {_join(measured)} were all measured in this check-in."
    verb = "is a default" if len(axes) == 1 else "are defaults"
    parts = [f"Reading coverage: {_join(axes)} in this check-in {verb}, not a reading."]
    for axis in axes:
        # Any one supplied base term makes the axis a reading, so every
        # distinct thing the axis can read is named, joined by "or".
        reads = list(dict.fromkeys(
            TERM_READS[name] for name in defaulted[axis] if name in TERM_READS
        ))
        if reads:
            missing = "neither was supplied" if len(reads) == 2 else "none was supplied"
            parts.append(f"{axis} reads {', or '.join(reads)}; {missing}.")
    if measured:
        parts.append(f"{_join(measured)} {'was' if len(measured) == 1 else 'were'} measured.")
    if coverage.get("v_rests_on_defaults"):
        parts.append("V is derived from E and I, so it is not a reading here either.")
    return " ".join(parts)
