"""Section 3 capacity calculation, runner allowances, the cohort ladder and key reservations.

Meter readings are recorded privately by a non-Claude analyst in
``P/inputs/capacity-readings.jsonl``, one object per reading with the fields
the protocol asks to record: ``meter, family, unit, display_resolution, time,
reset_id, value, binding, exhausted, interval_usage,
study_calls_since_previous``. ``unit`` is ``percent`` or ``calls``;
``interval_usage`` describes the interval since the meter's previous reading
(``study_only``, ``non_study`` or ``unknown``; null on a meter's first
reading); ``study_calls_since_previous`` counts completed study calls on the
meter in that interval.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Any, Mapping, Sequence

from scripts.eval.cross_review_study.core import (
    CEILINGS,
    FAMILIES,
    GOOGLE_UNKNOWN_CAPACITY_CAP,
    HARD_CEILING,
    KEY_ROLE_FAMILY,
    LADDER_THREE,
    LADDER_TWO,
    SpecGap,
    StudyError,
    is_int,
    load_input_jsonl,
    parse_utc,
    scored_demand,
)

READING_KEYS = {"meter", "family", "unit", "display_resolution", "time", "reset_id", "value",
                "binding", "exhausted", "interval_usage", "study_calls_since_previous"}


def _number(value: Any, where: str) -> Fraction:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise StudyError(f"{where} must be a number")
    return Fraction(str(value))


def load_readings(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows = load_input_jsonl(path)
    for number, row in enumerate(rows, start=1):
        where = f"reading {number}"
        if set(row) != READING_KEYS:
            raise StudyError(f"{where}: fields must be exactly {sorted(READING_KEYS)}", path=path)
        if row["family"] not in FAMILIES or row["unit"] not in ("percent", "calls"):
            raise StudyError(f"{where}: unknown family or unit", path=path)
        if row["interval_usage"] not in (None, "study_only", "non_study", "unknown"):
            raise StudyError(f"{where}: interval_usage is invalid", path=path)
        if row["study_calls_since_previous"] is not None and (
                not is_int(row["study_calls_since_previous"]) or row["study_calls_since_previous"] < 0):
            raise StudyError(f"{where}: study_calls_since_previous must be a nonnegative integer", path=path)
        if not isinstance(row["binding"], bool) or not isinstance(row["exhausted"], bool):
            raise StudyError(f"{where}: binding and exhausted must be booleans", path=path)
        row["_time"] = parse_utc(row["time"], where=where)
        try:
            value = _number(row["value"], f"{where}: value")
            resolution = _number(row["display_resolution"], f"{where}: display_resolution")
        except StudyError as exc:
            raise StudyError(str(exc), path=path) from exc
        if value < 0:
            raise StudyError(f"{where}: value must be nonnegative", path=path)
        if resolution <= 0:
            raise StudyError(f"{where}: display_resolution must be positive", path=path)
    seen: dict[tuple[str, Any], int] = {}
    for number, row in enumerate(rows, start=1):
        # Section 3 reads "the latest reading of each meter" and joins "consecutive
        # readings"; two readings of one meter at one instant leave both undefined.
        key = (row["meter"], row["_time"])
        if key in seen:
            raise StudyError(f"readings {seen[key]} and {number} record meter {row['meter']} at the "
                             "same time; the latest and consecutive readings are not defined", path=path)
        seen[key] = number
    return rows


def latest_by_meter(readings: Sequence[Mapping[str, Any]]) -> dict[str, Mapping[str, Any]]:
    """Section 3: "For each family, use the latest reading of each meter to determine
    whether it is binding." The latest reading of every meter, binding or not."""
    latest: dict[str, Mapping[str, Any]] = {}
    for reading in readings:
        prior = latest.get(reading["meter"])
        if prior is None or reading["_time"] > prior["_time"]:
            latest[reading["meter"]] = reading
    return latest


@dataclass
class Span:
    readings: list[dict[str, Any]]
    calls: int
    rate: Fraction | None


@dataclass
class MeterCapacity:
    meter: str
    family: str
    unit: str
    binding: bool
    status: str  # "measured", "capacity_unknown", "exhausted"
    usable_calls: int | None
    spans: list[Span] = field(default_factory=list)
    excluded: list[dict[str, Any]] = field(default_factory=list)


