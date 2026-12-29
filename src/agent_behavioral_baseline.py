"""Per-agent behavioral baselines using Welford's online algorithm.

Tracks EXPANDING statistics (mean, variance) for each agent's behavioral
signals — Welford accumulates over every observation since the baseline was
created, with no window and no decay (see ``WelfordStats.update``). This is
mechanically load-bearing, not a naming detail: as ``count`` grows the variance
estimate stabilises, so a fixed z-threshold becomes progressively harder to
trip and a long-lived agent's baseline desensitises to genuine drift. Do not
describe these as "rolling" statistics.

Anomalous values (>N std from agent's own baseline) can trigger mild entropy.

Welford stats are persisted to PostgreSQL (core.agent_behavioral_baselines)
so baselines survive server restarts.
"""

import asyncio
import logging
import math
from typing import Dict, Optional

_logger = logging.getLogger(__name__)

DEFAULT_EWMA_VARIANCE_ALPHA = 0.05


class EwmaVarianceShadow:
    """Recency-weighted online mean/variance shadow (Finch 2009).

    Measurement-only parallel observer alongside ``WelfordStats``. Long-lived
    agents accumulate hundreds of ``WelfordStats`` updates whose non-decaying
    ``m2 / (count - 1)`` desensitizes or freezes around early-session regimes.
    ``EwmaVarianceShadow`` tracks exponentially weighted mean and variance with
    ``alpha = 0.05`` (~20-observation effective horizon) and the same ``count >=
    5`` and ``min_std`` z-score floor so shadow telemetry can compare expanding
    vs recency-weighted z-scores without altering live risk or verdicts.
    """

    __slots__ = ("alpha", "count", "mean", "ewma_var")

    def __init__(self, alpha: float = DEFAULT_EWMA_VARIANCE_ALPHA):
        if not (isinstance(alpha, (int, float)) and not isinstance(alpha, bool) and 0.0 < float(alpha) < 1.0):
            alpha = DEFAULT_EWMA_VARIANCE_ALPHA
        self.alpha: float = float(alpha)
        self.count: int = 0
        self.mean: float = 0.0
        self.ewma_var: float = 0.0

    def update(self, value: float) -> None:
        val = float(value)
        if not math.isfinite(val):
            return
        if self.count == 0:
            self.count = 1
            self.mean = val
            self.ewma_var = 0.0
            return
        self.count += 1
        diff = val - self.mean
        incr = self.alpha * diff
        self.mean += incr
        self.ewma_var = max(0.0, (1.0 - self.alpha) * (self.ewma_var + diff * incr))

    @property
    def variance(self) -> float:
        """Finite-sample bias-corrected EWMA variance under uncorrelated (i.i.d.) draws.

        For independent draws seeded at ``m_1 = x_1`` with smoothing factor ``alpha``,
        ``E[ewma_var_n] = (1 - V_n) * sigma^2`` where ``V_n = sum_k w_k^2 =
        v_inf + (1 - v_inf) * (1 - alpha)**(2 * (n - 1))`` and ``v_inf =
        alpha / (2 - alpha)``. Dividing by ``1 - V_n`` removes small-n initialization
        bias for uncorrelated inputs. Note: when applied to already EMA-smoothed
        trajectories (such as ``BehavioralEISV`` E/I/S/V scalars with positive lag-1
        autocorrelation), local recency-weighted dispersion remains lower than
        long-horizon unconditional stationary variance (~0.64-0.73x for axis alphas
        0.08-0.12 at ``alpha = 0.05``), so ``ewma_z`` measures local trajectory
        deviation around the recency-weighted mean rather than an unbiased
        stationary variance estimate.
        """
        if self.count < 2:
            return 0.0
        v_inf = self.alpha / (2.0 - self.alpha)
        v_n = v_inf + (1.0 - v_inf) * ((1.0 - self.alpha) ** (2 * (self.count - 1)))
        bias = 1.0 - v_n
        if bias <= 1e-12:
            return 0.0
        return self.ewma_var / bias

    @property
    def std(self) -> float:
        return math.sqrt(self.variance)

    def z_score(self, value: float, min_std: float = 0.0) -> float:
        if self.count < 5:
            return 0.0
        val = float(value)
        if not math.isfinite(val):
            return 0.0
        effective_std = max(self.std, min_std)
        if effective_std < 1e-9:
            return 0.0
        return (val - self.mean) / effective_std

    def to_dict(self) -> dict:
        return {
            "alpha": self.alpha,
            "count": self.count,
            "mean": self.mean,
            "ewma_var": self.ewma_var,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "EwmaVarianceShadow":
        if not isinstance(d, dict):
            return cls()
        raw_alpha = d.get("alpha", DEFAULT_EWMA_VARIANCE_ALPHA)
        s = cls(alpha=raw_alpha)
        raw_count = d.get("count", 0)
        s.count = (
            max(0, int(raw_count))
            if isinstance(raw_count, (int, float)) and not isinstance(raw_count, bool)
            else 0
        )
        raw_mean = d.get("mean", 0.0)
        s.mean = (
            float(raw_mean)
            if isinstance(raw_mean, (int, float))
            and not isinstance(raw_mean, bool)
            and math.isfinite(float(raw_mean))
            else 0.0
        )
        raw_var = d.get("ewma_var", 0.0)
        s.ewma_var = (
            max(0.0, float(raw_var))
            if isinstance(raw_var, (int, float))
            and not isinstance(raw_var, bool)
            and math.isfinite(float(raw_var))
            else 0.0
        )
        return s


class WelfordStats:
    """Online mean/variance using Welford's algorithm. No numpy needed."""

    __slots__ = ("count", "mean", "m2")

    def __init__(self):
        self.count: int = 0
        self.mean: float = 0.0
        self.m2: float = 0.0

    def update(self, value: float) -> None:
        self.count += 1
        delta = value - self.mean
        self.mean += delta / self.count
        delta2 = value - self.mean
        self.m2 += delta * delta2

    @property
    def variance(self) -> float:
        if self.count < 2:
            return 0.0
        return self.m2 / (self.count - 1)

    @property
    def std(self) -> float:
        return math.sqrt(self.variance)

    def z_score(self, value: float, min_std: float = 0.0) -> float:
        """Z-score of value relative to running stats. Returns 0.0 if insufficient data.

        ``min_std`` floors the denominator at a minimum meaningful resolution.
        Without it, an ultra-stable signal (tiny baseline variance) turns a
        small, characteristically-irrelevant change into a many-sigma event.
        Default 0.0 keeps the bare ``1e-9`` div-by-zero guard for callers that
        score signals with no meaningful absolute scale.
        """
        if self.count < 5:
            return 0.0
        effective_std = max(self.std, min_std)
        if effective_std < 1e-9:
            return 0.0
        return (value - self.mean) / effective_std

    def to_dict(self) -> dict:
        return {"count": self.count, "mean": self.mean, "m2": self.m2}

    @classmethod
    def from_dict(cls, d: dict) -> "WelfordStats":
        s = cls()
        s.count = d.get("count", 0)
        s.mean = d.get("mean", 0.0)
        s.m2 = d.get("m2", 0.0)
        return s


class AgentBehavioralBaseline:
    """Rolling statistics for an agent's behavioral signals."""

    # Signals retained per agent. ``coherence`` remains for compatibility and
    # replay only: the deployed producer is legacy ODE control feedback, not a
    # behavioral-health measurement.
    TRACKED_SIGNALS = (
        "tool_error_rate",
        "tool_call_velocity",
        "complexity_divergence",
        "coherence",
    )

    # Only signals with an interpretable behavioral producer may add entropy.
    # Keeping this allow-list beside the persisted compatibility schema prevents
    # a future caller from accidentally restoring legacy coherence authority by
    # including it in ``signals``.
    ANOMALY_AUTHORITY_SIGNALS = frozenset(
        {
            "tool_error_rate",
            "tool_call_velocity",
            "complexity_divergence",
        }
    )

    def __init__(self):
        self._stats: Dict[str, WelfordStats] = {
            name: WelfordStats() for name in self.TRACKED_SIGNALS
        }
        self._ewma_shadow: Dict[str, EwmaVarianceShadow] = {
            name: EwmaVarianceShadow() for name in self.TRACKED_SIGNALS
        }

    def update(self, signal_name: str, value: float) -> None:
        """Record a new observation for this signal."""
        if signal_name in self._stats:
            self._stats[signal_name].update(value)
            self._ewma_shadow[signal_name].update(value)

    def ewma_z_score(self, signal_name: str, value: float) -> float:
        """Measurement-only EWMA shadow z-score for ``signal_name``."""
        stats = self._ewma_shadow.get(signal_name)
        if stats is None:
            return 0.0
        return stats.z_score(value)

    def z_score(self, signal_name: str, value: float) -> float:
        """Z-score of current value relative to agent's own baseline."""
        stats = self._stats.get(signal_name)
        if stats is None:
            return 0.0
        return stats.z_score(value)

    def is_anomalous(self, signal_name: str, value: float, threshold: float = 2.0) -> bool:
        """True if value is >threshold std deviations from agent's baseline."""
        return abs(self.z_score(signal_name, value)) > threshold

    @property
    def sample_count(self) -> int:
        """Minimum observation count across all tracked signals."""
        if not self._stats:
            return 0
        return min(s.count for s in self._stats.values())

    def to_dict(self) -> dict:
        out = {name: stats.to_dict() for name, stats in self._stats.items()}
        out["_ewma_shadow"] = {
            name: stats.to_dict() for name, stats in self._ewma_shadow.items()
        }
        return out

    @classmethod
    def from_dict(cls, d: dict) -> "AgentBehavioralBaseline":
        b = cls()
        ewma_blob = d.get("_ewma_shadow") if isinstance(d, dict) else None
        for name in cls.TRACKED_SIGNALS:
            if name in d:
                b._stats[name] = WelfordStats.from_dict(d[name])
            if isinstance(ewma_blob, dict) and isinstance(ewma_blob.get(name), dict):
                b._ewma_shadow[name] = EwmaVarianceShadow.from_dict(ewma_blob[name])
        return b


# --- Global registry (in-memory, backed by PostgreSQL) ---

_baselines: Dict[str, AgentBehavioralBaseline] = {}

# Strong refs to in-flight save tasks. The event loop only keeps weak refs to
# tasks, so a fire-and-forget create_task() can be GC'd mid-await before the DB
# write completes. Holding the ref until done (then discarding) closes that race.
_save_tasks: set = set()


def get_agent_behavioral_baseline(agent_id: str) -> AgentBehavioralBaseline:
    """Get or create the behavioral baseline for an agent.

    Returns the in-memory cached baseline immediately.  If missing from cache,
    creates a fresh one.  Call ``ensure_baseline_loaded(agent_id)`` first from
    an async context to hydrate from PostgreSQL on cache miss.
    """
    if agent_id not in _baselines:
        _baselines[agent_id] = AgentBehavioralBaseline()
    return _baselines[agent_id]


async def ensure_baseline_loaded(agent_id: str) -> AgentBehavioralBaseline:
    """Load a behavioral baseline from PostgreSQL if not already cached.

    Should be called once when an agent resumes (e.g. at the start of
    ``get_agent_behavioral_baseline`` usage in an async handler).
    """
    if agent_id in _baselines:
        return _baselines[agent_id]

    try:
        from src.db import get_db
        db = get_db()
        stats_dict = await db.load_behavioral_baseline(agent_id)
        if stats_dict:
            _baselines[agent_id] = AgentBehavioralBaseline.from_dict(stats_dict)
            _logger.debug("Loaded behavioral baseline from DB for %s", agent_id)
            return _baselines[agent_id]
    except Exception:
        _logger.debug("Could not load behavioral baseline from DB for %s", agent_id, exc_info=True)

    # Fall through: create fresh baseline
    _baselines[agent_id] = AgentBehavioralBaseline()
    await _maybe_seed_cohort_prior(agent_id)
    return _baselines[agent_id]


async def _maybe_seed_cohort_prior(agent_id: str) -> None:
    """Cohort-prior warm-start for a cold-start agent. No-op unless enabled.

    Gated by ``UNITARES_COHORT_PRIOR`` (default OFF). When enabled, behavior
    depends on ``cohort_prior_mode()``:

    - ``observe`` (default): log the seed the agent WOULD receive; do NOT mutate
      the fresh baseline. Surfaces calibration-lift data for validation.
    - ``apply``: replace the fresh baseline with one seeded from the class cohort
      prior. The seed keeps its count below the z-score activation gate, so the
      agent still cannot z-score until it logs its own observations — the
      anti-poisoning invariant is preserved.

    Best-effort: any failure is swallowed at debug level so a resume never breaks
    on it. Imports are deferred to avoid a circular import (cohort_prior_source
    imports this module).
    """
    try:
        from src.cohort_prior import cohort_prior_enabled, cohort_prior_mode

        if not cohort_prior_enabled():
            return

        from src.db import get_db
        from src.cohort_prior_source import (
            default_classifier,
            get_cached_cohort_priors,
            observe_seed_gap,
        )

        agent_class = default_classifier()(agent_id)
        if agent_class is None:
            return
        priors = await get_cached_cohort_priors(get_db())
        observed = observe_seed_gap(agent_class, priors)
        if not observed:
            return

        if cohort_prior_mode() == "apply":
            prior = priors.get(agent_class)
            if prior is not None:
                _baselines[agent_id] = prior.seed_baseline()
                _logger.info(
                    "cohort-prior apply: agent=%s class=%s seeded=%s",
                    agent_id, agent_class, observed,
                )
        else:
            _logger.info(
                "cohort-prior shadow: agent=%s class=%s would_seed=%s",
                agent_id, agent_class, observed,
            )
    except Exception:
        _logger.debug("cohort-prior seed/observe failed for %s", agent_id, exc_info=True)


def schedule_baseline_save(agent_id: str) -> None:
    """Fire-and-forget: persist the current baseline to PostgreSQL.

    Safe to call from sync code inside an async event loop.
    """
    baseline = _baselines.get(agent_id)
    if baseline is None:
        return

    async def _do_save():
        try:
            from src.db import get_db
            db = get_db()
            await db.save_behavioral_baseline(agent_id, baseline.to_dict())
        except Exception:
            _logger.debug("Behavioral baseline save failed for %s", agent_id, exc_info=True)

    try:
        loop = asyncio.get_running_loop()
        task = loop.create_task(_do_save())
        _save_tasks.add(task)
        task.add_done_callback(_save_tasks.discard)
    except RuntimeError:
        pass  # No event loop — skip persistence (e.g. tests, CLI)


def compute_anomaly_entropy(
    baseline: AgentBehavioralBaseline,
    signals: Dict[str, Optional[float]],
    threshold: float = 2.0,
    penalty_per_anomaly: float = 0.05,
) -> float:
    """Compute entropy penalty from anomalous signals.

    Returns additional noise_S to add to the ODE update.
    Per-signal z_score already returns 0.0 with insufficient data (<5 samples),
    so anomaly detection is per-signal, not gated on all signals having data.
    Compatibility-only signals such as legacy ``coherence`` are ignored even
    when supplied: a field without meaningful dynamic range cannot support a
    z-score threshold or an entropy actuator.
    """
    penalty = 0.0
    for signal_name, value in signals.items():
        if signal_name not in baseline.ANOMALY_AUTHORITY_SIGNALS:
            continue
        if value is not None and baseline.is_anomalous(signal_name, value, threshold):
            penalty += penalty_per_anomaly
    return penalty
