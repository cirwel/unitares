"""Soak read + positive control for the coherence gate shadow.

This is step 4 of `docs/proposals/active/coherence-proprioceptive-thresholds-v0.md`
section 6: after the `coherence_gate_shadow` instrument (built in
`src/coherence_gate_shadow.py`, flag `UNITARES_COHERENCE_GATE_SHADOW`) has
soaked on real traffic, re-read the gate crossing counts — and interpret
silence honestly. A proprioceptive gate that never fires during the soak is an
*unfair zero* (the lever is untested, not disproven) unless a positive control
shows the instrument fires when a genuine excursion is injected.

Two modes:

  * soak read (default): pull `coherence_gate_shadow` events from
    `audit.events` (or a JSONL export via --input) and report volume,
    eligibility, scale provenance, per-agent deviation structure, firing
    rates at the candidate k tiers, a k sweep, and agreement with the
    attributable fleet gate firings, stratified by BOTH EISV estimator era
    (`state_json->'eisv_instrument'->>'era'`: `pre_registry`, `RK1`, `SN1`,
    `SH1`, plus `no_state_row` when unmatched) AND sensor class
    (`sensor_eisv_source`: `behavioral`, `physical`, `unrecorded` / untagged,
    `no_state_row`). v1 and v2 statistic versions are never pooled; physical
    and behavioral instruments are never pooled; stamped eras report settled vs
    unsettled counts (`src.eisv_eras.is_settled`); and untagged (`unrecorded`)
    rows explicitly report per-agent labels and `state_json.E` medians (never
    `core.agent_state.entropy`, which stores `S`) so untagged external sync
    rows (e.g. 2026-08 Pi-plugin Steward traffic sitting in the physical `E`
    lobe) vs cold-start unread behavioral check-ins under `HU1`/`SH1` are
    distinguished directly from data. Agreement uses only rows whose fleet
    cause is attributable (`agrees` is tri-state by design).

  * --positive-control: no DB. Drives the REAL `evaluate()` code path with
    synthetic BehavioralEISV stand-ins carrying injected V excursions at each
    candidate tier -- in BOTH scale regimes -- plus the immature-baseline and
    short-history edges, and reports PASS/FAIL per scenario. This is the
    evidence that soak silence is informative. The same scenarios run in CI via
    `tests/test_coherence_gate_shadow_read.py`.

What the control does and does not establish (corrected 2026-08-23):

    An excursion injected *in units of k* rises with k, so a control built that
    way passes for whatever k it is handed and proves only that `>=` works. The
    earlier table had exactly that shape, and its top tier certified
    `hard_block_floor` from V = 1.10 -- outside the [-1, 1] clamp
    `BehavioralEISV.update` enforces, so from a state the deployed system
    cannot produce. It kept passing at k_floor = 25 (V = 5.10). It also ran its
    tier scenarios against an empirical sd, while 6,343 of 6,510 eligible rows
    in the six-day read scored against the calibrated floor -- the dominant
    regime was never tier-tested.

    The table now keeps every scenario inside V's domain, exercises each tier
    in the floor-scale regime as well, and carries `reachable::*` rows checking
    each k against `(V_MAX - V_MIN) / floor`, the largest magnitude the
    statistic can emit. Those three properties are what make a FAIL possible.

    Reachability remains NECESSARY, not sufficient. A k chosen because observed
    traffic was quiet at it still passes this control. Silence at a reachable k
    is quietness over the observed window -- not efficacy, not outcome
    validity, and not evidence the gate is useless.

The soak read's DB window defaults to ``[now - window-days, now)``, or can be
pinned via ``--era ERA_ID`` or ``--since`` / ``--until``. A window that crosses
an EISV instrument change (`src/eisv_eras.py`) is refused unless
``--allow-cross-era REASON`` is given, and the crossed changes are printed
(under ``eisv_era_provenance`` with --json). Stamped instrument ids are counted
over ``core.agent_state`` rows in the same window. A --input export carries no
window, so it is not era-checked.

Each soak-read row takes the sensor class (``sensor_eisv_source``) and
``eisv_instrument`` stamp of its agent's nearest ``core.agent_state`` row
within 10 s, and every statistic is reported per era × sensor class. JSONL rows
without a ``sensor_class`` key are reported as ``no_state_row``.

Measurement only: this script changes no flag, threshold, verdict, or weight,
and never queries ``audit.outcome_events``. Choosing k values remains an open
operator policy call (proposal section 4), and per-agent thresholds must land
in the SAME change as any signal repair, never after.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import os
import statistics
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src import eisv_eras  # noqa: E402 — standalone module, no server imports
from scripts.analysis import eisv_era_sql  # noqa: E402

from src.behavioral_state import (  # noqa: E402
    STALE_AFTER_UPDATES,
    V_MAX,
    V_MIN,
    eisv_min_std_for_dimension,
)
from src.coherence_gate_shadow import (  # noqa: E402
    K_BLOCK,
    K_FLOOR,
    K_PAUSE,
    RECENT_MIN_SAMPLES,
    STATISTIC_VERSION,
    evaluate,
    max_attainable_magnitude,
    selected_k_reachability,
)

DEFAULT_DB_URL = "postgresql://localhost:5432/governance"
DEFAULT_WINDOW_DAYS = 14
K_SWEEP = [2.0, 2.5, 3.0, 3.5, 4.0, 4.5, 5.0, 5.5, 6.0]

# Each event takes the sensor class and era stamp of its agent's nearest state
# row within this distance: the gate's statistic is computed from that row's
# instrument.
JOIN_SLACK = timedelta(seconds=10)
# Sensor class of a matched state row that carries no sensor_eisv_source.
UNRECORDED = "unrecorded"
# Sensor class (and era bucket) of an event with no matching state row, or a
# JSONL row without one.
UNMATCHED = "no_state_row"
# Era bucket for matched state rows written before #2835's eisv_instrument
# stamp (RK1, 2026-10-16T02:59:50Z).
PRE_REGISTRY_ERA = "pre_registry"

SENSOR_CLASS_ORDER = ("behavioral", "physical", UNRECORDED, UNMATCHED)
V_FRESHNESS_ORDER = (
    "v_stepped_this_checkin",
    "v_held_recent_lt10",
    "v_held_stale_ge10",
    "v_never_read_in_era",
    "v_freshness_ambiguous",
)

# Round-off tolerance between e.payload.current_v (6 decimals) and
# state_json.behavioral_eisv.V (4 decimals in BehavioralEISV.to_dict).
V_STATE_MATCH_TOL = 0.00015

# Note: E is read from sr.state_json->>'E' (never sr.entropy, which stores S).
# Shadow evaluation runs in governance_monitor.process_update before
# record_agent_state persists core.agent_state, so a check-in's own state row
# must lie strictly inside [e.ts, next_event_ts) and strictly after
# prev_event_ts (`strictly_bracketed`), be the unique state row in that bracket
# (`bracketed_state_count == 1`), agree with payload.current_v within rounding
# tolerance, and step behavioral_eisv.updates by +1 from the prior persisted
# state row (`updates_contiguous`, catching even an unlogged intervening check-in
# after a failed state write). Any row failing those checks is isolated in
# `v_freshness_ambiguous` rather than borrowing a neighbor's reading counters.
FETCH_QUERY = f"""
    WITH ev AS (
      SELECT
        e.agent_id,
        e.ts,
        e.payload,
        LAG(e.ts) OVER (PARTITION BY e.agent_id ORDER BY e.ts) AS prev_event_ts,
        LEAD(e.ts) OVER (PARTITION BY e.agent_id ORDER BY e.ts) AS next_event_ts
      FROM audit.events e
      WHERE e.event_type = 'coherence_gate_shadow'
        AND e.ts >= $1::timestamptz - interval '{int(JOIN_SLACK.total_seconds())} seconds'
        AND e.ts < $2::timestamptz + interval '{int(JOIN_SLACK.total_seconds())} seconds'
    )
    SELECT
      e.agent_id,
      e.ts,
      e.payload,
      ident.metadata->>'label' AS agent_label,
      st.matched_state,
      st.sensor_class,
      st.eisv_instrument,
      st.state_e_raw,
      st.hold_unread_raw,
      st.v_readings_raw,
      st.v_since_raw,
      st.v_unscored_raw,
      st.v_passive_hold_raw,
      st.state_beh_v_raw,
      st.strictly_bracketed,
      st.bracketed_state_count,
      st.cur_updates_raw,
      prev_st.prev_updates_raw
    FROM ev e
    LEFT JOIN core.identities ident ON ident.agent_id = e.agent_id
    LEFT JOIN LATERAL (
      SELECT
        true AS matched_state,
        ranked.recorded_at,
        ranked.sensor_class,
        ranked.eisv_instrument,
        ranked.state_e_raw,
        ranked.hold_unread_raw,
        ranked.v_readings_raw,
        ranked.v_since_raw,
        ranked.v_unscored_raw,
        ranked.v_passive_hold_raw,
        ranked.state_beh_v_raw,
        ranked.strictly_bracketed,
        ranked.cur_updates_raw,
        count(*) FILTER (WHERE ranked.strictly_bracketed) OVER () AS bracketed_state_count
      FROM (
        SELECT
          sr.recorded_at,
          COALESCE(NULLIF(sr.state_json->>'sensor_eisv_source', ''), '{UNRECORDED}') AS sensor_class,
          sr.state_json->'eisv_instrument' AS eisv_instrument,
          sr.state_json->>'E' AS state_e_raw,
          sr.state_json->'behavioral_eisv'->>'hold_unread' AS hold_unread_raw,
          sr.state_json->'behavioral_eisv'->'readings'->>'V' AS v_readings_raw,
          sr.state_json->'behavioral_eisv'->'since_reading'->>'V' AS v_since_raw,
          CASE
            WHEN jsonb_typeof(sr.state_json->'behavioral_eisv'->'unscored') = 'array'
            THEN (sr.state_json->'behavioral_eisv'->'unscored') @> '["V"]'::jsonb
            ELSE NULL
          END AS v_unscored_raw,
          sr.state_json->'behavioral_eisv'->'passive_hold_ticks'->>'V' AS v_passive_hold_raw,
          sr.state_json->'behavioral_eisv'->>'V' AS state_beh_v_raw,
          CASE
            WHEN jsonb_typeof(sr.state_json->'behavioral_eisv'->'updates') = 'number'
            THEN (sr.state_json->'behavioral_eisv'->>'updates')::bigint
            ELSE NULL
          END AS cur_updates_raw,
          (
            sr.recorded_at >= e.ts
            AND (e.prev_event_ts IS NULL OR sr.recorded_at > e.prev_event_ts)
            AND (e.next_event_ts IS NULL OR sr.recorded_at < e.next_event_ts)
          ) AS strictly_bracketed,
          CASE
            WHEN jsonb_typeof(sr.state_json->'behavioral_eisv'->'V') = 'number'
             AND jsonb_typeof(e.payload->'current_v') = 'number'
             AND abs((sr.state_json->'behavioral_eisv'->>'V')::double precision
                   - (e.payload->>'current_v')::double precision) <= {V_STATE_MATCH_TOL}
            THEN 0
            WHEN jsonb_typeof(e.payload->'current_v') <> 'number'
            THEN 0
            ELSE 1
          END AS v_mismatch_rank,
          abs(extract(epoch from sr.recorded_at - e.ts)) AS abs_dt
        FROM core.agent_state sr
        WHERE sr.identity_id = ident.identity_id
          AND sr.recorded_at >= GREATEST(
                e.ts - interval '{int(JOIN_SLACK.total_seconds())} seconds',
                $3::timestamptz
              )
          AND sr.recorded_at <= e.ts + interval '{int(JOIN_SLACK.total_seconds())} seconds'
          AND sr.recorded_at < $4::timestamptz
      ) ranked
      ORDER BY
        CASE WHEN ranked.strictly_bracketed THEN 0 ELSE 1 END ASC,
        ranked.v_mismatch_rank ASC,
        ranked.abs_dt ASC
      LIMIT 1
    ) st ON true
    LEFT JOIN LATERAL (
      SELECT
        CASE
          WHEN jsonb_typeof(srp.state_json->'behavioral_eisv'->'updates') = 'number'
          THEN (srp.state_json->'behavioral_eisv'->>'updates')::bigint
          ELSE NULL
        END AS prev_updates_raw
      FROM core.agent_state srp
      WHERE st.matched_state IS TRUE
        AND st.cur_updates_raw IS NOT NULL
        AND srp.identity_id = ident.identity_id
        AND srp.recorded_at < st.recorded_at
      ORDER BY srp.recorded_at DESC
      LIMIT 1
    ) prev_st ON true
    WHERE e.ts >= $1::timestamptz AND e.ts < $2::timestamptz
      AND ($5::text IS NULL OR st.eisv_instrument->>'era' = $5::text)
    ORDER BY e.ts