def maximal_spans(readings: Sequence[Mapping[str, Any]]) -> tuple[list[Span], list[dict[str, Any]]]:
    """Join consecutive readings into maximal uninterrupted spans of known study-only usage."""
    spans: list[Span] = []
    excluded: list[dict[str, Any]] = []
    current: list[Mapping[str, Any]] = []
    calls = 0

    def close() -> None:
        if current:
            spans.append(_span(list(current), calls))

    for reading in readings:
        if not current:
            current, calls = [reading], 0
            continue
        prev = current[-1]
        reason = None
        if reading["reset_id"] != prev["reset_id"]:
            reason = "reset"
        elif reading["interval_usage"] == "non_study":
            reason = "non_study_usage"
        elif reading["interval_usage"] != "study_only" or reading["study_calls_since_previous"] is None:
            reason = "unknown_usage"
        # Section 3: "Keep the span intact across changes in display resolution".
        if reason:
            excluded.append({"from": prev["time"], "to": reading["time"], "reason": reason})
            close()
            current, calls = [reading], 0
        else:
            current.append(reading)
            calls += reading["study_calls_since_previous"]
    close()
    return spans, excluded


def span_resolution(readings: Sequence[Mapping[str, Any]]) -> Fraction:
    """Section 3: "Set display_resolution to the larger of the two endpoint resolutions in
    percentage points ... ignore intermediate resolutions in the rate."""
    return max(Fraction(str(readings[0]["display_resolution"])),
               Fraction(str(readings[-1]["display_resolution"])))


def _span(readings: list[Mapping[str, Any]], calls: int) -> Span:
    if calls < 2:
        return Span(list(readings), calls, None)
    start = Fraction(str(readings[0]["value"]))
    end = Fraction(str(readings[-1]["value"]))
    resolution = span_resolution(readings)
    return Span(list(readings), calls, (max(Fraction(0), start - end) + resolution) / calls)


def meter_capacity(readings: Sequence[Mapping[str, Any]]) -> MeterCapacity:
    readings = sorted(readings, key=lambda r: r["_time"])
    last = readings[-1]
    cap = MeterCapacity(last["meter"], last["family"], last["unit"], last["binding"],
                        "capacity_unknown", None)
    if {r["family"] for r in readings} != {last["family"]} or {r["unit"] for r in readings} != {last["unit"]}:
        raise StudyError(f"meter {last['meter']} changes family or unit")
    if last["exhausted"] and not last["binding"]:
        raise SpecGap("Section 3, capacity: exhaustion on a nonbinding meter",
                      f"the latest reading of meter {last['meter']} ({last['time']}) records explicit "
                      "exhaustion and binding=false; the text decides binding from the latest reading "
                      "and gives zero capacity for explicit exhaustion, but does not say which governs "
                      "when one reading records both")
    if last["exhausted"]:
        cap.status, cap.usable_calls = "exhausted", 0
        return cap
    if last["unit"] == "calls":
        value = last["value"]
        if not is_int(value) or value < 0:
            raise StudyError(f"meter {last['meter']}: a remaining-calls value must be a nonnegative integer")
        cap.status, cap.usable_calls = "measured", value
        return cap
    cap.spans, cap.excluded = maximal_spans(readings)
    rates = [s.rate for s in cap.spans if s.rate is not None]
    if rates:
        cap.status = "measured"
        cap.usable_calls = math.floor(Fraction(str(last["value"])) / max(rates))
    return cap


def meters(readings: Sequence[Mapping[str, Any]]) -> list[MeterCapacity]:
    by_meter: dict[str, list[Mapping[str, Any]]] = {}
    for reading in readings:
        by_meter.setdefault(reading["meter"], []).append(reading)
    return [meter_capacity(rows) for _, rows in sorted(by_meter.items())]


# ---------------------------------------------------------------------------
# Allowances
# ---------------------------------------------------------------------------


def attempts_by_role(receipts: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, int]]:
    """Every runner attempt with a start receipt counts against its role and family."""
    counts = {role: {f: 0 for f in FAMILIES} for role in CEILINGS}
    for receipt in receipts:
        counts[receipt["role"]][receipt["family"]] += 1
    return counts


