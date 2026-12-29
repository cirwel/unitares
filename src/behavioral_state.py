"""Behavioral EISV: observation-first agent state without ODE dynamics.

EMA-smoothed observations of agent behavior. No universal attractor, no
contraction — each agent's state reflects its actual observables.

After a warmup phase (~30 updates), per-agent behavioral baselines are
established using Welford's algorithm. Assessment then uses z-score deviation
from the agent's own characteristic operating point instead of fixed thresholds.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from src.agent_behavioral_baseline import (
    DEFAULT_EWMA_VARIANCE_ALPHA,
    EwmaVarianceShadow,
    WelfordStats,
)
from src.behavioral_sensor import SENSOR_MIN_HISTORY, hold_unread_axes_enabled


# Per-dimension EMA alphas.
# At 30s cadence: half-life = -30 / ln(1 - alpha)
#   E: alpha=0.12 → ~220s half-life (capacity changes slowly)
#   I: alpha=0.08 → ~350s half-life (integrity is conservative)
#   S: alpha=0.15 → ~175s half-life (entropy responds faster)
#   V: alpha=0.10 → ~270s half-life (imbalance is medium-term)
DEFAULT_ALPHAS = {"E": 0.12, "I": 0.08, "S": 0.15, "V": 0.10}

# Bootstrap defaults — neutral starting point
BOOTSTRAP_E = 0.5
BOOTSTRAP_I = 0.5
BOOTSTRAP_S = 0.2
BOOTSTRAP_V = 0.0

# Domain of the behavioral dimensions, enforced by the clamps in update().
# V is signed (positive = running hot, negative = running careful); E/I/S are
# unit-interval. Named here because instruments that reason about how far a
# value *could* deviate need the bound as a fact, not a repeated literal.
V_MIN = -1.0
V_MAX = 1.0
EIS_MIN = 0.0
EIS_MAX = 1.0

DIMENSIONS = ("E", "I", "S", "V")

# A held value stops being scored once this many check-ins have passed without
# a reading for its dimension. The number is a choice, not a fit: it is the
# bootstrap length, and at the default alphas the EMA half-life is 4 to 8
# readings, so before the hold a single reading had mostly washed out of the
# smoothed value over the same span.
STALE_AFTER_UPDATES = 10
# Under sensor repair v1, passive substrate ticks still increment since_reading
# by 1 (so held_axes and axis_readings report "held" rather than "read"), while
# advancing effective staleness age by 0.25 (expiring after 40 passive ticks).
PASSIVE_SUBSTRATE_STALENESS_STEP = 0.25

# History cap
MAX_HISTORY = 100

# Number of updates before full confidence in behavioral state
BOOTSTRAP_UPDATES = 10

# Number of updates before behavioral baseline is considered stable
# (~15 min at 30s cadence). Welford needs >=5 for z_score, but
# 30 gives stable mean/std estimates.
BASELINE_WARMUP_UPDATES = 30

# Behavioral-V formula version. Bumped when the V (Valence) computation changes
# in a way that invalidates a previously-converged _baseline_V, so loads from an
# older version trigger a one-time baseline re-seed (see _reseed_v_baseline).
#   v1: double-smoothed — raw_v = self.E - self.I (gap of the already-EMA'd E,I)
#   v2: single-EMA of raw imbalance — raw_v = E_obs - I_obs (one fewer smoothing
#       stage; less lag). Gated on validate_valence_formula.py against real
#       check-in traces (2026-06-19: 0 verdict flips / 0 healthy regressions on
#       18 real agents incl. all 5 residents; resident Watcher would spike 3.12σ
#       > 3.0σ budget against its stale baseline WITHOUT the reset below).
V_FORMULA_VERSION = 2

# Minimum meaningful standard deviation for EISV self-relative scoring.
#
# This is an EMPIRICAL constant calibrated against the 2026-06-13 Sentinel
# false-pause trace — NOT a value derived from EISV [0,1] semantics. Note the
# baseline std is computed over EMA-SMOOTHED E/I/S/V (see _baseline updates
# below), so a steady agent's std collapses toward ~0.01 partly because the
# EMA has already eaten the raw observation noise. Without a floor, that
# artifact makes z = Δ/σ explode: an ultra-stable monitor turns a small,
# absolutely-healthy fluctuation into a many-sigma "severe deviation" and gets
# falsely flagged high-risk → cirs_block → paused. The floor caps that
# sensitivity while leaving genuine multi-tenth moves and the absolute safety
# floors (E/I<0.30, S>0.70, |V|>0.50) untouched. Empirically: the Sentinel
# pause (E 0.77→0.66, I 0.68→0.66 — both healthy) scored risk 0.94 (high-risk)
# with no floor vs 0.33 (safe) at 0.05; genuine degradations are unchanged.
#
# As of issue #689 this flat floor is SECONDARY. The principled fix — gating
# self-relative deviation risk by absolute basin health — lives in
# behavioral_assessment._basin_health_gate: inside the healthy basin the
# self-relative components are multiplied by 0, so a tight-σ agent's small,
# absolutely-healthy wobble raises no risk regardless of how many σ it spans.
# That gate, not this constant, is what now keeps the Sentinel trace safe.
#
# The floor is retained as defense-in-depth: it bounds the raw z-magnitude in
# the boundary region (where the gate is partially open) so a collapsed σ cannot
# produce an absurd z there. It does NOT touch σ for unstable agents (it only
# binds when std < the floor), so it never blunts meaningful variance. Default
# alphas preserve the original 0.05 guard exactly; tuned per-agent alphas scale
# the guard proportionally so the secondary floor follows the EMA smoothing step
# restored from persistence.
MIN_MEANINGFUL_EISV_STD = 0.05


def eisv_min_std_for_dimension(dimension: str, alphas: Optional[Dict[str, float]] = None) -> float:
    """Minimum z-score denominator scaled by the dimension's EMA alpha.

    Default alphas preserve the #686/#696 floor exactly. If an agent tunes a
    dimension to a slower or faster EMA, scale the secondary floor with that
    persisted alpha so the boundary-region guard follows the smoothing step
    instead of silently falling back to the fleet defaults.
    """
    default_alpha = DEFAULT_ALPHAS.get(dimension)
    if not default_alpha:
        return MIN_MEANINGFUL_EISV_STD
    alpha = (alphas or DEFAULT_ALPHAS).get(dimension, default_alpha)
    if alpha <= 0:
        alpha = default_alpha
    return MIN_MEANINGFUL_EISV_STD * (alpha / default_alpha)


def _record_tracks_readings(data: Dict) -> bool:
    """Whether a persisted state's reading counters were kept under the hold.

    ``hold_unread`` says the record was written under the hold;
    ``written_under_hold`` also covers a record written after a rollback,
    when the hold is off but the counters still mean what they did under it.
    """
    return bool(data.get("hold_unread") or data.get("written_under_hold"))


@dataclass
class BehavioralEISV:
    """EMA-smoothed behavioral EISV state.

    No ODE. No attractor. Just observations smoothed over time.
    V is the EMA-smoothed E-I imbalance — a derived, sign-actionable readout
    (positive = running hot, negative = running careful), NOT a true integral
    (that is governance_core's separate ODE void integral).

    After BASELINE_WARMUP_UPDATES, behavioral baselines (Welford mean/std per
    dimension) enable self-relative assessment — deviation from YOUR pattern,
    not universal thresholds.
    """

    E: float = BOOTSTRAP_E
    I: float = BOOTSTRAP_I
    S: float = BOOTSTRAP_S
    V: float = BOOTSTRAP_V

    update_count: int = 0
    last_update_time: Optional[float] = None  # monotonic seconds

    # Per-dimension EMA alphas (can be tuned per agent)
    alphas: Dict[str, float] = field(default_factory=lambda: dict(DEFAULT_ALPHAS))

    # History for trend detection
    E_history: List[float] = field(default_factory=list)
    I_history: List[float] = field(default_factory=list)
    S_history: List[float] = field(default_factory=list)
    V_history: List[float] = field(default_factory=list)

    # Raw observation history (pre-EMA) for dimensionality analysis
    obs_history: List[List[float]] = field(default_factory=list)

    # Latest pre-EMA innovation residual per axis (obs - prior_smoothed).
    # Observational telemetry only under SH1: exposes the single-step surprise
    # attenuated by (1 - alpha) without feeding verdict, risk_score, or action.
    # None before any update or on legacy restores without persisted innovation;
    # once update() runs, per-axis values are None on seed readings (ramp_count == 0)
    # and on held/unread axes.
    last_innovation: Optional[Dict[str, Optional[float]]] = None

    # Per-dimension running statistics for behavioral baseline (Welford's algorithm)
    _baseline_E: WelfordStats = field(default_factory=WelfordStats)
    _baseline_I: WelfordStats = field(default_factory=WelfordStats)
    _baseline_S: WelfordStats = field(default_factory=WelfordStats)
    _baseline_V: WelfordStats = field(default_factory=WelfordStats)

    # Parallel recency-weighted EWMA baseline variance shadows (measurement-only;
    # never consulted by deviation(), risk_score, or verdict paths).
    _ewma_baseline_E: EwmaVarianceShadow = field(default_factory=EwmaVarianceShadow)
    _ewma_baseline_I: EwmaVarianceShadow = field(default_factory=EwmaVarianceShadow)
    _ewma_baseline_S: EwmaVarianceShadow = field(default_factory=EwmaVarianceShadow)
    _ewma_baseline_V: EwmaVarianceShadow = field(default_factory=EwmaVarianceShadow)

    # How many check-ins supplied a reading for each dimension, and how many
    # check-ins have passed since the last one. An axis the sensor could not
    # read (see behavioral_sensor.hold_unread_axes_enabled) is held: its value
    # above is the last reading, or the bootstrap value when the count is 0.
    # V counts a reading only when both E and I were read on the same check-in.
    readings: Dict[str, int] = field(default_factory=lambda: dict.fromkeys(DIMENSIONS, 0))
    since_reading: Dict[str, int] = field(default_factory=lambda: dict.fromkeys(DIMENSIONS, 0))
    passive_hold_ticks: Dict[str, int] = field(default_factory=lambda: dict.fromkeys(DIMENSIONS, 0))
    _adopted_unscored: Optional[set] = field(default=None, init=False, repr=False, compare=False)
    _adopted_passive_discount: bool = field(default=False, init=False, repr=False, compare=False)
    # Fixed when the state is created or restored, so one state never mixes
    # the two update rules.
    hold_unread: bool = field(default_factory=hold_unread_axes_enabled)
    # True for state loaded from a record written under the hold. Such a
    # state can hold an axis with few or no readings even when the hold has
    # since been switched off, so per-axis seeding and the short-baseline rule
    # still apply to it (see ``tracks_readings``).
    written_under_hold: bool = False
    # Check-ins that supplied a reading for at least one dimension. Under the
    # hold this, not update_count, is what the state's maturity is measured
    # in: a check-in that read nothing adds no evidence.
    read_update_count: int = 0

    @property
    def evidence_count(self) -> int:
        """Check-ins the state's maturity counts (see read_update_count)."""
        return self.read_update_count if self.hold_unread else self.update_count

    def has_reading(self, dimension: str) -> bool:
        """Whether any check-in has supplied a reading for this dimension."""
        return self.readings.get(dimension, 0) > 0

    def staleness_age(self, dimension: str) -> float:
        """Effective staleness age for expiry (1.0 per authored unread tick, 0.25 per passive tick when repair v1 is enabled)."""
        from config.governance_config import behavioral_sensor_repair_v1_enabled

        raw_since = max(0, int(self.since_reading.get(dimension, 0) or 0))
        if not (behavioral_sensor_repair_v1_enabled() or self._adopted_passive_discount):
            return float(raw_since)
        passive = min(raw_since, max(0, int(self.passive_hold_ticks.get(dimension, 0) or 0)))
        return (raw_since - passive) + PASSIVE_SUBSTRATE_STALENESS_STEP * passive

    def is_scored(self, dimension: str) -> bool:
        """Whether this dimension's value is recent evidence the assessment may score.

        With the hold off every check-in is a reading, so this is always True.
        With it on, a dimension is scored only once it has a reading and while
        its effective staleness age remains below STALE_AFTER_UPDATES.
        """
        if not self.hold_unread:
            return True
        if self._adopted_unscored is not None:
            return self.has_reading(dimension) and dimension not in self._adopted_unscored
        return (
            self.has_reading(dimension)
            and self.staleness_age(dimension) < STALE_AFTER_UPDATES - 1e-9
        )

    @property
    def unscored_dimensions(self) -> List[str]:
        """Dimensions the assessment does not score: never read, or stale."""
        return [d for d in DIMENSIONS if not self.is_scored(d)]

    @property
    def unread_dimensions(self) -> List[str]:
        """Dimensions with no reading on record; their values are placeholders."""
        return [d for d in DIMENSIONS if not self.has_reading(d)]

    @property
    def tracks_readings(self) -> bool:
        """Whether per-axis reading counts describe this state.

        True under the hold, and for a state written under it and loaded with
        the hold off (a rollback): there every check-in is a reading again,
        but an axis that was never read still has to be seeded and still has
        no baseline to be scored against.
        """
        return self.hold_unread or self.written_under_hold

    def adopt_reading_record(self, data: Dict) -> None:
        """Take the hold and its reading counters from a persisted state dict.

        For code that rebuilds a state by hand from a stored row instead of
        through ``from_dict``. A row marked ``hold_unread`` was written
        under the hold and is rebuilt under it, so the same axes are scored
        as were at the time. A row marked only ``written_under_hold`` was
        written after a rollback from the hold and is rebuilt the same way
        ``from_dict`` restores it: hold off, reading counters kept. A row with
        neither predates the hold and is rebuilt with every check-in counted
        as a reading, as it was scored.
        """
        self._adopted_unscored = None
        self._adopted_passive_discount = False
        readings = data.get("readings") if isinstance(data, dict) else None
        if not isinstance(readings, dict) or not _record_tracks_readings(data):
            self.hold_unread = False
            return
        self.hold_unread = bool(data.get("hold_unread"))
        self.written_under_hold = True
        self.readings = {d: int(readings.get(d, 0) or 0) for d in DIMENSIONS}
        since = data.get("since_reading")
        if isinstance(since, dict):
            self.since_reading = {d: int(since.get(d, 0) or 0) for d in DIMENSIONS}
        passive = data.get("passive_hold_ticks")
        if isinstance(passive, dict):
            self.passive_hold_ticks = {d: int(passive.get(d, 0) or 0) for d in DIMENSIONS}
        persisted_unscored = data.get("unscored")
        has_passive = isinstance(passive, dict) and any(
            int(v or 0) > 0 for v in passive.values()
        )
        if isinstance(persisted_unscored, list):
            self._adopted_unscored = {str(d) for d in persisted_unscored}
            self._adopted_passive_discount = has_passive and any(
                self.readings.get(d, 0) > 0
                and self.since_reading.get(d, 0) >= STALE_AFTER_UPDATES
                and d not in self._adopted_unscored
                for d in DIMENSIONS
            )
        elif has_passive:
            self._adopted_passive_discount = True
        self.read_update_count = int(data.get("read_updates", data.get("updates", 0)) or 0)

    def _step(self, dimension: str, observation: float, low: float, high: float) -> None:
        """Fold one reading into a dimension's smoothed value and baseline.

        The first reading seeds the value: before it the field holds a
        bootstrap constant (or, for state restored from before readings were
        counted, a number built from filled-in defaults), and smoothing a real
        reading into that would carry the placeholder forward. Later readings
        take the EMA step, with the fast catch-up ramp keyed on this
        dimension's own reading count.
        """
        count = self.readings.get(dimension, 0)
        # With the hold off every check-in is a reading, so the ramp is keyed
        # on update_count exactly as before (this also covers a state built by
        # hand with only update_count set).
        ramp_count = count if self.tracks_readings else self.update_count
        prior = getattr(self, dimension)
        if self.last_innovation is None:
            self.last_innovation = dict.fromkeys(DIMENSIONS, None)
        self.last_innovation[dimension] = None if ramp_count == 0 else observation - prior
        if count == 0 and self.tracks_readings:
            value = observation
            setattr(self, f"_baseline_{dimension}", WelfordStats())
            setattr(self, f"_ewma_baseline_{dimension}", EwmaVarianceShadow())
            history: List[float] = []
        else:
            alpha = self.alphas[dimension]
            if ramp_count < BOOTSTRAP_UPDATES:
                alpha += 0.5 * (1.0 - ramp_count / BOOTSTRAP_UPDATES)
            value = (1.0 - alpha) * getattr(self, dimension) + alpha * observation
            history = list(getattr(self, f"{dimension}_history"))
        value = max(low, min(high, value))
        setattr(self, dimension, value)
        history.append(value)
        setattr(self, f"{dimension}_history", history[-MAX_HISTORY:])
        getattr(self, f"_baseline_{dimension}").update(value)
        getattr(self, f"_ewma_baseline_{dimension}").update(value)
        self.readings[dimension] = count + 1
        self.since_reading[dimension] = 0
        self.passive_hold_ticks[dimension] = 0

    def _raw_valence(self, E_obs: float, I_obs: float) -> float:
        """Pre-EMA valence (E-I imbalance) input fed into V's own EMA.

        V_FORMULA_VERSION 2: the gap of the RAW observations (E_obs - I_obs),
        smoothed once by V's own EMA — so V is single-smoothed and tracks the
        imbalance with less lag. The previous v1 default took the gap of the
        already-EMA'd E,I (double-smoothing). The flip was gated on a trace
        replay against real check-in traces via
        scripts/dev/validate_valence_formula.py (2026-06-19): verdict-neutral
        (0 flips, 0 healthy regressions on 18 real agents incl. all 5
        residents); the one-time migration discontinuity it creates for already-
        converged agents is absorbed by _reseed_v_baseline on load. Kept as an
        override seam so the harness can still A/B v1 (return self.E - self.I)
        against v2 through the real update + assessment without forking.
        """
        return E_obs - I_obs

    def update(
        self,
        E_obs: Optional[float],
        I_obs: Optional[float],
        S_obs: Optional[float],
        *,
        advance_staleness: bool = True,
    ) -> None:
        """Update behavioral state from this check-in's observations.

        Args:
            E_obs: Observed energy [0, 1], or None when the sensor had no reading
            I_obs: Observed integrity [0, 1], or None when it had no reading
            S_obs: Observed entropy [0, 1], or None when it had no reading
            advance_staleness: Whether unread axes advance effective staleness age
                at full rate (1.0) rather than the passive substrate rate (0.25;
                `since_reading` always increments by 1 so held axes are marked
                immediately, while passive ticks expire after 40 updates).

        A None axis is held: no smoothing step, no baseline sample and no
        trend-history entry, so its value stays the last reading. V is the
        smoothed E-I imbalance of one check-in's observations, so it steps
        only when both E and I were read.
        """
        self._adopted_unscored = None
        self._adopted_passive_discount = False
        observations = {"E": E_obs, "I": I_obs, "S": S_obs}
        for dimension, value in observations.items():
            if value is not None:
                value = float(value)
                # A non-finite observation is no reading; clamping it would
                # write NaN into the smoothed value and its baseline for good.
                observations[dimension] = (
                    max(0.0, min(1.0, value)) if math.isfinite(value) else None
                )

        # Record raw observations before EMA smoothing (None for a held axis)
        self.obs_history.append([observations["E"], observations["I"], observations["S"]])
        if len(self.obs_history) > MAX_HISTORY:
            self.obs_history = self.obs_history[-MAX_HISTORY:]

        for dimension in DIMENSIONS:
            self.since_reading[dimension] = self.since_reading.get(dimension, 0) + 1
            if not advance_staleness:
                self.passive_hold_ticks[dimension] = (
                    self.passive_hold_ticks.get(dimension, 0) + 1
                )

        # Reset per-step innovation so unread / held axes report None rather
        # than carrying stale surprise forward from an earlier check-in.
        self.last_innovation = dict.fromkeys(DIMENSIONS, None)

        for dimension in ("E", "I", "S"):
            if observations[dimension] is not None:
                self._step(dimension, observations[dimension], EIS_MIN, EIS_MAX)

        # V: EMA-smoothed E-I imbalance — a derived, sign-actionable readout,
        # not a true integral. As of V_FORMULA_VERSION 2 this is the gap of the
        # RAW observations smoothed once (single-EMA, less lag), replacing the
        # earlier double-smoothing. The formula lives behind _raw_valence; see
        # scripts/dev/validate_valence_formula.py for the trace-replay gate.
        if observations["E"] is not None and observations["I"] is not None:
            self._step("V", self._raw_valence(observations["E"], observations["I"]), V_MIN, V_MAX)

        if any(value is not None for value in observations.values()):
            self.read_update_count += 1
        self.update_count += 1
        self.last_update_time = time.monotonic()

    def _reseed_v_baseline(self) -> None:
        """One-time re-seed of _baseline_V after a V-formula migration.

        A baseline converged under an older V formula (v1 double-smoothing) is
        stale once _raw_valence changes: the new V gets z-scored against the old
        mean/std and spikes (real resident Watcher: 3.12σ > the 3.0σ migration
        budget — validate_valence_formula.py 2026-06-19). Re-seed so the first
        post-migration z is ~0:
          * obs_history present -> replay it under the CURRENT formula and
            rebuild _baseline_V from the reconstructed V trajectory (accurate
            mean AND std), and align the live V with that trajectory.
          * obs_history absent (the lean DB-row restore drops history) -> seed a
            single sample at the current V so mean==V (z~0); std rebuilds as
            updates arrive. The deviation() min-std floor bounds it meanwhile.
        """
        fresh = WelfordStats()
        rows = [row for row in self.obs_history if row[0] is not None and row[1] is not None]
        if rows:
            v = BOOTSTRAP_V
            replayed: List[float] = []
            for idx, row in enumerate(rows):
                e_obs = max(0.0, min(1.0, float(row[0])))
                i_obs = max(0.0, min(1.0, float(row[1])))
                if idx < BOOTSTRAP_UPDATES:
                    alpha_v = self.alphas["V"] + 0.5 * (1.0 - idx / BOOTSTRAP_UPDATES)
                else:
                    alpha_v = self.alphas["V"]
                raw_v = e_obs - i_obs  # v2 formula (reseed only runs post-flip)
                v = max(V_MIN, min(V_MAX, (1.0 - alpha_v) * v + alpha_v * raw_v))
                replayed.append(v)
            # Drop the cold-start bootstrap transient from the baseline when the
            # history is long enough to spare it; the live V still warms through
            # those steps. Keep all samples for short histories.
            seed = replayed[BOOTSTRAP_UPDATES:] if len(replayed) > BOOTSTRAP_UPDATES + 5 else replayed
            fresh_ewma = EwmaVarianceShadow()
            for x in seed:
                fresh.update(x)
                fresh_ewma.update(x)
            self.V = replayed[-1]
        else:
            fresh_ewma = EwmaVarianceShadow()
            fresh.update(self.V)
            fresh_ewma.update(self.V)
        self._baseline_V = fresh
        self._ewma_baseline_V = fresh_ewma

    @property
    def confidence(self) -> float:
        """Confidence in behavioral state — ramps from 0 to 1 over bootstrap period.

        Under the hold the ramp counts check-ins that read something, and the
        confidence is 0 while no dimension is scored: a state with nothing
        read, or nothing read recently, holds no evidence to be confident in,
        so it must not take verdict authority or supply the primary EISV.
        """
        # No exception for state restored from before readings were counted:
        # it keeps its maturity (read_update_count) but has nothing scored
        # until its first reading, so until then it has no authority either.
        if self.hold_unread and len(self.unscored_dimensions) == len(DIMENSIONS):
            return 0.0
        count = self.evidence_count
        if count >= BOOTSTRAP_UPDATES:
            return 1.0
        return count / BOOTSTRAP_UPDATES

    @property
    def checkin_confidence(self) -> float:
        """The confidence ramp over check-ins the sensor could have read.

        With the hold off every check-in is a reading and this equals
        ``confidence``. Under the hold the sensor's first ``SENSOR_MIN_HISTORY``
        check-ins cannot carry a reading, so they are not counted: an agent
        that supplies everything reaches authority (0.3) on check-in 6, and
        that is where this reaches 0.3 too. Separates "too new to have been
        assessed" from "could have been assessed and supplied too little" (see
        ``cold_start_risk_confirmation.reading_insufficient``).
        """
        count = self.update_count
        if self.hold_unread:
            count = max(0, count - SENSOR_MIN_HISTORY)
        if count >= BOOTSTRAP_UPDATES:
            return 1.0
        return count / BOOTSTRAP_UPDATES

    @property
    def baseline_confidence(self) -> float:
        """How stable is the behavioral baseline. 0 = no data, 1 = fully characterized."""
        count = self.evidence_count
        if count >= BASELINE_WARMUP_UPDATES:
            return 1.0
        if count < 5:
            return 0.0
        return (count - 5) / (BASELINE_WARMUP_UPDATES - 5)

    @property
    def is_baselined(self) -> bool:
        """True when behavioral baseline is stable enough for self-relative scoring."""
        return self.baseline_confidence >= 0.8

    @property
    def baseline_profile(self) -> Dict[str, Dict]:
        """The agent's characteristic EISV operating point.

        Returns mean/std/count per dimension. Empty dict if not yet baselined.
        """
        if not self.is_baselined:
            return {}
        return {
            "E": {"mean": round(self._baseline_E.mean, 4), "std": round(self._baseline_E.std, 4), "count": self._baseline_E.count},
            "I": {"mean": round(self._baseline_I.mean, 4), "std": round(self._baseline_I.std, 4), "count": self._baseline_I.count},
            "S": {"mean": round(self._baseline_S.mean, 4), "std": round(self._baseline_S.std, 4), "count": self._baseline_S.count},
            "V": {"mean": round(self._baseline_V.mean, 4), "std": round(self._baseline_V.std, 4), "count": self._baseline_V.count},
        }

    def deviation(self, dimension: str) -> float:
        """Z-score of current value from agent's own behavioral baseline.

        Returns 0.0 if warmup is incomplete or std is too small.
        Positive = above baseline, negative = below baseline.
        """
        stats = getattr(self, f"_baseline_{dimension}", None)
        if stats is None or not self.is_baselined or not self.is_scored(dimension):
            return 0.0
        current = getattr(self, dimension, 0.5)
        return stats.z_score(current, min_std=eisv_min_std_for_dimension(dimension, self.alphas))

    def ewma_shadow_deviation(self, dimension: str) -> float:
        """Measurement-only EWMA z-score parallel to ``deviation()``."""
        stats = getattr(self, f"_ewma_baseline_{dimension}", None)
        if (
            stats is None
            or not self.is_baselined
            or not self.is_scored(dimension)
            or stats.count < BASELINE_WARMUP_UPDATES
        ):
            return 0.0
        current = getattr(self, dimension, 0.5)
        return stats.z_score(
            current, min_std=eisv_min_std_for_dimension(dimension, self.alphas)
        )

    def build_ewma_variance_shadow(self) -> Dict:
        """Export measurement-only comparison of expanding Welford vs EWMA z-scores."""
        axes: Dict[str, Dict] = {}
        eligible = bool(self.is_baselined)
        for dim in DIMENSIONS:
            welford: WelfordStats = getattr(self, f"_baseline_{dim}")
            ewma: EwmaVarianceShadow = getattr(self, f"_ewma_baseline_{dim}")
            scored = bool(self.is_scored(dim))
            min_std = eisv_min_std_for_dimension(dim, self.alphas)
            current = float(getattr(self, dim, 0.5))
            wz = round(welford.z_score(current, min_std=min_std), 4) if (eligible and scored) else None
            ewma_warm = eligible and scored and ewma.count >= BASELINE_WARMUP_UPDATES
            ez = round(ewma.z_score(current, min_std=min_std), 4) if ewma_warm else None
            axes[dim] = {
                "scored": scored,
                "welford_count": welford.count,
                "welford_mean": round(welford.mean, 4) if welford.count > 0 else None,
                "welford_std": round(welford.std, 4) if welford.count >= 2 else None,
                "welford_z": wz,
                "ewma_count": ewma.count,
                "ewma_warm": ewma_warm,
                "ewma_mean": round(ewma.mean, 4) if ewma.count > 0 else None,
                "ewma_std": round(ewma.std, 4) if ewma.count >= 2 else None,
                "ewma_z": ez,
                "z_delta": round(ez - wz, 4) if (ez is not None and wz is not None) else None,
            }
        return {
            "schema": "ewma_baseline_variance_shadow.v1",
            "mode": "measurement_only",
            "policy_applied": False,
            "variance_scope": "iid_debiased_local_trajectory_on_smoothed_axes",
            "alpha": DEFAULT_EWMA_VARIANCE_ALPHA,
            "eligible": eligible,
            "axes": axes,
        }

    def trend(self, dimension: str, window: int = 5) -> float:
        """Simple slope of recent history for a dimension.

        Returns positive for improving, negative for declining.
        """
        history = getattr(self, f"{dimension}_history", [])
        if len(history) < 2:
            return 0.0
        recent = history[-window:]
        if len(recent) < 2:
            return 0.0
        n = len(recent)
        x_mean = (n - 1) / 2.0
        y_mean = sum(recent) / n
        num = sum((i - x_mean) * (v - y_mean) for i, v in enumerate(recent))
        den = sum((i - x_mean) ** 2 for i in range(n))
        if den == 0:
            return 0.0
        return num / den

    def to_dict(self) -> Dict:
        """Export current state for inclusion in governance responses."""
        # Phase follows the same count confidence and baselining use.
        evidence = self.evidence_count
        if evidence == 0:
            phase = "uninitialized"
        elif evidence < BOOTSTRAP_UPDATES:
            phase = "bootstrapping"
        elif evidence < BASELINE_WARMUP_UPDATES:
            phase = "warming_up"
        else:
            phase = "baselined"

        d = {
            "E": round(self.E, 4),
            "I": round(self.I, 4),
            "S": round(self.S, 4),
            "V": round(self.V, 4),
            "confidence": round(self.confidence, 2),
            "updates": self.update_count,
            "hold_unread": self.hold_unread,
            # Which rule the reading counters were kept under, separate from
            # the rule this state updates with: True under the hold and after
            # a rollback from it, so a later restore keeps the counters'
            # meaning (see ``tracks_readings``).
            "written_under_hold": self.tracks_readings,
            "read_updates": self.read_update_count,
            "readings": {d: int(self.readings.get(d, 0)) for d in DIMENSIONS},
            "since_reading": {d: int(self.since_reading.get(d, 0)) for d in DIMENSIONS},
            "unread": self.unread_dimensions,
            "unscored": self.unscored_dimensions,
        }
        if any(self.passive_hold_ticks.get(d, 0) > 0 for d in DIMENSIONS):
            d["passive_hold_ticks"] = {
                dim: int(self.passive_hold_ticks.get(dim, 0)) for dim in DIMENSIONS
            }
        d["warmup"] = {
            "phase": phase,
            "updates_completed": evidence,
            "baseline_target": BASELINE_WARMUP_UPDATES,
            "baseline_confidence": round(self.baseline_confidence, 2),
            "is_baselined": self.is_baselined,
        }
        if self.is_baselined:
            d["baseline_profile"] = self.baseline_profile
            d["baseline_confidence"] = round(self.baseline_confidence, 2)
        return d

    def to_dict_for_persistence(self) -> Dict:
        """Lean snapshot for the append-only DB path (core.agent_state.state_json).

        Carries everything needed to restore baseline maturity across a restart —
        EMA scalars, alphas, update_count, and the Welford baseline_stats — but
        OMITS the up-to-100-entry E/I/S/V/obs history arrays. The full
        ``to_dict_with_history`` (~5KB) is fine for the JSON file (one overwritten
        file per agent) but would bloat the DB, which appends a row per check-in.
        Histories rebuild within a few updates after restore; baseline_stats and
        update_count are what gate ``is_baselined`` and drive z-scoring.
        """
        d = self.to_dict()
        d["alphas"] = dict(self.alphas)
        d["v_formula_version"] = V_FORMULA_VERSION
        d["baseline_stats"] = {
            "E": self._baseline_E.to_dict(),
            "I": self._baseline_I.to_dict(),
            "S": self._baseline_S.to_dict(),
            "V": self._baseline_V.to_dict(),
        }
        d["ewma_baseline_stats"] = {
            "E": self._ewma_baseline_E.to_dict(),
            "I": self._ewma_baseline_I.to_dict(),
            "S": self._ewma_baseline_S.to_dict(),
            "V": self._ewma_baseline_V.to_dict(),
        }
        # This check-in's RAW (pre-EMA) observation [E_obs, I_obs, S_obs]. Just
        # the latest triple — NOT the full obs_history — so the append-only DB
        # row carries the un-smoothed input at ~3 floats/row (negligible, unlike
        # the ~5KB full history). Across successive rows this reconstructs the raw
        # per-agent series, which the smoothed E/I/S/V cannot: it is the input the
        # honest persistence/AR(1) self-predictability test needs (the
        # individuality axiom cannot be earned against a pre-smoothed signal — see
        # scripts/analysis/eisv_self_predictability.py scope limit). Absent before
        # the first update() (no observation recorded yet).
        if self.obs_history:
            d["raw_obs"] = [None if v is None else round(v, 4) for v in self.obs_history[-1]]
            if self.last_innovation is not None:
                d["innovation"] = {
                    dim: (None if val is None else round(val, 4))
                    for dim, val in self.last_innovation.items()
                }
        return d

    def to_dict_with_history(self) -> Dict:
        """Export state with history for persistence."""
        d = self.to_dict()
        d["E_history"] = [round(v, 4) for v in self.E_history[-MAX_HISTORY:]]
        d["I_history"] = [round(v, 4) for v in self.I_history[-MAX_HISTORY:]]
        d["S_history"] = [round(v, 4) for v in self.S_history[-MAX_HISTORY:]]
        d["V_history"] = [round(v, 4) for v in self.V_history[-MAX_HISTORY:]]
        d["obs_history"] = [
            [None if v is None else round(v, 4) for v in row]
            for row in self.obs_history[-MAX_HISTORY:]
        ]
        if self.last_innovation is not None:
            d["innovation"] = {
                dim: (None if val is None else round(val, 4))
                for dim, val in self.last_innovation.items()
            }
        d["alphas"] = dict(self.alphas)
        d["v_formula_version"] = V_FORMULA_VERSION
        # Persist baseline statistics for cross-restart continuity
        d["baseline_stats"] = {
            "E": self._baseline_E.to_dict(),
            "I": self._baseline_I.to_dict(),
            "S": self._baseline_S.to_dict(),
            "V": self._baseline_V.to_dict(),
        }
        d["ewma_baseline_stats"] = {
            "E": self._ewma_baseline_E.to_dict(),
            "I": self._ewma_baseline_I.to_dict(),
            "S": self._ewma_baseline_S.to_dict(),
            "V": self._ewma_baseline_V.to_dict(),
        }
        return d

    @classmethod
    def from_dict(cls, data: Dict) -> BehavioralEISV:
        """Restore from persisted dict."""
        state = cls()
        state.E = float(data.get("E", BOOTSTRAP_E))
        state.I = float(data.get("I", BOOTSTRAP_I))
        state.S = float(data.get("S", BOOTSTRAP_S))
        state.V = float(data.get("V", BOOTSTRAP_V))
        state.update_count = int(data.get("updates", 0))
        state.E_history = [float(v) for v in data.get("E_history", [])]
        state.I_history = [float(v) for v in data.get("I_history", [])]
        state.S_history = [float(v) for v in data.get("S_history", [])]
        state.V_history = [float(v) for v in data.get("V_history", [])]
        state.obs_history = [
            [None if v is None else float(v) for v in row]
            for row in data.get("obs_history", [])
        ]
        # State persisted before readings were counted carries numbers the
        # filled-in formula produced, with no record of which were readings.
        # Under the hold they are kept as placeholders and every dimension
        # starts unread, so the first real reading seeds it. With the hold off
        # every check-in is a reading, as it always was.
        # Maturity carries over (state from before the hold counted every
        # check-in), but confidence does not: nothing is scored until a reading.
        state.read_update_count = int(data.get("read_updates", state.update_count) or 0)
        persisted_readings = data.get("readings")
        if isinstance(persisted_readings, dict) and (
            _record_tracks_readings(data) or not state.hold_unread
        ):
            # The record says which rule wrote it; counters alone do not (a
            # state written with the hold off carries them too). Under the
            # hold, a hold-off snapshot starts unread just like one from before
            # readings were counted, so the first real reading seeds it.
            state.written_under_hold = _record_tracks_readings(data)
            state.readings = {d: int(persisted_readings.get(d, 0) or 0) for d in DIMENSIONS}
            persisted_since = data.get("since_reading")
            if isinstance(persisted_since, dict):
                state.since_reading = {d: int(persisted_since.get(d, 0) or 0) for d in DIMENSIONS}
            persisted_passive = data.get("passive_hold_ticks")
            if isinstance(persisted_passive, dict):
                state.passive_hold_ticks = {
                    d: int(persisted_passive.get(d, 0) or 0) for d in DIMENSIONS
                }
        elif not state.hold_unread:
            state.readings = dict.fromkeys(DIMENSIONS, state.update_count)
        if "alphas" in data:
            state.alphas = {k: float(v) for k, v in data["alphas"].items()}
        persisted_innovation = data.get("innovation")
        if isinstance(persisted_innovation, dict):
            state.last_innovation = {
                dim: (
                    float(val)
                    if isinstance(val, (int, float))
                    and not isinstance(val, bool)
                    and math.isfinite(float(val))
                    else None
                )
                for dim in DIMENSIONS
                for val in (persisted_innovation.get(dim),)
            }
        # Restore baseline statistics (backward compat: missing = fresh WelfordStats)
        # Also accept legacy "dna_stats" key for data persisted before rename
        baseline_data = data.get("baseline_stats", data.get("dna_stats", {}))
        if "E" in baseline_data:
            state._baseline_E = WelfordStats.from_dict(baseline_data["E"])
        if "I" in baseline_data:
            state._baseline_I = WelfordStats.from_dict(baseline_data["I"])
        if "S" in baseline_data:
            state._baseline_S = WelfordStats.from_dict(baseline_data["S"])
        if "V" in baseline_data:
            state._baseline_V = WelfordStats.from_dict(baseline_data["V"])
        ewma_data = data.get("ewma_baseline_stats")
        if isinstance(ewma_data, dict):
            for dim in DIMENSIONS:
                if isinstance(ewma_data.get(dim), dict):
                    setattr(
                        state,
                        f"_ewma_baseline_{dim}",
                        EwmaVarianceShadow.from_dict(ewma_data[dim]),
                    )
        else:
            for dim in DIMENSIONS:
                hist = getattr(state, f"{dim}_history", [])
                if hist:
                    ewma_seed = EwmaVarianceShadow()
                    for val in hist:
                        ewma_seed.update(val)
                    setattr(state, f"_ewma_baseline_{dim}", ewma_seed)
        # One-time V-baseline migration: a state persisted under an older V
        # formula carries a _baseline_V that no longer matches how V is now
        # computed. Re-seed it once so the new-formula V is not judged against a
        # stale baseline (would spike — see _reseed_v_baseline). Only when the
        # baseline is already mature; an immature one rebuilds correctly anyway.
        persisted_version = int(data.get("v_formula_version", 1))
        if persisted_version < V_FORMULA_VERSION and state.is_baselined:
            state._reseed_v_baseline()
        return state
