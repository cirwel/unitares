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
        _number(row["value"], where)
        _number(row["display_resolution"], where)
    return rows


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
        elif reading["display_resolution"] != prev["display_resolution"]:
            reason = "resolution_change"
        if reason:
            excluded.append({"from": prev["time"], "to": reading["time"], "reason": reason})
            close()
            current, calls = [reading], 0
        else:
            current.append(reading)
            calls += reading["study_calls_since_previous"]
    close()
    return spans, excluded


def _span(readings: list[Mapping[str, Any]], calls: int) -> Span:
    if calls < 2:
        return Span(list(readings), calls, None)
    start = Fraction(str(readings[0]["value"]))
    end = Fraction(str(readings[-1]["value"]))
    resolution = Fraction(str(readings[0]["display_resolution"]))
    return Span(list(readings), calls, (max(Fraction(0), start - end) + resolution) / calls)


def meter_capacity(readings: Sequence[Mapping[str, Any]]) -> MeterCapacity:
    readings = sorted(readings, key=lambda r: r["_time"])
    last = readings[-1]
    cap = MeterCapacity(last["meter"], last["family"], last["unit"], last["binding"],
                        "capacity_unknown", None)
    if {r["family"] for r in readings} != {last["family"]} or {r["unit"] for r in readings} != {last["unit"]}:
        raise StudyError(f"meter {last['meter']} changes family or unit")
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
    unknown_binding: bool
    exhausted: bool


def family_capacities(meter_caps: Sequence[MeterCapacity]) -> dict[str, FamilyCapacity]:
    out = {}
    for family in FAMILIES:
        recorded = [m for m in meter_caps if m.family == family]
        binding = [m for m in recorded if m.binding]
        measured = [m.usable_calls for m in binding if m.status in ("measured", "exhausted")]
        # A family with no recorded reading has no usable call count: capacity_unknown.
        out[family] = FamilyCapacity(
            family, min(measured) if measured else None,
            not recorded or any(m.status == "capacity_unknown" for m in binding),
            any(m.status == "exhausted" for m in binding))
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
    if caps["google"].unknown_binding and m > GOOGLE_UNKNOWN_CAPACITY_CAP:
        return False
    return demand_fits(scored_demand(m), caps, allowances)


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