def remaining_allowances(attempts: Mapping[str, Mapping[str, int]]) -> dict[str, Any]:
    roles = {role: {f: CEILINGS[role][f] - attempts[role][f] for f in FAMILIES} for role in CEILINGS}
    hard = {f: HARD_CEILING[f] - sum(attempts[role][f] for role in CEILINGS) for f in FAMILIES}
    return {"roles": roles, "hard": hard}


@dataclass
class FamilyCapacity:
    family: str
    measured: int | None  # minimum over measured binding meters, None if none measured
    #: Section 3: binding capacity is unknown when the family has no readings, has
    #: readings only for nonbinding meters, or has any binding meter whose capacity is
    #: unknown (including a mixture of measured and unknown binding meters).
    unknown_binding: bool
    exhausted: bool
    reason: str = ""


def family_capacities(meter_caps: Sequence[MeterCapacity]) -> dict[str, FamilyCapacity]:
    """Section 3: "Use the minimum across binding measured meters and remaining authorized
    allowances. A meter without a usable call count or eligible percentage span is
    capacity_unknown. ... For each family, use the latest reading of each meter to
    determine whether it is binding. Treat binding capacity as unknown if the family has
    no readings, has readings only for nonbinding meters, or has any binding meter whose
    capacity is unknown, including a mixture of measured and unknown binding meters.
    Continue to apply every measured binding limit and each remaining authorized allowance."

    ``MeterCapacity.binding`` is the latest reading's flag (``meter_capacity``). An unknown
    meter's upper bound is the remaining allowance, which ``demand_fits`` applies anyway.
    """
    out = {}
    for family in FAMILIES:
        recorded = [m for m in meter_caps if m.family == family]
        binding = [m for m in recorded if m.binding]
        measured = [m.usable_calls for m in binding if m.status in ("measured", "exhausted")]
        unknown = [m for m in binding if m.status == "capacity_unknown"]
        if not recorded:
            state, reason = True, "no readings"
        elif not binding:
            state, reason = True, "readings only for nonbinding meters"
        elif unknown:
            state, reason = True, ("measured and capacity_unknown binding meters together" if measured
                                   else "all binding meters capacity_unknown")
        else:
            state, reason = False, "measured"
        out[family] = FamilyCapacity(family, min(measured) if measured else None, state,
                                     any(m.status == "exhausted" for m in binding), reason)
    return out


def demand_fits(demand: Mapping[str, Mapping[str, int]], caps: Mapping[str, FamilyCapacity],
                allowances: Mapping[str, Any]) -> bool:
    for family in FAMILIES:
        need = demand[family]
        for role, amount in need.items():
            if amount > allowances["roles"][role][family]:
                return False
        total = sum(need.values())
        if total > allowances["hard"][family]:
            return False
        cap = caps[family]
        if cap.measured is not None and total > cap.measured:
            return False
    return True


def cohort_fits(m: int, caps: Mapping[str, FamilyCapacity], allowances: Mapping[str, Any]) -> bool:
    """Section 3: "Apply the additional six-artifact cap exactly when Google's binding
    capacity is unknown", on top of every measured limit and remaining allowance."""
    if m > GOOGLE_UNKNOWN_CAPACITY_CAP and caps["google"].unknown_binding:
        return False
    return demand_fits(scored_demand(m), caps, allowances)