"""

STAMP_FILTERED_ID_COUNTS_SQL = (
    "SELECT state_json->'eisv_instrument'->>'id' AS instrument_id, count(*) AS n "
    "FROM core.agent_state "
    "WHERE recorded_at >= $1::timestamptz AND recorded_at < $2::timestamptz "
    "AND state_json->'eisv_instrument'->>'era' = $3::text "
    "GROUP BY 1"
)


class EraResolutionError(ValueError):
    """Requested --era or window bounds cannot be resolved cleanly."""


@dataclass(frozen=True)
class EraWindow:
    era: str
    start: datetime
    end: datetime
    stamp_era: Optional[str]


# ---------------------------------------------------------------------------
# Parsing & classification helpers
# ---------------------------------------------------------------------------


def script_sha256() -> str:
    """SHA-256 hex digest of this analysis script for receipt provenance."""
    return hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def _parse_iso_utc(raw: str) -> datetime:
    parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError(f"timestamp {raw!r} must include a timezone offset or trailing Z")
    return parsed.astimezone(timezone.utc)


def _float_or_none(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _int_or_none(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _bool_or_none(value: Any) -> Optional[bool]:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered == "true":
            return True
        if lowered == "false":
            return False
    return None


def _decode_mapping(value: Any) -> Optional[Mapping[str, Any]]:
    if isinstance(value, Mapping):
        return value
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except ValueError:
            return None
        if isinstance(decoded, Mapping):
            return decoded
    return None


def _code_era_for(
    boundary_id: str, boundaries: Sequence[eisv_eras.Boundary]
) -> str:
    idx = next(i for i, b in enumerate(boundaries) if b.id == boundary_id)
    for b in reversed(boundaries[: idx + 1]):
        if b.splits and b.config_hash is None:
            return b.id
    return boundary_id


def resolve_era_window(
    era_id: str,
    *,
    as_of: Optional[datetime] = None,
    path: Path = eisv_eras.REGISTRY_PATH,
) -> EraWindow:
    """Resolve one single-era window `[start, end)` from `eisv_instrument_eras.json`."""
    now = (as_of or datetime.now(timezone.utc)).astimezone(timezone.utc)
    boundaries = eisv_eras.load_boundaries(path)
    target = next((b for b in boundaries if b.id == era_id), None)
    if target is None:
        raise EraResolutionError(f"era {era_id!r} is not in {path}")
    if not target.splits:
        raise EraResolutionError(
            f"era {era_id!r} has kind={target.kind!r} and does not define a splitting era"
        )

    untimed_splitting = any(b.splits and b.interval is None for b in boundaries)
    if target.interval is not None:
        start = target.interval[1]
        later_timed = [
            b.interval[0]
            for b in boundaries
            if b.splits and b.interval is not None and b.interval[0] > start
        ]
        end = min([now, *later_timed])
        if end <= start:
            raise EraResolutionError(
                f"era {era_id!r} window is empty ({start.isoformat()} .. {end.isoformat()})"
            )
        stamp_era = (
            _code_era_for(target.id, boundaries)
            if (not later_timed and untimed_splitting)
            else None
        )
        return EraWindow(era=target.id, start=start, end=end, stamp_era=stamp_era)

    timed_ends = [
        b.interval[1] for b in boundaries if b.splits and b.interval is not None
    ]
    if not timed_ends:
        raise EraResolutionError(
            f"era {era_id!r} has no preceding timed splitting boundary"
        )
    start = max(timed_ends)
    if now <= start:
        raise EraResolutionError(
            f"era {era_id!r} window is empty ({start.isoformat()} .. {now.isoformat()})"
        )
    return EraWindow(era=target.id, start=start, end=now, stamp_era=target.id)


def classify_era(row: Mapping[str, Any]) -> str:
    """Classify a shadow event into its estimator era without cross-era pooling.

    * Rows with a stamped `eisv_instrument.era` (or explicit `instrument_era`)
      take that era (`RK1`, `SN1`, `SH1`, ...).
    * Rows matched to a `core.agent_state` row with no `eisv_instrument` stamp
      predate `#2835` (`RK1`, 2026-10-16T02:59:50Z) and land in `pre_registry`.
    * Rows with no matched `core.agent_state` row (`sensor_class == no_state_row`)
      and no explicit stamp land in `no_state_row` so post-registry unmatched
      events never contaminate `pre_registry` or a stamped era.
    """
    stamp = _decode_mapping(row.get("eisv_instrument"))
    stamped_era = (
        (stamp.get("era") if stamp is not None else None)
        or row.get("instrument_era")
    )
    if stamped_era:
        return str(stamped_era)
    sensor_class = row.get("sensor_class") or UNMATCHED
    if sensor_class == UNMATCHED:
        return UNMATCHED
    return PRE_REGISTRY_ERA


def classify_settlement(
    row: Mapping[str, Any],
    *,
    min_updates: int = eisv_eras.DEFAULT_SETTLED_UPDATES,
) -> Tuple[str, str]:
    """Return `(binary_status, detail_status)` for a stamped row via `is_settled`."""
    stamp = _decode_mapping(row.get("eisv_instrument"))
    if stamp is None or not stamp.get("era"):
        return "unstamped", "unstamped"
    settled = eisv_eras.is_settled(stamp, min_updates=min_updates)
    if stamp.get("carried_from") is None:
        return "settled", "settled_fresh"
    if settled:
        return "settled", "settled_carried"
    return "unsettled", "unsettled_carried"


def classify_v_freshness(row: Mapping[str, Any]) -> Optional[str]:
    """Classify whether `V` stepped on this check-in or was held under `hold_unread`.

    Returns `"v_freshness_ambiguous"` when the matched `core.agent_state` row
    cannot be uniquely correlated to this shadow event: it fell outside
    `[e.ts, next_event_ts)` or at/before `prev_event_ts` (`strictly_bracketed`
    is False), the bracket did not hold a unique state row
    (`bracketed_state_count != 1`), `behavioral_eisv.updates` did not step by
    `+1` from the prior state row (`updates_contiguous` is False, e.g. after a
    failed state write followed by an unlogged check-in), or `behavioral_eisv.V`
    disagreed with `payload.current_v` beyond rounding tolerance.
    """
    v_readings = _int_or_none(row.get("v_readings"))
    v_since = _int_or_none(row.get("v_since_reading"))
    hold_unread = _bool_or_none(row.get("hold_unread"))
    if (
        v_readings is None
        and v_since is None
        and not hold_unread
        and not row.get("v_freshness_ambiguous")
    ):
        return None
    if _bool_or_none(row.get("v_freshness_ambiguous")) is True:
        return "v_freshness_ambiguous"
    if _bool_or_none(row.get("strictly_bracketed")) is False:
        return "v_freshness_ambiguous"
    if _bool_or_none(row.get("state_forward")) is False:
        return "v_freshness_ambiguous"
    bracketed_count = _int_or_none(row.get("bracketed_state_count"))
    if bracketed_count is not None and bracketed_count != 1:
        return "v_freshness_ambiguous"
    if _bool_or_none(row.get("updates_contiguous")) is False:
        return "v_freshness_ambiguous"
    cur_v = _float_or_none(row.get("current_v"))
    state_beh_v = _float_or_none(row.get("state_beh_v"))
    if (
        cur_v is not None
        and state_beh_v is not None
        and abs(state_beh_v - cur_v) > V_STATE_MATCH_TOL
    ):
        return "v_freshness_ambiguous"
    if (v_readings or 0) <= 0:
        return "v_never_read_in_era"
    since = v_since or 0
    if since <= 0:
        return "v_stepped_this_checkin"
    v_unscored = _bool_or_none(row.get("v_unscored"))
    if v_unscored is not None:
        return "v_held_stale_ge10" if v_unscored else "v_held_recent_lt10"
    v_passive = _int_or_none(row.get("v_passive_hold_ticks"))
    if v_passive is not None and v_passive > 0:
        passive = min(since, max(0, v_passive))
        effective_since = (since - passive) + 0.25 * passive
        if effective_since < STALE_AFTER_UPDATES - 1e-9:
            return "v_held_recent_lt10"
        return "v_held_stale_ge10"
    if since < STALE_AFTER_UPDATES:
        return "v_held_recent_lt10"
    return "v_held_stale_ge10"


def _ordered_eras(
    present: Iterable[str],
    *,
    path: Path = eisv_eras.REGISTRY_PATH,
) -> List[str]:
    present_set = set(present)
    registry_code_eras: List[str] = []
    for b in eisv_eras.load_boundaries(path):
        if b.splits and b.config_hash is None and b.id not in registry_code_eras:
            registry_code_eras.append(b.id)

    ordered: List[str] = []
    if PRE_REGISTRY_ERA in present_set:
        ordered.append(PRE_REGISTRY_ERA)
    for era_id in registry_code_eras:
        if era_id in present_set and era_id not in ordered:
            ordered.append(era_id)
    for era_id in sorted(present_set):
        if era_id not in ordered and era_id != UNMATCHED:
            ordered.append(era_id)
    if UNMATCHED in present_set:
        ordered.append(UNMATCHED)
    return ordered


def _ordered_sensor_classes(present: Iterable[str]) -> List[str]:
    present_set = set(present)
    ordered = [cls for cls in SENSOR_CLASS_ORDER if cls in present_set]
    ordered.extend(sorted(cls for cls in present_set if cls not in SENSOR_CLASS_ORDER))
    return ordered


def _classify_rk1_subwindow(
    row: Mapping[str, Any],
    *,
    rr1_interval: Optional[Tuple[datetime, datetime]],
    td1_interval: Optional[Tuple[datetime, datetime]],
) -> str:
    """Split stamped `RK1` rows across `RR1` (config_hash) and `TD1` (time boundary).

    `TD1` (#3185, 2026-11-03T23:06:02Z) moved no flag or config_hash, so rows on
    both sides carry `RK1:92a47c19ddf301d8` and must be separated by the
    registry's time boundary rather than stamp alone.
    """
    stamp = _decode_mapping(row.get("eisv_instrument"))
    inst_id = (stamp.get("id") if stamp is not None else None) or ""
    raw_ts = row.get("ts")
    ts: Optional[datetime] = None
    if isinstance(raw_ts, datetime):
        ts = raw_ts.astimezone(timezone.utc)
    elif isinstance(raw_ts, str):
        try:
            ts = _parse_iso_utc(raw_ts)
        except ValueError:
            ts = None

    if td1_interval is not None and ts is not None:
        td1_lo, td1_hi = td1_interval
        if ts >= td1_hi:
            return "TD1"
        if ts >= td1_lo:
            return "TD1_ambiguous"

    if inst_id.endswith(":a2579740d3bea62a"):
        return "RK1_pre_RR1"
    if rr1_interval is not None and ts is not None:
        rr1_lo, rr1_hi = rr1_interval
        if ts < rr1_lo:
            return "RK1_pre_RR1"
        if ts < rr1_hi:
            return "RR1_ambiguous"
    if inst_id.endswith(":92a47c19ddf301d8"):
        return "RR1_pre_TD1"
    return "RK1_other"


# ---------------------------------------------------------------------------
# Soak read
# ---------------------------------------------------------------------------


def _percentile(sorted_values: Sequence[float], q: float) -> float:
    if not sorted_values:
        return math.nan
    idx = q * (len(sorted_values) - 1)
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return sorted_values[lo]
    frac = idx - lo
    return sorted_values[lo] * (1 - frac) + sorted_values[hi] * frac


def summarize(
    rows: Iterable[Dict[str, Any]],
    *,
    include_per_agent: bool = True,
) -> Dict[str, Any]:
    """Aggregate shadow rows into the soak report. Pure; rows are payload
    dicts with an ``agent_id`` key (DB or JSONL provenance is identical)."""
    rows = list(rows)
    by_version: Counter = Counter(
        (row.get("statistic_version") or "unknown") for row in rows
    )

    # Everything below is v2-only; v1 used a one-sided statistic that the
    # proposal explicitly superseded, so pooling would corrupt every rate.
    v2 = [row for row in rows if row.get("statistic_version") == STATISTIC_VERSION]
    eligible = [row for row in v2 if row.get("eligible")]
    ineligible_reasons: Counter = Counter(
        (row.get("eligibility_reason") or "unknown")
        for row in v2
        if not row.get("eligible")
    )
    scale_sources: Counter = Counter(
        (row.get("scale_source") or "unknown") for row in eligible
    )

    magnitudes = sorted(
        float(row["v_deviation_magnitude"])
        for row in eligible
        if row.get("v_deviation_magnitude") is not None
    )
    would_actions: Counter = Counter(
        (row.get("would_action") or "none") for row in eligible
    )

    k_sweep = {
        k: sum(1 for m in magnitudes if m >= k) for k in K_SWEEP
    }

    p50_val = round(_percentile(magnitudes, 0.50), 3) if magnitudes else None
    p90_val = round(_percentile(magnitudes, 0.90), 3) if magnitudes else None
    p99_val = round(_percentile(magnitudes, 0.99), 3) if magnitudes else None
    max_val = round(magnitudes[-1], 3) if magnitudes else None
    mean_val = round(statistics.fmean(magnitudes), 3) if magnitudes else None

    per_agent: Dict[str, Dict[str, Any]] = {}
    grouped: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for row in eligible:
        grouped[row.get("agent_id") or "unknown"].append(row)
    n_agents_eligible = len(grouped)
    if include_per_agent:
        for agent_id, agent_rows in grouped.items():
            mags = sorted(
                float(r["v_deviation_magnitude"])
                for r in agent_rows
                if r.get("v_deviation_magnitude") is not None
            )
            e_vals = sorted(
                val
                for r in agent_rows
                if (val := _float_or_none(r.get("state_e"))) is not None
            )
            label = next(
                (
                    str(r.get("agent_label") or r.get("label"))
                    for r in agent_rows
                    if r.get("agent_label") or r.get("label")
                ),
                None,
            )
            agent_scales = Counter(
                (r.get("scale_source") or "unknown") for r in agent_rows
            )
            entry: Dict[str, Any] = {
                "n_eligible": len(agent_rows),
                "mean": round(statistics.fmean(mags), 3) if mags else None,
                "p50": round(_percentile(mags, 0.50), 3) if mags else None,
                "p90": round(_percentile(mags, 0.90), 3) if mags else None,
                "p99": round(_percentile(mags, 0.99), 3) if mags else None,
                "max": round(mags[-1], 3) if mags else None,
                "scale_floor": agent_scales.get("floor", 0),
                "scale_sample_std": agent_scales.get("sample_std", 0),
                "state_e_p50": round(_percentile(e_vals, 0.50), 4) if e_vals else None,
                "fired_pause": sum(1 for m in mags if m >= K_PAUSE),
                "fired_block": sum(1 for m in mags if m >= K_BLOCK),
                "fired_floor": sum(1 for m in mags if m >= K_FLOOR),
            }
            if label is not None:
                entry["label"] = label
            per_agent[agent_id] = entry

    # Agreement: only rows where BOTH sides are attributable. `agrees` is
    # tri-state; None rows are counted but never enter the rate.
    attributable = [row for row in eligible if row.get("agrees") is not None]
    agree_count = sum(1 for row in attributable if row["agrees"])
    divergence_by_family: Counter = Counter(
        (row.get("fleet_gate_family") or "unknown")
        for row in attributable
        if not row["agrees"]
    )

    fired_any = any(m >= K_PAUSE for m in magnitudes)
    floor_count = scale_sources.get("floor", 0)
    result: Dict[str, Any] = {
        "n_rows": len(rows),
        "by_statistic_version": dict(by_version),
        "n_v2": len(v2),
        "n_agents_v2": len({(r.get("agent_id") or "unknown") for r in v2}),
        "n_eligible": len(eligible),
        "n_agents_eligible": n_agents_eligible,
        "ineligible_reasons": dict(ineligible_reasons),
        "scale_sources": dict(scale_sources),
        "floor_scale_share": (
            round(floor_count / len(eligible), 4) if eligible else None
        ),
        "would_actions": dict(would_actions),
        "magnitude_percentiles": {
            "p50": p50_val,
            "p90": p90_val,
            "p99": p99_val,
            "max": max_val,
        },
        # Always pair mean with n and p50 (EISV claim-hygiene rule).
        "magnitude_summary": {
            "n": len(magnitudes),
            "p50": p50_val,
            "mean": mean_val,
            "p90": p90_val,
            "p99": p99_val,
            "max": max_val,
        },
        "k_sweep": k_sweep,
        "agreement": {
            "n_attributable": len(attributable),
            "n_unattributable": len(eligible) - len(attributable),
            "agree": agree_count,
            "diverge": len(attributable) - agree_count,
            "rate": (
                round(agree_count / len(attributable), 4) if attributable else None
            ),
            "divergence_by_fleet_family": dict(divergence_by_family),
        },
        "fired_any_at_k_pause": fired_any,
    }
    if include_per_agent:
        result["per_agent"] = per_agent
    return result


def summarize_unrecorded_agents(
    rows: Iterable[Dict[str, Any]],
    *,
    min_ineligible_rows: int = 10,
) -> Tuple[List[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Per-agent breakdown of `unrecorded` (`sensor_eisv_source` absent) rows.

    Emits individual entries for every untagged agent with `n_eligible >= 1` or
    `n_rows >= min_ineligible_rows`, and rolls up all remaining low-volume
    cold-start untagged identities (`n_eligible == 0` and `< min_ineligible_rows`
    rows) into a single aggregate summary dict so row accounting stays exact
    without multi-megabyte ephemeral UUID lists. Reports `state_json.E` medians
    (never `entropy`, which stores `S`) and flags `physical_e_lobe` when
    `state_e_p50 < 0.55`.
    """
    grouped: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for row in rows:
        grouped[row.get("agent_id") or "unknown"].append(row)

    items: List[Dict[str, Any]] = []
    rollup_agents = 0
    rollup_rows = 0
    rollup_v2 = 0
    rollup_inelig: Counter = Counter()
    rollup_e_vals: List[float] = []

    for agent_id, agent_rows in grouped.items():
        v2_rows = [r for r in agent_rows if r.get("statistic_version") == STATISTIC_VERSION]
        elig_rows = [r for r in v2_rows if r.get("eligible")]
        inelig_reasons = Counter(
            (r.get("eligibility_reason") or "unknown")
            for r in v2_rows
            if not r.get("eligible")
        )
        e_vals = sorted(
            val
            for r in agent_rows
            if (val := _float_or_none(r.get("state_e"))) is not None
        )
        if not elig_rows and len(agent_rows) < min_ineligible_rows:
            rollup_agents += 1
            rollup_rows += len(agent_rows)
            rollup_v2 += len(v2_rows)
            rollup_inelig.update(inelig_reasons)
            rollup_e_vals.extend(e_vals)
            continue

        mags = sorted(
            float(r["v_deviation_magnitude"])
            for r in elig_rows
            if r.get("v_deviation_magnitude") is not None
        )
        label = next(
            (
                str(r.get("agent_label") or r.get("label"))
                for r in agent_rows
                if r.get("agent_label") or r.get("label")
            ),
            None,
        )
        e_p50 = round(_percentile(e_vals, 0.50), 4) if e_vals else None
        entry: Dict[str, Any] = {
            "agent_id": agent_id,
            "n_rows": len(agent_rows),
            "n_v2": len(v2_rows),
            "n_eligible": len(elig_rows),
            "ineligible_reasons": dict(inelig_reasons),
            "state_e_n": len(e_vals),
            "state_e_p50": e_p50,
            "state_e_mean": round(statistics.fmean(e_vals), 4) if e_vals else None,
            "physical_e_lobe": bool(e_p50 is not None and e_p50 < 0.55),
            "magnitude_p50": round(_percentile(mags, 0.50), 3) if mags else None,
            "magnitude_mean": round(statistics.fmean(mags), 3) if mags else None,
            "magnitude_max": round(mags[-1], 3) if mags else None,
        }
        if label is not None:
            entry["label"] = label
        items.append(entry)

    items.sort(key=lambda item: (-item["n_rows"], item["agent_id"]))
    rollup: Optional[Dict[str, Any]] = None
    if rollup_agents > 0:
        rollup_e_vals.sort()
        rollup = {
            "n_agents": rollup_agents,
            "n_rows": rollup_rows,
            "n_v2": rollup_v2,
            "n_eligible": 0,
            "ineligible_reasons": dict(rollup_inelig),
            "state_e_n": len(rollup_e_vals),
            "state_e_p50": (
                round(_percentile(rollup_e_vals, 0.50), 4)
                if rollup_e_vals
                else None
            ),
            "state_e_mean": (
                round(statistics.fmean(rollup_e_vals), 4)
                if rollup_e_vals
                else None
            ),
        }
    return items, rollup


def summarize_by_sensor_class(
    rows: Iterable[Dict[str, Any]],
    *,
    include_per_agent: bool = True,
) -> Dict[str, Any]:
    """``summarize`` per sensor class; the classes are never pooled.

    The physical and behavioral instruments write V at different levels and
    with different per-agent spread, so a pooled k sweep or percentile is a
    mixture, and one high-volume agent of either class dominates it.
    """
    grouped: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for row in rows:
        grouped[row.get("sensor_class") or UNMATCHED].append(row)
    ordered = _ordered_sensor_classes(grouped.keys())
    report: Dict[str, Any] = {
        "sensor_class_counts": {cls: len(grouped[cls]) for cls in ordered},
        "by_sensor_class": {
            cls: summarize(grouped[cls], include_per_agent=include_per_agent)
            for cls in ordered
        },
    }
    if UNRECORDED in grouped and include_per_agent:
        unrec_items, unrec_rollup = summarize_unrecorded_agents(grouped[UNRECORDED])
        report["unrecorded_agents"] = unrec_items
        if unrec_rollup is not None:
            report["unrecorded_low_volume_rollup"] = unrec_rollup
    return report


def summarize_by_era_and_sensor(
    rows: Iterable[Dict[str, Any]],
    *,
    registry_path: Path = eisv_eras.REGISTRY_PATH,
) -> Dict[str, Any]:
    """Stratify shadow rows by estimator era AND sensor class (never pooling).

    Preserves top-level ``sensor_class_counts`` and ``by_sensor_class`` for CLI
    compatibility while adding ``era_counts`` and ``by_era`` (separating
    `pre_registry` v2, `RK1`, `SN1`, `SH1`, and `no_state_row`), per-era
    settlement splits (`settled` vs `unsettled` via `eisv_eras.is_settled`),
    `SH1` held-axis V freshness diagnostics, `RK1` `RR1`/`TD1` sub-window
    accounting, and untagged (`unrecorded`) agent callouts.
    """
    materialized = list(rows)
    sensor_top = summarize_by_sensor_class(materialized)

    by_era_rows: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for row in materialized:
        by_era_rows[classify_era(row)].append(row)

    ordered_eras = _ordered_eras(by_era_rows.keys(), path=registry_path)
    boundaries = {b.id: b for b in eisv_eras.load_boundaries(registry_path)}
    rr1_interval = boundaries["RR1"].interval if "RR1" in boundaries else None
    td1_interval = boundaries["TD1"].interval if "TD1" in boundaries else None

    by_era: Dict[str, Any] = {}
    for era in ordered_eras:
        era_rows = by_era_rows[era]
        era_sensor = summarize_by_sensor_class(era_rows)
        by_ver = Counter(
            (r.get("statistic_version") or "unknown") for r in era_rows
        )
        v2_rows = [
            r for r in era_rows if r.get("statistic_version") == STATISTIC_VERSION
        ]
        elig_rows = [r for r in v2_rows if r.get("eligible")]
        inst_ids = Counter(
            str(stamp.get("id"))
            for r in era_rows
            if (stamp := _decode_mapping(r.get("eisv_instrument"))) is not None
            and stamp.get("id")
        )

        era_entry: Dict[str, Any] = {
            "n_rows": len(era_rows),
            "by_statistic_version": dict(by_ver),
            "n_v2": len(v2_rows),
            "n_pre_v2_excluded": len(era_rows) - len(v2_rows),
            "n_eligible": len(elig_rows),
            "instrument_id_counts": dict(sorted(inst_ids.items())),
            **era_sensor,
        }

        if era not in {PRE_REGISTRY_ERA, UNMATCHED}:
            settle_binary_rows: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
            settle_detail_counts: Counter = Counter()
            for r in era_rows:
                binary_state, detail_state = classify_settlement(r)
                settle_binary_rows[binary_state].append(r)
                settle_detail_counts[detail_state] += 1
            era_entry["settlement_counts"] = {
                k: len(settle_binary_rows[k])
                for k in ("settled", "unsettled", "unstamped")
                if k in settle_binary_rows
            }
            era_entry["settlement_detail_counts"] = dict(
                sorted(settle_detail_counts.items())
            )
            era_entry["by_settlement"] = {
                k: summarize_by_sensor_class(
                    settle_binary_rows[k], include_per_agent=False
                )
                for k in ("settled", "unsettled")
                if k in settle_binary_rows
            }

        beh_rows = [
            r for r in v2_rows if (r.get("sensor_class") or UNMATCHED) == "behavioral"
        ]
        freshness_groups: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for r in beh_rows:
            bucket = classify_v_freshness(r)
            if bucket is not None:
                freshness_groups[bucket].append(r)
        if freshness_groups:
            ordered_fresh = [
                k for k in V_FRESHNESS_ORDER if k in freshness_groups
            ] + sorted(k for k in freshness_groups if k not in V_FRESHNESS_ORDER)
            count_keys = list(V_FRESHNESS_ORDER) + sorted(
                k for k in freshness_groups if k not in V_FRESHNESS_ORDER
            )
            era_entry["behavioral_v_freshness_counts"] = {
                k: len(freshness_groups.get(k, ())) for k in count_keys
            }
            era_entry["behavioral_v_freshness"] = {
                k: summarize(freshness_groups[k], include_per_agent=False)
                for k in ordered_fresh
            }

        if era == "RK1":
            sub_groups: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
            for r in era_rows:
                sub_groups[
                    _classify_rk1_subwindow(
                        r, rr1_interval=rr1_interval, td1_interval=td1_interval
                    )
                ].append(r)
            if len(sub_groups) > 1 or "TD1" in sub_groups or "RR1_pre_TD1" in sub_groups:
                sub_order = [
                    k
                    for k in (
                        "RK1_pre_RR1",
                        "RR1_ambiguous",
                        "RR1_pre_TD1",
                        "TD1_ambiguous",
                        "TD1",
                        "RK1_other",
                    )
                    if k in sub_groups
                ]
                era_entry["rk1_subwindows"] = {
                    k: summarize_by_sensor_class(
                        sub_groups[k], include_per_agent=False
                    )
                    for k in sub_order
                }

        by_era[era] = era_entry

    total_v2 = sum(
        1 for r in materialized if r.get("statistic_version") == STATISTIC_VERSION
    )
    multiple_stamped_or_pre = (
        len([e for e in ordered_eras if e != UNMATCHED]) > 1
    )
    return {
        "n_rows": len(materialized),
        "n_v2": total_v2,
        "n_pre_v2_excluded": len(materialized) - total_v2,
        "pooled_across_eras": multiple_stamped_or_pre,
        "era_counts": {era: len(by_era_rows[era]) for era in ordered_eras},
        "by_era": by_era,
        **sensor_top,
    }


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def _render_unrecorded_callout(
    unrecorded_agents: Sequence[Mapping[str, Any]],
    low_volume_rollup: Optional[Mapping[str, Any]] = None,
) -> List[str]:
    if not unrecorded_agents and not low_volume_rollup:
        return []
    rollup_rows = int((low_volume_rollup or {}).get("n_rows", 0))
    rollup_agents = int((low_volume_rollup or {}).get("n_agents", 0))
    total_rows = sum(int(a["n_rows"]) for a in unrecorded_agents) + rollup_rows
    total_elig = sum(int(a["n_eligible"]) for a in unrecorded_agents)
    total_agents = len(unrecorded_agents) + rollup_agents
    lines: List[str] = []
    if total_elig > 0:
        lines.append(
            f"UNTAGGED (sensor_eisv_source absent) CALLOUT: {total_rows} matched state rows "
            f"({total_elig} eligible v2 across {total_agents} agent(s)) lacked "
            "sensor_eisv_source and are isolated in `unrecorded` rather than pooled into "
            "`behavioral` or `physical`:"
        )
    else:
        lines.append(
            f"UNTAGGED (sensor_eisv_source absent) NOTE: {total_rows} matched state rows "
            f"across {total_agents} agent(s) lacked sensor_eisv_source; "
            "0 rows were eligible."
        )
    for item in unrecorded_agents[:10]:
        label_str = f" ({item['label']})" if item.get("label") else ""
        lobe_str = " [physical_e_lobe]" if item.get("physical_e_lobe") else ""
        e_str = (
            f", state_json.E n={item['state_e_n']} p50={item['state_e_p50']} mean={item['state_e_mean']}{lobe_str}"
            if item.get("state_e_p50") is not None
            else ""
        )
        z_str = (
            f", |z| n={item['n_eligible']} p50={item['magnitude_p50']} "
            f"mean={item['magnitude_mean']} max={item['magnitude_max']}"
            if item["n_eligible"] > 0
            else f", ineligible={item['ineligible_reasons']}"
        )
        lines.append(
            f"  untagged agent {item['agent_id'][:12]}{label_str}: "
            f"rows={item['n_rows']}, v2={item['n_v2']}, eligible={item['n_eligible']}"
            f"{e_str}{z_str}"
        )
    if len(unrecorded_agents) > 10:
        lines.append(
            f"  ... plus {len(unrecorded_agents) - 10} more high-volume untagged agent(s)"
        )
    if low_volume_rollup is not None:
        lines.append(
            f"  cold-start/low-volume untagged rollup (<10 rows, 0 eligible): "
            f"agents={low_volume_rollup['n_agents']}, rows={low_volume_rollup['n_rows']}, "
            f"v2={low_volume_rollup['n_v2']}, state_json.E n={low_volume_rollup['state_e_n']} "
            f"p50={low_volume_rollup['state_e_p50']} mean={low_volume_rollup['state_e_mean']}, "
            f"ineligible={low_volume_rollup['ineligible_reasons']}"
        )
    return lines


def render_by_sensor_class(report: Dict[str, Any]) -> str:
    lines = ["== coherence gate shadow — soak read, per sensor class =="]
    lines.extend(report.get("eisv_era_provenance") or [])
    lines.append(f"rows by sensor class: {report['sensor_class_counts']}")
    if report.get("unrecorded_agents") or report.get("unrecorded_low_volume_rollup"):
        lines.extend(
            _render_unrecorded_callout(
                report.get("unrecorded_agents") or (),
                report.get("unrecorded_low_volume_rollup"),
            )
        )
    if not report["by_sensor_class"]:
        lines.append("no rows")
    for cls, summary in report["by_sensor_class"].items():
        lines.append("")
        lines.append(f"## sensor class: {cls}")
        lines.append(render(summary))
    return "\n".join(lines)


def render_soak_report(report: Dict[str, Any]) -> str:
    lines = ["== coherence gate shadow — era- and sensor-split soak read =="]
    lines.extend(report.get("eisv_era_provenance") or [])
    lines.append(
        f"total rows: {report['n_rows']}  v2: {report['n_v2']}  "
        f"pre-v2 excluded: {report['n_pre_v2_excluded']}"
    )
    lines.append(f"rows by era: {report['era_counts']}")
    lines.append(f"rows by sensor class (all eras in window): {report['sensor_class_counts']}")
    if report.get("pooled_across_eras"):
        lines.append(
            "NOTE: window spans multiple estimator eras; read per-era × per-sensor "
            "slices below (top-level `by_sensor_class` is retained for CLI schema "
            "compatibility only and must never be cited as a single-instrument sample)."
        )
    if not report.get("by_era"):
        lines.append("no rows")
    for era, era_data in report.get("by_era", {}).items():
        lines.append("")
        lines.append(f"=== era: {era} ===")
        lines.append(
            f"era rows: {era_data['n_rows']}  v2: {era_data['n_v2']}  "
            f"pre-v2 excluded: {era_data['n_pre_v2_excluded']}  "
            f"eligible: {era_data['n_eligible']}  "
            f"by sensor: {era_data['sensor_class_counts']}"
        )
        if era_data.get("instrument_id_counts"):
            lines.append(f"instrument ids: {era_data['instrument_id_counts']}")
        if era_data.get("settlement_counts"):
            lines.append(
                f"settlement (is_settled, min_updates={eisv_eras.DEFAULT_SETTLED_UPDATES}): "
                f"{era_data['settlement_counts']}  detail={era_data.get('settlement_detail_counts')}"
            )
            for s_key, s_rep in era_data.get("by_settlement", {}).items():
                s_parts = []
                for cls, cls_sum in s_rep["by_sensor_class"].items():
                    ms = cls_sum["magnitude_summary"]
                    s_parts.append(
                        f"{cls}(n_elig={cls_sum['n_eligible']}, p50={ms['p50']}, "
                        f"mean={ms['mean']}, max={ms['max']})"
                    )
                lines.append(f"  {s_key}: " + "; ".join(s_parts))
        if era_data.get("behavioral_v_freshness"):
            lines.append("behavioral V freshness under hold_unread:")
            for f_key, f_sum in era_data["behavioral_v_freshness"].items():
                ms = f_sum["magnitude_summary"]
                lines.append(
                    f"  {f_key}: v2={f_sum['n_v2']}, eligible={f_sum['n_eligible']} "
                    f"(agents={f_sum['n_agents_eligible']}), p50={ms['p50']}, "
                    f"mean={ms['mean']}, p90={ms['p90']}, p99={ms['p99']}, "
                    f"max={ms['max']}, would_actions={f_sum['would_actions']}"
                )
        if era_data.get("rk1_subwindows"):
            lines.append("RK1 registry sub-windows (RR1 config_hash + TD1 time split):")
            for sub_name, sub_rep in era_data["rk1_subwindows"].items():
                sub_parts = [
                    f"{cls}(v2={s['n_v2']}, elig={s['n_eligible']}, p50={s['magnitude_percentiles']['p50']}, max={s['magnitude_percentiles']['max']})"
                    for cls, s in sub_rep["by_sensor_class"].items()
                ]
                lines.append(f"  {sub_name}: " + "; ".join(sub_parts))
        if era_data.get("unrecorded_agents") or era_data.get("unrecorded_low_volume_rollup"):
            lines.extend(
                _render_unrecorded_callout(
                    era_data.get("unrecorded_agents") or (),
                    era_data.get("unrecorded_low_volume_rollup"),
                )
            )
        for cls, summary in era_data["by_sensor_class"].items():
            lines.append("")
            lines.append(f"## era={era} · sensor class: {cls}")
            lines.append(render(summary))

    lines.append("")
    lines.append(
        "POLICY & SEQUENCING GUARD: measurement-only read. Choosing k remains an open "
        "operator policy call (proposal section 4), and per-agent thresholds must land "
        "in the SAME change as any signal repair, never after."
    )
    if "positive_control" in report:
        lines.append("")
        lines.append(render_positive_control(report["positive_control"]))
    return "\n".join(lines)


def render(summary: Dict[str, Any]) -> str:
    per_agent_map = summary.get("per_agent")
    n_agents_elig = (
        summary["n_agents_eligible"]
        if "n_agents_eligible" in summary
        else len(per_agent_map or {})
    )
    lines = ["== coherence gate shadow — soak read =="]
    lines.extend(summary.get("eisv_era_provenance") or [])
    lines.append(f"rows: {summary['n_rows']}  by version: {summary['by_statistic_version']}")
    lines.append(
        f"v2 rows: {summary['n_v2']}  eligible: {summary['n_eligible']} "
        f"(agents: {n_agents_elig})  "
        f"ineligible: {summary['ineligible_reasons']}"
    )
    floor_share = summary.get("floor_scale_share")
    share_note = (
        f" (floor share={100.0 * floor_share:.1f}%)"
        if floor_share is not None
        else ""
    )
    lines.append(f"scale source (eligible): {summary['scale_sources']}{share_note}")
    lines.append(f"would-action counts: {summary['would_actions']}")
    ms = summary.get("magnitude_summary") or {}
    lines.append(
        f"|z| summary (n={ms.get('n', summary['n_eligible'])}, p50={summary['magnitude_percentiles']['p50']}, "
        f"mean={ms.get('mean')}): percentiles={summary['magnitude_percentiles']}"
    )
    lines.append("k sweep (eligible rows with |z| >= k):")
    for k, count in summary["k_sweep"].items():
        n = summary["n_eligible"] or 1
        marker = ""
        if k == K_PAUSE:
            marker = "   <- k_pause"
        elif k == K_BLOCK:
            marker = "   <- k_block"
        elif k == K_FLOOR:
            marker = "   <- k_floor"
        lines.append(f"  k={k:>4}: {count:>6}  ({100.0 * count / n:.3f}%){marker}")
    if per_agent_map is not None:
        lines.append("per-agent (eligible):")
        for agent_id, stats in sorted(per_agent_map.items()):
            label_suffix = f" ({stats['label']})" if stats.get("label") else ""
            lines.append(
                f"  {agent_id[:12]:>12}{label_suffix}  n={stats['n_eligible']:>5}  "
                f"p50={stats['p50']}  mean={stats.get('mean')}  "
                f"p90={stats['p90']}  p99={stats['p99']}  "
                f"max={stats['max']}  fired(pause/block/floor)="
                f"{stats['fired_pause']}/{stats['fired_block']}/{stats['fired_floor']}"
            )
    else:
        lines.append("per-agent (eligible): omitted in compact summary")
    agr = summary["agreement"]
    lines.append(
        f"agreement (attributable rows only): {agr['agree']}/{agr['n_attributable']}"
        f" = {agr['rate']}  (unattributable excluded: {agr['n_unattributable']})"
    )
    if agr["divergence_by_fleet_family"]:
        lines.append(f"  divergence by fleet family: {agr['divergence_by_fleet_family']}")
    if not summary["fired_any_at_k_pause"]:
        lines.append(
            "\nUNFAIR ZERO GUARD: no eligible row reached k_pause during this soak."
            "\nSilence is NOT evidence the gate is useless — the lever is untested"
            "\non this traffic. Run --positive-control to confirm the instrument"
            "\nfires on injected excursions before concluding anything (proposal"
            "\nsection 6, step 4)."
        )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Positive control — drives the REAL evaluate() path, no mocks of the logic
# ---------------------------------------------------------------------------


@dataclass
class _SyntheticBehavioral:
    """Minimal stand-in carrying exactly the attributes evaluate() reads."""

    V_history: List[float] = field(default_factory=list)
    V: float = 0.0
    is_baselined: bool = True
    alphas: Optional[Any] = None


def _out_of_domain(behavioral: _SyntheticBehavioral) -> List[float]:
    """Values in a synthetic state that V's clamp would never allow.

    ``BehavioralEISV.update`` clamps V to ``[V_MIN, V_MAX]``, so a control
    scenario built outside that interval is exercising a state the deployed
    system cannot reach. Firing from it proves nothing about the tier.
    """
    values = list(behavioral.V_history) + [behavioral.V]
    return [v for v in values if v < V_MIN or v > V_MAX]


def _sample_sd_history(
    base: float, spread: float, magnitude_sigma: float, n: int = 61
) -> _SyntheticBehavioral:
    """Excursion scored against an *empirical* sd (``scale_source=sample_std``).

    Alternating +/- spread around base gives a sample sd of essentially
    ``spread``, so the injected displacement lands at a predictable
    standardized magnitude when spread dominates the calibrated floor.
    """
    prior = [base + spread * (1 if i % 2 == 0 else -1) for i in range(n - 1)]
    current = base + magnitude_sigma * spread
    return _SyntheticBehavioral(V_history=prior + [current], V=current)


def _floor_scale_history(
    base: float, magnitude_sigma: float, n: int = 61
) -> _SyntheticBehavioral:
    """Excursion scored against the calibrated floor (``scale_source=floor``).

    This is the regime real traffic overwhelmingly occupies -- 6,343 of 6,510
    eligible rows in the six-day read -- so tier reachability has to be shown
    *here*, not only in the rarer empirical-sd regime. The prior is near
    constant, so its sample sd falls below the floor and the floor supplies the
    scale; the displacement is then expressed in floor units directly.
    """
    floor = eisv_min_std_for_dimension("V", None)
    jitter = floor / 25.0
    prior = [base + jitter * (1 if i % 2 == 0 else -1) for i in range(n - 1)]
    current = base + magnitude_sigma * floor
    return _SyntheticBehavioral(V_history=prior + [current], V=current)


def reachability_report(alphas: Optional[Any] = None) -> Dict[str, Any]:
    """Arithmetic check that each selected k is attainable at all.

    Independent of any injected excursion, and the one check in this file that
    a bad k choice cannot satisfy by construction. Necessary, not sufficient:
    it says the tier *can* be reached, never that traffic reaches it.
    """
    tiers = selected_k_reachability(alphas)
    return {
        "max_attainable_magnitude": max_attainable_magnitude(alphas),
        "tiers": tiers,
        "all_attainable": all(t["attainable"] for t in tiers.values()),
    }


def positive_control() -> List[Dict[str, Any]]:
    """Scenario table proving the shadow statistic fires at each tier.

    Three properties this table is built to preserve, each of which an earlier
    version did not have:

    * **Every scenario stays inside V's clamped domain.** The excursion is
      injected in units of k, so raising k raises the injected value with it.
      Without a domain guard the table reports a tier as reachable from a state
      ``BehavioralEISV`` can never produce.
    * **Each tier is exercised in the floor-scale regime**, which is where
      nearly all observed eligible rows live. Showing a tier fires only against
      an empirical sd leaves the dominant regime untested.
    * **The control can fail.** A k above the arithmetic ceiling, or one whose
      excursion leaves V's domain, is reported as FAIL rather than absorbed.

    Spread 0.12 in the empirical-sd scenarios keeps the sd above the calibrated
    V floor (so the regime is genuinely ``sample_std``) while leaving the top
    tier's injected value inside ``[V_MIN, V_MAX]``.
    """
    spread = 0.12
    scenarios = [
        ("quiet_baseline", _sample_sd_history(0.0, spread, 0.0), "proceed"),
        # Empirical-sd regime: sd dominates the floor.
        ("pause_tier", _sample_sd_history(0.0, spread, K_PAUSE + 0.5), "coherence_pause"),
        ("block_tier", _sample_sd_history(0.0, spread, K_BLOCK + 0.5), "hard_block"),
        ("floor_tier", _sample_sd_history(0.0, spread, K_FLOOR + 0.5), "hard_block_floor"),
        # Floor-scale regime: the regime nearly all real eligible rows occupy.
        # Each tier must be reachable here too, from an in-domain state.
        (
            "pause_tier_floor_scale",
            _floor_scale_history(0.0, K_PAUSE + 0.5),
            "coherence_pause",
        ),
        (
            "block_tier_floor_scale",
            _floor_scale_history(0.0, K_BLOCK + 0.5),
            "hard_block",
        ),
        (
            "floor_tier_floor_scale",
            _floor_scale_history(0.0, K_FLOOR + 0.5),
            "hard_block_floor",
        ),
        (
            "immature_baseline",
            _SyntheticBehavioral(V_history=[0.1] * 61, V=0.1, is_baselined=False),
            "ineligible",
        ),
        (
            "short_history",
            _SyntheticBehavioral(
                V_history=[0.1] * (RECENT_MIN_SAMPLES - 1), V=0.1
            ),
            "ineligible",
        ),
    ]

    floor_scale_expected = {
        "pause_tier_floor_scale",
        "block_tier_floor_scale",
        "floor_tier_floor_scale",
    }

    results = []
    for name, behavioral, expectation in scenarios:
        outside = _out_of_domain(behavioral)
        outcome = evaluate(behavioral, fleet_action="proceed")
        reason = None
        if outside:
            # Never let an out-of-domain state certify a tier, however the
            # comparison came out.
            passed = False
            reason = (
                f"scenario leaves V's domain [{V_MIN}, {V_MAX}]: "
                f"{sorted({round(v, 3) for v in outside})}"
            )
        elif expectation == "ineligible":
            passed = not outcome["eligible"]
        else:
            passed = outcome["eligible"] and outcome["would_action"] == expectation
            if passed and name in floor_scale_expected:
                passed = outcome["scale_source"] == "floor"
                if not passed:
                    reason = (
                        "scenario was meant to exercise the floor-scale regime "
                        f"but scored against {outcome['scale_source']}"
                    )
        results.append(
            {
                "scenario": name,
                "expected": expectation,
                "would_action": outcome.get("would_action"),
                "eligible": outcome.get("eligible"),
                "scale_source": outcome.get("scale_source"),
                "magnitude": outcome.get("v_deviation_magnitude"),
                "in_domain": not outside,
                "reason": reason,
                "passed": passed,
            }
        )

    # The arithmetic reachability of each tier, as its own reportable row.
    reach = reachability_report()
    for tier_name, tier in reach["tiers"].items():
        results.append(
            {
                "scenario": f"reachable::{tier_name}",
                "expected": f"k <= {reach['max_attainable_magnitude']}",
                "would_action": None,
                "eligible": None,
                "scale_source": "floor",
                "magnitude": tier["k"],
                "in_domain": True,
                "reason": (
                    None
                    if tier["attainable"]
                    else (
                        f"k={tier['k']} exceeds the maximum attainable magnitude "
                        f"{reach['max_attainable_magnitude']}; no state can reach it"
                    )
                ),
                "passed": tier["attainable"],
                "required_v_deviation_at_floor_scale": tier[
                    "required_v_deviation_at_floor_scale"
                ],
            }
        )
    return results


def render_positive_control(results: List[Dict[str, Any]]) -> str:
    lines = ["== coherence gate shadow — positive control =="]
    for r in results:
        lines.append(
            f"  [{'PASS' if r['passed'] else 'FAIL'}] {r['scenario']}: "
            f"expected {r['expected']}, got would_action={r['would_action']} "
            f"(eligible={r['eligible']}, scale={r['scale_source']}, "
            f"|z|={r['magnitude']})"
        )
        if r.get("required_v_deviation_at_floor_scale") is not None:
            lines.append(
                "         means |V_current - mean(V_recent_prior)| >= "
                f"{r['required_v_deviation_at_floor_scale']} at floor scale"
            )
        if r.get("reason"):
            lines.append(f"         reason: {r['reason']}")
    ok = all(r["passed"] for r in results)
    lines.append(
        "instrument CAN fire at every tier, from in-domain states, in the "
        "floor-scale regime real traffic occupies — soak silence is informative"
        if ok
        else "instrument FAILED a control scenario — soak silence is NOT interpretable"
    )
    lines.append(
        "NOTE: this control shows each tier is reachable. It does NOT show that "
        "observed traffic reaches it, and a k selected for quietness will still "
        "pass here. Reachability is necessary, never sufficient."
    )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# IO
# ---------------------------------------------------------------------------


def load_jsonl(path: str) -> List[Dict[str, Any]]:
    rows = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def _row_from_record(
    record: Mapping[str, Any], *, include_labels: bool = False
) -> Dict[str, Any]:
    payload = record["payload"]
    if isinstance(payload, str):
        payload = json.loads(payload)
    row = dict(payload or {})
    row.setdefault("agent_id", record["agent_id"])
    ts = record.get("ts")
    if isinstance(ts, datetime):
        row["ts"] = ts.astimezone(timezone.utc).isoformat()
    elif ts is not None:
        row["ts"] = str(ts)
    if include_labels and record.get("agent_label"):
        row["agent_label"] = record["agent_label"]
    matched_state = bool(record.get("matched_state"))
    row["sensor_class"] = (
        (record.get("sensor_class") or UNRECORDED) if matched_state else UNMATCHED
    )
    inst = _decode_mapping(record.get("eisv_instrument"))
    if inst is not None:
        row["eisv_instrument"] = dict(inst)
    state_e = _float_or_none(record.get("state_e_raw"))
    if state_e is not None:
        row["state_e"] = state_e
    hold_unread = _bool_or_none(record.get("hold_unread_raw"))
    if hold_unread is not None:
        row["hold_unread"] = hold_unread
    v_readings = _int_or_none(record.get("v_readings_raw"))
    if v_readings is not None:
        row["v_readings"] = v_readings
    v_since = _int_or_none(record.get("v_since_raw"))
    if v_since is not None:
        row["v_since_reading"] = v_since
    v_unscored = _bool_or_none(record.get("v_unscored_raw"))
    if v_unscored is not None:
        row["v_unscored"] = v_unscored
    v_passive = _int_or_none(record.get("v_passive_hold_raw"))
    if v_passive is not None:
        row["v_passive_hold_ticks"] = v_passive
    state_beh_v = _float_or_none(record.get("state_beh_v_raw"))
    if state_beh_v is not None:
        row["state_beh_v"] = state_beh_v
    strictly_bracketed = _bool_or_none(record.get("strictly_bracketed"))
    if strictly_bracketed is not None:
        row["strictly_bracketed"] = strictly_bracketed
    state_forward = _bool_or_none(record.get("state_forward"))
    if state_forward is not None:
        row["state_forward"] = state_forward
    bracketed_count = _int_or_none(record.get("bracketed_state_count"))
    if bracketed_count is not None:
        row["bracketed_state_count"] = bracketed_count
    cur_updates = _int_or_none(record.get("cur_updates_raw"))
    prev_updates = _int_or_none(record.get("prev_updates_raw"))
    if record.get("updates_contiguous") is not None:
        updates_contiguous = _bool_or_none(record.get("updates_contiguous"))
    elif cur_updates is not None:
        updates_contiguous = (
            (cur_updates == 1)
            if prev_updates is None
            else (cur_updates - prev_updates == 1)
        )
    else:
        updates_contiguous = None
    if updates_contiguous is not None:
        row["updates_contiguous"] = updates_contiguous
    cur_v = _float_or_none(row.get("current_v"))
    if matched_state and (
        v_readings is not None or v_since is not None or hold_unread
    ):
        v_mismatch = (
            cur_v is not None
            and (
                state_beh_v is None
                or abs(state_beh_v - cur_v) > V_STATE_MATCH_TOL
            )
        )
        if (
            strictly_bracketed is False
            or state_forward is False
            or v_mismatch
            or (bracketed_count is not None and bracketed_count != 1)
            or updates_contiguous is False
        ):
            row["v_freshness_ambiguous"] = True
    return row


async def fetch_rows(
    db_url: str,
    start: datetime,
    end: datetime,
    allow_cross: Optional[str] = None,
    *,
    state_start: Optional[datetime] = None,
    state_end: Optional[datetime] = None,
    stamp_era: Optional[str] = None,
    include_labels: bool = False,
) -> Optional[Tuple[List[Dict[str, Any]], List[str]]]:
    """Rows in ``[start, end)`` and the era provenance lines.

    Returns None after printing a refusal when the window's rows carry more
    than one stamped instrument id and no reason was given.
    """
    try:
        import asyncpg
    except ImportError:
        print(
            "error: asyncpg not installed. Install with `pip install asyncpg`,"
            " or use --input with a JSONL export.",
            file=sys.stderr,
        )
        raise SystemExit(1)

    effective_state_start = (
        state_start if state_start is not None else start - JOIN_SLACK
    )
    effective_state_end = (
        state_end
        if state_end is not None
        else end + JOIN_SLACK + timedelta(microseconds=1)
    )
    stamp_filtered = stamp_era is not None

    conn = await asyncpg.connect(db_url)
    try:
        # One read-only REPEATABLE READ snapshot: the instrument-id check and the
        # read below see the same committed rows.
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            if stamp_era is None:
                id_rows = await conn.fetch(
                    eisv_era_sql.instrument_id_counts_sql(
                        "$1::timestamptz", "$2::timestamptz", include_synthetic=True
                    ),
                    effective_state_start,
                    effective_state_end,
                )
            else:
                id_rows = await conn.fetch(
                    STAMP_FILTERED_ID_COUNTS_SQL,
                    effective_state_start,
                    effective_state_end,
                    stamp_era,
                )
            era_lines = eisv_eras.check_window(
                effective_state_start,
                effective_state_end,
                allow_cross=allow_cross,
                stamp_filtered=stamp_filtered,
                id_counts={r["instrument_id"]: r["n"] for r in id_rows},
            )
            if era_lines is None:
                return None
            records = await conn.fetch(
                FETCH_QUERY,
                start,
                end,
                effective_state_start,
                effective_state_end,
                stamp_era,
            )
    finally:
        await conn.close()

    rows = [
        _row_from_record(record, include_labels=include_labels) for record in records
    ]
    return rows, era_lines


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--db-url",
        default=os.environ.get("GOVERNANCE_DATABASE_URL", DEFAULT_DB_URL),
    )
    parser.add_argument("--window-days", type=int, default=DEFAULT_WINDOW_DAYS)
    parser.add_argument(
        "--era",
        default=None,
        help="single EISV instrument era id from config/eisv_instrument_eras.json (e.g. SH1, SN1, RK1)",
    )
    parser.add_argument(
        "--since",
        default=None,
        help="explicit UTC window start ISO-8601 timestamp (overrides --window-days)",
    )
    parser.add_argument(
        "--until",
        default=None,
        help="explicit UTC window end ISO-8601 timestamp (default: now)",
    )
    parser.add_argument(
        "--stamp-era",
        default=None,
        help="optional filter on state_json->'eisv_instrument'->>'era' (e.g. SH1)",
    )
    parser.add_argument(
        "--input",
        help="JSONL export of coherence_gate_shadow payloads (bypasses the DB)",
    )
    parser.add_argument(
        "--positive-control",
        action="store_true",
        help="run the injected-excursion control scenarios only (no DB)",
    )
    parser.add_argument(
        "--with-positive-control",
        action="store_true",
        help="attach --positive-control scenarios and reachability to the soak report",
    )
    parser.add_argument(
        "--include-labels",
        action="store_true",
        help="include core.identities metadata labels on per-agent entries (local operator inspection only; omitted by default for repo-scope neutrality)",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="optional path to write JSON output",
    )
    parser.add_argument("--json", action="store_true", help="emit JSON")
    eisv_eras.add_cross_era_argument(parser)
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)

    if args.positive_control:
        results = positive_control()
        payload_text = json.dumps(results, indent=2)
        if args.output:
            Path(args.output).write_text(payload_text + "\n", encoding="utf-8")
        print(payload_text if args.json else render_positive_control(results))
        return 0 if all(r["passed"] for r in results) else 1

    if args.era and args.since:
        print("refused: --era and --since are mutually exclusive", file=sys.stderr)
        return 2

    if args.input:
        rows = load_jsonl(args.input)
        era_lines = [
            "EISV instrument window: not checked (--input export carries no window)."
        ]
        window_meta: Optional[Dict[str, Any]] = None
    else:
        try:
            end = (
                _parse_iso_utc(args.until)
                if args.until
                else datetime.now(timezone.utc)
            )
            if args.era:
                era_win = resolve_era_window(args.era, as_of=end)
                start = era_win.start
                end = era_win.end
                state_start = start
                state_end = end
                stamp_era = args.stamp_era or era_win.stamp_era
            elif args.since:
                start = _parse_iso_utc(args.since)
                if end <= start:
                    raise EraResolutionError("window --until must be after --since")
                state_start = start - JOIN_SLACK
                state_end = end + JOIN_SLACK + timedelta(microseconds=1)
                stamp_era = args.stamp_era
            else:
                start = end - timedelta(days=args.window_days)
                state_start = start - JOIN_SLACK
                state_end = end + JOIN_SLACK + timedelta(microseconds=1)
                stamp_era = args.stamp_era
        except (ValueError, EraResolutionError) as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 2

        # Time check first, so a crossing window is refused before connecting.
        if (
            eisv_eras.check_window(
                state_start,
                state_end,
                allow_cross=args.allow_cross_era,
                stamp_filtered=stamp_era is not None,
            )
            is None
        ):
            return 2
        fetched = asyncio.run(
            fetch_rows(
                args.db_url,
                start,
                end,
                args.allow_cross_era,
                state_start=state_start,
                state_end=state_end,
                stamp_era=stamp_era,
                include_labels=args.include_labels,
            )
        )
        if fetched is None:
            return 2
        rows, era_lines = fetched
        window_meta = {
            "start": start.isoformat(),
            "end": end.isoformat(),
            "state_start": state_start.isoformat(),
            "state_end": state_end.isoformat(),
            "era_filter": args.era,
            "stamp_era_filter": stamp_era,
        }

    report = summarize_by_era_and_sensor(rows)
    report["script_sha256"] = script_sha256()
    report["eisv_era_provenance"] = era_lines
    if window_meta is not None:
        report["window"] = window_meta
    if args.with_positive_control:
        control_results = positive_control()
        report["positive_control"] = control_results
        report["reachability"] = reachability_report()
        if not all(r["passed"] for r in control_results):
            if args.output:
                Path(args.output).write_text(
                    json.dumps(report, indent=2) + "\n", encoding="utf-8"
                )
            print(
                json.dumps(report, indent=2)
                if args.json
                else render_soak_report(report)
            )
            return 1

    if args.output:
        Path(args.output).write_text(
            json.dumps(report, indent=2) + "\n", encoding="utf-8"
        )
    print(json.dumps(report, indent=2) if args.json else render_soak_report(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