def calculation_record(meter_caps: Sequence[MeterCapacity], caps: Mapping[str, FamilyCapacity],
                       allowances: Mapping[str, Any]) -> dict[str, Any]:
    """Section 3: "Record the span endpoints, call counts, excluded intervals and reasons,
    rates, and calculation privately"."""
    meters_out = []
    for m in meter_caps:
        spans = []
        for span in m.spans:
            first, last = span.readings[0], span.readings[-1]
            spans.append({"start": {"time": first["time"], "value": first["value"]},
                          "end": {"time": last["time"], "value": last["value"]},
                          "readings": len(span.readings), "calls": span.calls,
                          "display_resolution": str(span_resolution(span.readings)),
                          "rate": None if span.rate is None else str(span.rate),
                          "eligible": span.rate is not None})
        rates = [s.rate for s in m.spans if s.rate is not None]
        meters_out.append({
            "meter": m.meter, "family": m.family, "unit": m.unit, "binding": m.binding,
            "status": m.status, "usable_calls": m.usable_calls, "spans": spans,
            "excluded_intervals": list(m.excluded),
            "largest_rate": None if not rates else str(max(rates)),
            "method": ("explicit_exhaustion" if m.status == "exhausted" else
                       "remaining_calls" if m.unit == "calls" else
                       "percentage_span" if rates else "none"),
        })
    return {
        "meters": meters_out,
        "families": {f: {"measured": c.measured, "unknown_binding": c.unknown_binding,
                         "unknown_binding_reason": c.reason, "exhausted": c.exhausted}
                     for f, c in caps.items()},
        "allowances": allowances,
    }


# ---------------------------------------------------------------------------
# Cohort ladder (Section 4.9)
# ---------------------------------------------------------------------------


def supplied_families(accepted: Mapping[str, Sequence[str]]) -> list[str]:
    return [f for f in FAMILIES if accepted.get(f)]


def ladder(accepted: Mapping[str, Sequence[str]]) -> tuple[tuple[int, ...], list[str]] | None:
    supplied = supplied_families(accepted)
    if len(supplied) == 3:
        return LADDER_THREE, supplied
    if len(supplied) == 2:
        return LADDER_TWO, supplied
    return None


def supply_ok(m: int, accepted: Mapping[str, Sequence[str]], supplied: Sequence[str]) -> bool:
    per = m // len(supplied)
    return all(len(accepted[f]) >= per for f in supplied)


def choose_cohort(accepted: Mapping[str, Sequence[str]], caps: Mapping[str, FamilyCapacity],
                  allowances: Mapping[str, Any], time_ok: bool) -> dict[str, Any] | None:
    """Largest feasible m: supply, Section 3 capacity and the five-hour reservation."""
    found = ladder(accepted)
    if found is None or not time_ok:
        return None
    rungs, supplied = found
    for m in rungs:
        if supply_ok(m, accepted, supplied) and cohort_fits(m, caps, allowances):
            per = m // len(supplied)
            artifacts = [a for f in supplied for a in accepted[f][:per]]
            return {"m": m, "authors": list(supplied), "per_family": per, "artifacts": artifacts,
                    "two_author": len(supplied) == 2}
    return None


# ---------------------------------------------------------------------------
# Key-pair reservation (Section 3)
# ---------------------------------------------------------------------------


def _reservation(m: int) -> dict[str, dict[str, int]]:
    demand = {f: dict(v) for f, v in scored_demand(m).items()}
    for role, family in KEY_ROLE_FAMILY.items():
        demand[family]["key"] = demand[family].get("key", 0) + 1
    return demand


def key_reservation_ok(accepted: Mapping[str, Sequence[str]], caps: Mapping[str, FamilyCapacity],
                       allowances: Mapping[str, Any]) -> tuple[bool, int]:
    """Reserve one call on each key lane plus the scored demand of the largest already
    supportable cohort, or the three-artifact demand if none yet qualifies.

    "Supportable" has two readings: supported by accepted supply alone, or
    feasible under supply and capacity. The runner refuses when they lead to
    different stop decisions.
    """
    found = ladder(accepted)
    supply_m = feasible_m = None
    if found is not None:
        rungs, supplied = found
        supply_m = next((m for m in rungs if supply_ok(m, accepted, supplied)), None)
        feasible_m = next((m for m in rungs if supply_ok(m, accepted, supplied)
                           and cohort_fits(m, caps, allowances)), None)
    readings = {}
    for name, m in (("supply", supply_m), ("feasible", feasible_m)):
        m = 3 if m is None else m
        readings[name] = (demand_fits(_reservation(m), caps, allowances), m)
    if readings["supply"][0] != readings["feasible"][0]:
        raise SpecGap("Section 3, key-pair reservation",
                      f"the largest cohort supported by supply (m={readings['supply'][1]}) and the "
                      f"largest feasible under capacity (m={readings['feasible'][1]}) give different "
                      "stop decisions; the text does not define 'already supportable'")
    return readings["supply"]
