"""
Calibration Checking System
Bins predictions by confidence and measures real accuracy to detect miscalibration.
"""

from typing import Any, Dict, List, Tuple, Optional
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
import json
import sys
import time
import os
import math
import asyncio
from copy import deepcopy
from uuid import uuid4

from src.calibration_mutations import (
    CalibrationVersionConflict, apply_mutation, make_mutation, projection_state,
)


@dataclass
class CalibrationBin:
    """Calibration bin statistics"""
    bin_range: Tuple[float, float]  # (min, max) confidence
    count: int
    predicted_correct: int  # How many times we predicted correct
    actual_correct: int     # How many times we were actually correct
    accuracy: float         # actual_correct / count
    expected_accuracy: float  # Mean confidence in this bin
    calibration_error: float   # |accuracy - expected_accuracy|


@dataclass
class ComplexityCalibrationBin:
    """Complexity calibration bin statistics"""
    bin_range: Tuple[float, float]  # (min, max) discrepancy
    count: int
    mean_discrepancy: float  # Mean absolute discrepancy in this bin
    mean_reported: float     # Mean reported complexity
    mean_derived: float      # Mean derived complexity
    high_discrepancy_rate: float  # Percentage with discrepancy > 0.3


# Calibration gating philosophy (2026-06-19, council-reviewed):
# only the safety-relevant error direction gates the `calibrated` flag.
# OVERCONFIDENCE — declared confidence materially exceeding the real success
# rate — is the failure that matters (acting on false certainty). The gap that
# counts as "material" matches the legacy blanket threshold so we narrow the
# direction without loosening the magnitude.
_OVERCONFIDENCE_GATE = 0.2

# Minimum margin before a confidence/outcome curve counts as "inverted". A
# near-ceiling jitter on a saturated channel (e.g. trajectory_health 0.969 at low
# confidence vs 0.933 at high) is noise, not evidence that confident verdicts are
# untrustworthy — the alarming "inverted curve" warning should not fire on it.
_CURVE_INVERSION_MARGIN = 0.05

# Distinguish an omitted live-write timestamp from an explicit unknown time on
# historical/backfill evidence.
_OBSERVED_AT_NOW = object()


CALIBRATION_STATUSES = frozenset({"calibrated", "miscalibrated", "unassessed"})


def resolve_calibration_status(is_calibrated: bool, metrics: Dict[str, Any]) -> str:
    """Return the authoritative tri-state status, with legacy-shape fallback.

    ``check_calibration`` historically returned only a boolean. ``True`` could
    mean either "eligible evidence passed" or "every bin was skipped", while
    ``False`` covered both measured failure and no data. New results always
    carry ``calibration_status``; the fallback keeps older mocks and external
    implementations readable without recreating that vacuity in live callers.
    """
    status = metrics.get("calibration_status")
    if status in CALIBRATION_STATUSES:
        return status

    strategic_bins = metrics.get("bins") or {}
    tactical_bins = (metrics.get("tactical_calibration") or {}).get("bins") or {}
    if metrics.get("error") or (not strategic_bins and not tactical_bins):
        return "unassessed"
    return "calibrated" if is_calibrated else "miscalibrated"


# Module-level so the test suite can redirect it (tests/conftest.py); the
# env var does the same for subprocess-spawned servers.
DEFAULT_STATE_FILE = Path(os.environ.get("UNITARES_CALIBRATION_STATE") or Path(__file__).parent.parent / "data" / "calibration_state.json")


class CalibrationChecker:
    """
    Checks calibration of confidence estimates.
    
    TWO-DIMENSIONAL CALIBRATION (per dialectic resolution 2025-12-10):
    
    1. TACTICAL CALIBRATION (per-decision):
       - Measures if individual decisions were correct at the time they were made
       - NO retroactive marking - decision correctness is fixed at decision time
       - Used for: sampling parameter adjustment (temperature, top_p)
       
    2. STRATEGIC CALIBRATION (trajectory health):
       - Measures if agents with high confidence end up in healthy states
       - Retroactive marking IS valid - trajectory outcomes matter
       - Used for: agent trust scoring, confidence estimates
    
    The "inverted curve" (high confidence = low accuracy) is VALID for strategic
    calibration - it reveals that overconfident agents have worse trajectories.
    But it was WRONG to use for tactical decisions.
    """
    
    def __init__(self, bins: List[Tuple[float, float]] = None, state_file: Path = None):
        """
        Initialize calibration checker with confidence bins.
        
        Default bins:
        - [0.0, 0.5]: Low confidence
        - [0.5, 0.7]: Medium-low confidence
        - [0.7, 0.8]: Medium-high confidence
        - [0.8, 0.9]: High confidence
        - [0.9, 1.0]: Very high confidence
        
        Args:
            bins: Confidence bins for calibration
            state_file: Path to calibration state file (defaults to data/calibration_state.json)
        """
        if bins is None:
            from src.calibration_delivery import CONFIDENCE_BINS
            bins = list(CONFIDENCE_BINS)
        self.bins = bins
        
        # Set up state file path
        if state_file is None:
            state_file = DEFAULT_STATE_FILE
        # The delivery worker pins this physical path. Aliases must use the
        # same lock and atomic replace rather than replacing the symlink itself.
        self.state_file = Path(state_file).resolve()

        # Backend: postgres (default), json (fallback)
        self._backend = os.getenv("UNITARES_CALIBRATION_BACKEND", "postgres").strip().lower()
        self._last_json_write = 0.0  # monotonic timestamp of last JSON snapshot write
        # Single-flight PG writer state (#1375): mutations mark dirty, one
        # drain task snapshots at write time so saves can't land out of order.
        self._save_dirty = False
        self._pg_writer_running = False

        # Resolve backend: postgres is default, json is fallback
        if self._backend not in ("json", "postgres"):
            self._backend = "postgres"
        
        # Initialize complexity bins (always needed)
        self.complexity_bins = [
            (0.0, 0.1),   # Low discrepancy (well-calibrated)
            (0.1, 0.3),   # Medium discrepancy (moderate calibration)
            (0.3, 0.5),   # High discrepancy (poor calibration)
            (0.5, 1.0)    # Very high discrepancy (severe mis-calibration)
        ]
        
        # Load existing state or reset
        self.load_state()
        self._storage_snapshot = self._snapshot_state()
        self._storage_version = (
            getattr(self, "_loaded_json_version", 0) if self._backend == "json" else None
        )
        self._writer_id = str(uuid4())
        self._writer_sequence = 0
        self._pending_mutation = None
        self._storage_lock = asyncio.Lock()
        self._persistence_error = None


    def _run_async(self, async_fn, *args, **kwargs):
        """Schedule async function on the running event loop (fire-and-forget).

        Previous implementation created a new event loop in a thread, which
        corrupted the shared asyncpg connection pool (bound to the main loop).
        Now schedules on the existing loop to avoid cross-loop contamination.
        """
        import asyncio

        try:
            loop = asyncio.get_running_loop()
            # We're inside an async context — schedule as a task
            loop.create_task(async_fn(*args, **kwargs))
            return True
        except RuntimeError:
            # No running loop (shouldn't happen in normal MCP flow, but safe fallback).
            # Use a dedicated connection instead of the shared pool.
            return False  # Skip DB save — JSON snapshot (below in save_state) is the fallback
    
    def reset(self):
        """Reset calibration statistics"""
        # STRATEGIC calibration (trajectory health) - retroactive marking allowed
        # This is the ORIGINAL bin_stats - renamed conceptually to "strategic"
        self.bin_stats = defaultdict(lambda: {
            'count': 0,
            'predicted_correct': 0,
            'actual_correct': 0,  # This gets updated retroactively
            'confidence_sum': 0.0
        })
        
        # TACTICAL calibration (per-decision) - NO retroactive marking
        # Decision correctness is fixed at decision time
        self.tactical_bin_stats = defaultdict(lambda: {
            'count': 0,
            'predicted_correct': 0,
            'actual_correct': 0,  # Fixed at decision time, never updated retroactively
            'confidence_sum': 0.0
        })

        # Per-channel tactical bin stats (parallel to aggregate above).
        # Populated when record_tactical_decision is called with signal_source.
        # Aggregate stats remain populated for back-compat regardless.
        self.tactical_bin_stats_by_channel = defaultdict(lambda: defaultdict(lambda: {
            'count': 0,
            'predicted_correct': 0,
            'actual_correct': 0,
            'confidence_sum': 0.0,
        }))

        # Additive, attributed observations for measurement-only candidates.
        # Legacy fleet bins have no recoverable agent dimension and are never
        # copied into these maps. Nothing in the live I/policy path reads them.
        self.bins_by_agent = {}
        self.tactical_bins_by_agent = {}
        
        # Ensure complexity_bins is initialized (may already be set in __init__)
        if not hasattr(self, 'complexity_bins'):
            self.complexity_bins = [
                (0.0, 0.1),   # Low discrepancy (well-calibrated)
                (0.1, 0.3),   # Medium discrepancy (moderate calibration)
                (0.3, 0.5),   # High discrepancy (poor calibration)
                (0.5, 1.0)    # Very high discrepancy (severe mis-calibration)
            ]
        self.complexity_stats = defaultdict(lambda: {
            'count': 0,
            'discrepancy_sum': 0.0,
            'reported_sum': 0.0,
            'derived_sum': 0.0,
            'high_discrepancy_count': 0  # Count with discrepancy > 0.3
        })
    
    def record_prediction(
        self,
        confidence: float,
        predicted_correct: bool,
        actual_correct: Optional[float],
        complexity_discrepancy: Optional[float] = None,
        *,
        agent_id: Optional[str] = None,
        observed_at: Any = _OBSERVED_AT_NOW,
    ):
        """
        Record a prediction for calibration checking.
        
        This records to STRATEGIC calibration (trajectory health).
        For tactical calibration, use record_tactical_decision().
        
        Args:
            confidence: Confidence estimate (0-1)
            predicted_correct: Whether we predicted correct (based on confidence threshold)
            actual_correct: Whether prediction was actually correct (ground truth)
            complexity_discrepancy: Optional complexity-EISV discrepancy (0-1) for calibration weighting
            agent_id: Known subject of this prediction. When supplied, a paired
                      correctness signal also updates measurement-only scoped bins.
                      Missing identity never borrows another agent's evidence.
            observed_at: Timestamp for the attributed evidence. Omission means
                         now; historical backfills must supply their original
                         time (explicit None remains unknown).
        """
        # Find which bin this confidence falls into
        bin_key = None
        for bin_min, bin_max in self.bins:
            if bin_min <= confidence < bin_max or (bin_max == 1.0 and confidence == 1.0):
                bin_key = f"{bin_min:.1f}-{bin_max:.1f}"
                break
        
        if bin_key is None:
            # Fallback to nearest bin
            bin_key = f"{self.bins[-1][0]:.1f}-{self.bins[-1][1]:.1f}"
        
        stats = self.bin_stats[bin_key]
        stats['count'] += 1
        stats['confidence_sum'] += confidence
        
        if predicted_correct:
            stats['predicted_correct'] += 1
        
        # Update actual correctness signal if provided.
        #
        # IMPORTANT: In UNITARES, "actual_correct" is allowed to be a *weighted* signal
        # (e.g. peer verification weight, or a trajectory-health proxy in [0,1]),
        # not only a strict boolean. This enables dynamic (non-manual) calibration.
        if actual_correct is not None:
            stats['actual_correct'] += float(actual_correct)
            self._record_agent_bin(
                'bins_by_agent', agent_id, bin_key, confidence,
                predicted_correct, float(actual_correct), observed_at,
            )
            # Auto-save after recording a prediction with any correctness signal
            self.save_state()
        
        # Record complexity discrepancy if provided
        if complexity_discrepancy is not None:
            self.record_complexity_discrepancy(abs(complexity_discrepancy))
    
    def record_tactical_decision(self, confidence: float, decision: str,
                                  immediate_outcome: bool,
                                  signal_source: Optional[str] = None,
                                  include_in_aggregate: bool = True,
                                  *, agent_id: Optional[str] = None,
                                  observed_at: Any = _OBSERVED_AT_NOW):
        """
        Record a decision for TACTICAL calibration (per-decision, no retroactive).

        This measures if individual decisions were correct AT THE TIME they were made.
        Unlike strategic calibration, this is NEVER updated retroactively.

        Args:
            confidence: Confidence estimate at decision time (0-1)
            decision: The decision made ("proceed", "pause", etc.)
            immediate_outcome: Whether the decision was correct based on immediate context
                              (not trajectory outcomes - that's strategic calibration)
            signal_source: Optional channel name (e.g. "tests", "tasks"). When provided,
                           the row is also recorded in tactical_bin_stats_by_channel for
                           per-channel reliability breakdown.
            include_in_aggregate: Whether the row also trains the aggregate
                           tactical_bin_stats. The aggregate is reserved for
                           hard-exogenous outcome-graded rows (test_*/task_*
                           via outcome_events); self-relative feeders — the
                           trajectory drift-improvement signal — must pass
                           False plus their own signal_source so the channels
                           stay semantically pure (#1321: mixing a self-relative
                           quality signal into the same bins as pass/fail
                           outcomes is the same category error, in miniature,
                           as the removed tool-success feeder).
            agent_id: Known subject, for additive scoped tactical bins. Rows
                      excluded from the aggregate are excluded from these too.
            observed_at: Timestamp for attributed evidence. Omission means now.

        Example:
            - Decision "proceed" is tactically correct if agent could proceed without immediate issues
            - Decision "pause" is tactically correct if there was a genuine reason to pause
            - This is independent of whether the agent later has problems (that's strategic)
        """
        # Find which bin this confidence falls into
        bin_key = None
        for bin_min, bin_max in self.bins:
            if bin_min <= confidence < bin_max or (bin_max == 1.0 and confidence == 1.0):
                bin_key = f"{bin_min:.1f}-{bin_max:.1f}"
                break

        if bin_key is None:
            bin_key = f"{self.bins[-1][0]:.1f}-{self.bins[-1][1]:.1f}"

        # Initialize tactical_bin_stats if needed (backward compatibility)
        if not hasattr(self, 'tactical_bin_stats'):
            self.tactical_bin_stats = defaultdict(lambda: {
                'count': 0,
                'predicted_correct': 0,
                'actual_correct': 0,
                'confidence_sum': 0.0
            })

        # FIXED: predicted_correct is based on confidence, not decision
        # High confidence (>=0.5) = we predicted correct
        # Low confidence (<0.5) = we predicted incorrect
        # This measures calibration: "When I said I was X% confident, was I right?"
        predicted_correct = confidence >= 0.5

        if include_in_aggregate:
            stats = self.tactical_bin_stats[bin_key]
            stats['count'] += 1
            stats['confidence_sum'] += confidence
            if predicted_correct:
                stats['predicted_correct'] += 1
            # Tactical correctness is fixed at decision time - no retroactive updates!
            if immediate_outcome:
                stats['actual_correct'] += 1
            self._record_agent_bin(
                'tactical_bins_by_agent', agent_id, bin_key, confidence,
                predicted_correct, float(bool(immediate_outcome)), observed_at,
            )

        # Per-channel routing (additive — aggregate above is unchanged).
        if signal_source:
            if not hasattr(self, 'tactical_bin_stats_by_channel'):
                # Backward-compat for instances created before this field existed.
                self.tactical_bin_stats_by_channel = defaultdict(lambda: defaultdict(lambda: {
                    'count': 0,
                    'predicted_correct': 0,
                    'actual_correct': 0,
                    'confidence_sum': 0.0,
                }))
            channel_stats = self.tactical_bin_stats_by_channel[signal_source][bin_key]
            channel_stats['count'] += 1
            channel_stats['confidence_sum'] += confidence
            if predicted_correct:
                channel_stats['predicted_correct'] += 1
            if immediate_outcome:
                channel_stats['actual_correct'] += 1

        # Save state
        self.save_state()

    def _record_agent_bin(
        self, attribute: str, agent_id: Optional[str], bin_key: str,
        confidence: float, predicted_correct: bool, actual_correct: float,
        observed_at: Any,
    ) -> None:
        """Collect one attributed pair without changing any fleet statistic."""
        if not isinstance(agent_id, str) or not agent_id.strip():
            return
        if not hasattr(self, attribute):
            setattr(self, attribute, {})
        agent_bins = getattr(self, attribute).setdefault(agent_id, {})
        stats = agent_bins.setdefault(bin_key, {
            'count': 0, 'predicted_correct': 0, 'actual_correct': 0.0,
            'confidence_sum': 0.0, 'last_observed_at': None,
        })
        stats['count'] += 1
        stats['predicted_correct'] += int(bool(predicted_correct))
        stats['actual_correct'] += actual_correct
        stats['confidence_sum'] += confidence
        normalized = self._normalize_observed_at(observed_at)
        if normalized is not None:
            current = self._normalize_observed_at(
                stats.get('last_observed_at'), default_now=False,
            )
            if current is None or normalized > current:
                stats['last_observed_at'] = normalized

    @staticmethod
    def _normalize_observed_at(
        observed_at: Any,
        *,
        default_now: bool = True,
    ) -> Optional[str]:
        """Return a UTC timestamp, refusing ambiguous historical evidence."""
        now = datetime.now(timezone.utc)
        if observed_at is _OBSERVED_AT_NOW and default_now:
            value = now
        elif observed_at is None or observed_at is _OBSERVED_AT_NOW:
            return None
        elif isinstance(observed_at, str) and not observed_at:
            return None
        elif isinstance(observed_at, datetime):
            value = observed_at
        elif isinstance(observed_at, str):
            try:
                value = datetime.fromisoformat(observed_at.replace('Z', '+00:00'))
            except ValueError:
                return None
        else:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            return None
        return value.astimezone(timezone.utc).isoformat()

    def compute_agent_calibration_candidate(
        self, agent_id: str, *, now: Optional[datetime] = None,
        min_samples_per_bin: int = 5, max_staleness_days: float = 7.0,
    ) -> Dict[str, Any]:
        """Measurement-only strategic candidate; never an input to live I.

        Preserve the current strategic estimator: an unweighted mean of the
        absolute confidence/outcome gaps in bins with at least five samples.
        This channel can contain peer/proxy signals; scoping it does not turn
        it into verified correctness. Unattributed historical data is absent.

        The seven-day rule is a recent-ACTIVITY criterion per bin, matching the
        duration already used by the confidence corrector. Counts remain
        lifetime counts: one recent pair does not make all past evidence recent.
        Missing, malformed, naive or future timestamps cannot certify freshness.
        No status or statistic here authorizes policy or changes live estimates.
        """
        if min_samples_per_bin < 1:
            raise ValueError('min_samples_per_bin must be positive')
        if not math.isfinite(max_staleness_days) or max_staleness_days < 0:
            raise ValueError('max_staleness_days must be finite and nonnegative')
        now = now or datetime.now(timezone.utc)
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError('now must carry a timezone')
        now = now.astimezone(timezone.utc)
        identity = agent_id if isinstance(agent_id, str) and agent_id.strip() else None
        result = {
            'schema': 'agent_calibration_candidate.v1',
            'mode': 'measurement_only',
            'policy_applied': False,
            'scope': 'agent',
            'agent_id': identity,
            'estimator': 'mean_absolute_strategic_bin_error',
            'evidence_channel': 'strategic_mixed_proxy',
            'evidence_status': 'no_data' if identity else 'missing_identity',
            'calibration_error': None,
            'sample_count': 0,
            'eligible_sample_count': 0,
            'eligible_bin_count': 0,
            'newest_observation_at': None,
            'age_days': None,
            'freshness_status': 'unknown',
            'freshness_rule': 'per_bin_recent_activity',
            'max_staleness_days': max_staleness_days,
            'min_samples_per_bin': min_samples_per_bin,
            'sample_window': 'lifetime',
            'freshness_note': 'Recent activity does not imply all supporting samples are recent.',
            'excluded_bins': {},
        }
        if identity is None:
            return result
        bins = getattr(self, 'bins_by_agent', {}).get(identity, {})
        if not bins:
            return result

        gaps = []
        newest = None
        for key, stats in bins.items():
            try:
                count = int(stats['count'])
                if count <= 0:
                    raise ValueError('nonpositive count')
                expected = float(stats['confidence_sum']) / count
                actual = float(stats['actual_correct']) / count
                if not all(math.isfinite(v) and 0 <= v <= 1 for v in (expected, actual)):
                    raise ValueError('invalid bin probabilities')
            except (KeyError, TypeError, ValueError, OverflowError):
                result['excluded_bins'][key] = 'invalid_statistics'
                continue
            result['sample_count'] += count
            try:
                timestamp = stats.get('last_observed_at')
                observed = datetime.fromisoformat(timestamp.replace('Z', '+00:00'))
                if observed.tzinfo is None or observed.utcoffset() is None:
                    raise ValueError('timestamp has no timezone')
                observed = observed.astimezone(timezone.utc)
                age = (now - observed).total_seconds() / 86400.0
                if age < 0:
                    raise ValueError('future timestamp')
            except (AttributeError, TypeError, ValueError, OverflowError):
                result['excluded_bins'][key] = 'invalid_timestamp'
                continue
            newest = max(newest, observed) if newest is not None else observed
            if count < min_samples_per_bin:
                result['excluded_bins'][key] = 'insufficient_samples'
            elif age > max_staleness_days:
                result['excluded_bins'][key] = 'stale'
            else:
                gaps.append(abs(expected - actual))
                result['eligible_sample_count'] += count

        if newest is not None:
            result['newest_observation_at'] = newest.isoformat()
            result['age_days'] = (now - newest).total_seconds() / 86400.0
            result['freshness_status'] = (
                'recent' if result['age_days'] <= max_staleness_days else 'stale'
            )
        if gaps:
            result['evidence_status'] = 'available'
            result['calibration_error'] = sum(gaps) / len(gaps)
            result['eligible_bin_count'] = len(gaps)
        else:
            reasons = set(result['excluded_bins'].values())
            result['evidence_status'] = (
                next(iter(reasons)) if len(reasons) == 1 else 'unavailable'
            )
        return result

    def compute_agent_tactical_calibration_channel(
        self,
        agent_id: str,
        *,
        now: Optional[datetime] = None,
        max_staleness_days: float = 30.0,
    ) -> Dict[str, Any]:
        """Reported per-agent tactical calibration channel beside I (#2818 §3.0).

        Reads ``tactical_bins_by_agent`` (populated only by hard-exogenous
        tactical decisions with ``include_in_aggregate=True``, never by the
        strategic ``trajectory_health`` proxy or self-relative drift checks)
        and computes the sample-weighted binned ECE across all populated bins
        without the ``count >= 5`` per-bin cliff that zeroed out 100% of agents
        in ``compute_agent_calibration_candidate`` (#2818 §3.1).

        When ``n_verified_pairs == 0``, reports ``value=None``,
        ``calibration_error=None``, ``evidence_status="unavailable"``, and
        ``default_reason="no_verified_agent_pairs"`` rather than substituting a
        numeric ``0.75`` stand-in.

        Additive freshness diagnostics (``recent_*``, ``stale_*``,
        ``untimestamped_*``, ``invalid_timestamp_*``, ``recent_only_*``,
        ``freshness_mixed``) partition populated bins and pair counts at **bin
        granularity** (``freshness_granularity = "bin_last_observed_at"``),
        because ``_record_agent_bin`` stores one ``last_observed_at`` timestamp
        per confidence bin rather than individual pair timestamps. Absent
        (``None``) timestamps count under ``untimestamped_*``; malformed,
        timezone-naive, or future (``last_observed_at > now``, e.g. clock skew)
        timestamps cannot certify freshness (matching
        ``compute_agent_calibration_candidate``) and count under
        ``invalid_timestamp_*``. Cross-bin staleness or uncertified-timestamp
        mixing is surfaced directly via ``freshness_mixed``; a new observation
        landing in an existing bin refreshes that bin's timestamp.
        """
        if not math.isfinite(max_staleness_days) or max_staleness_days < 0:
            raise ValueError('max_staleness_days must be finite and nonnegative')
        now = now or datetime.now(timezone.utc)
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError('now must carry a timezone')
        now = now.astimezone(timezone.utc)
        identity = agent_id if isinstance(agent_id, str) and agent_id.strip() else None
        result: Dict[str, Any] = {
            'schema': 'agent_tactical_calibration_channel.v1',
            'mode': 'measurement_only',
            'policy_applied': False,
            'scope': 'agent',
            'agent_id': identity,
            'estimator': 'sample_weighted_tactical_bin_ece',
            'evidence_channel': 'tactical_hard_exogenous',
            'value': None,
            'calibration_error': None,
            'coverage': 'none',
            'n_verified_pairs': 0,
            'populated_bin_count': 0,
            'newest_pair_at': None,
            'age_days': None,
            'freshness_status': 'unknown',
            'max_staleness_days': max_staleness_days,
            'evidence_status': 'unavailable' if identity else 'missing_identity',
            'default_reason': (
                'no_verified_agent_pairs' if identity else 'missing_identity'
            ),
            'excluded_bins': {},
            'freshness_granularity': 'bin_last_observed_at',
            'recent_bin_count': 0,
            'stale_bin_count': 0,
            'untimestamped_bin_count': 0,
            'invalid_timestamp_bin_count': 0,
            'recent_n_pairs': 0,
            'stale_n_pairs': 0,
            'untimestamped_n_pairs': 0,
            'invalid_timestamp_n_pairs': 0,
            'recent_only_calibration_error': None,
            'recent_only_value': None,
            'freshness_mixed': False,
        }
        if identity is None:
            return result
        bins = getattr(self, 'tactical_bins_by_agent', {}).get(identity, {})
        if not bins:
            return result

        weighted_gap_sum = 0.0
        total_pairs = 0
        populated_bins = 0
        recent_weighted_gap_sum = 0.0
        recent_bin_count = 0
        stale_bin_count = 0
        untimestamped_bin_count = 0
        invalid_timestamp_bin_count = 0
        recent_n_pairs = 0
        stale_n_pairs = 0
        untimestamped_n_pairs = 0
        invalid_timestamp_n_pairs = 0
        newest = None
        for key, stats in bins.items():
            try:
                count = int(stats['count'])
                if count <= 0:
                    raise ValueError('nonpositive count')
                expected = float(stats['confidence_sum']) / count
                actual = float(stats['actual_correct']) / count
                if not all(math.isfinite(v) and 0 <= v <= 1 for v in (expected, actual)):
                    raise ValueError('invalid bin probabilities')
            except (KeyError, TypeError, ValueError, OverflowError):
                result['excluded_bins'][key] = 'invalid_statistics'
                continue

            bin_freshness = 'untimestamped'
            timestamp = stats.get('last_observed_at')
            if timestamp is not None:
                try:
                    if not isinstance(timestamp, str):
                        raise TypeError('timestamp must be a string')
                    observed = datetime.fromisoformat(timestamp.replace('Z', '+00:00'))
                    if observed.tzinfo is None or observed.utcoffset() is None:
                        raise ValueError('timestamp has no timezone')
                    observed = observed.astimezone(timezone.utc)
                    age = (now - observed).total_seconds() / 86400.0
                    if age < 0:
                        bin_freshness = 'invalid_timestamp'
                    else:
                        newest = max(newest, observed) if newest is not None else observed
                        bin_freshness = 'recent' if age <= max_staleness_days else 'stale'
                except (AttributeError, TypeError, ValueError, OverflowError):
                    bin_freshness = 'invalid_timestamp'

            gap = abs(expected - actual)
            weighted_gap_sum += count * gap
            total_pairs += count
            populated_bins += 1
            if bin_freshness == 'untimestamped':
                untimestamped_bin_count += 1
                untimestamped_n_pairs += count
            elif bin_freshness == 'invalid_timestamp':
                invalid_timestamp_bin_count += 1
                invalid_timestamp_n_pairs += count
            elif bin_freshness == 'recent':
                recent_bin_count += 1
                recent_n_pairs += count
                recent_weighted_gap_sum += count * gap
            else:
                stale_bin_count += 1
                stale_n_pairs += count

        result['recent_bin_count'] = recent_bin_count
        result['stale_bin_count'] = stale_bin_count
        result['untimestamped_bin_count'] = untimestamped_bin_count
        result['invalid_timestamp_bin_count'] = invalid_timestamp_bin_count
        result['recent_n_pairs'] = recent_n_pairs
        result['stale_n_pairs'] = stale_n_pairs
        result['untimestamped_n_pairs'] = untimestamped_n_pairs
        result['invalid_timestamp_n_pairs'] = invalid_timestamp_n_pairs
        if recent_n_pairs > 0:
            recent_err = max(0.0, min(1.0, recent_weighted_gap_sum / recent_n_pairs))
            result['recent_only_calibration_error'] = recent_err
            result['recent_only_value'] = max(0.0, min(1.0, 1.0 - recent_err))

        if newest is not None:
            result['newest_pair_at'] = newest.isoformat()
            result['age_days'] = (now - newest).total_seconds() / 86400.0
            result['freshness_status'] = (
                'recent' if result['age_days'] <= max_staleness_days else 'stale'
            )
        result['freshness_mixed'] = bool(
            result['freshness_status'] == 'recent'
            and (
                stale_n_pairs > 0
                or untimestamped_n_pairs > 0
                or invalid_timestamp_n_pairs > 0
            )
        )

        if total_pairs > 0:
            cal_err = max(0.0, min(1.0, weighted_gap_sum / total_pairs))
            result['calibration_error'] = cal_err
            result['value'] = max(0.0, min(1.0, 1.0 - cal_err))
            result['n_verified_pairs'] = total_pairs
            result['populated_bin_count'] = populated_bins
            result['evidence_status'] = 'available'
            result['default_reason'] = None
            if total_pairs < 5:
                result['coverage'] = 'low'
            elif total_pairs < 20:
                result['coverage'] = 'medium'
            else:
                result['coverage'] = 'high'
        return result
    
    def record_complexity_discrepancy(self, discrepancy: float, reported_complexity: Optional[float] = None,
                                     derived_complexity: Optional[float] = None):
        """
        Record complexity-EISV discrepancy for calibration tracking.
        
        Args:
            discrepancy: Absolute discrepancy between reported and derived complexity (0-1)
            reported_complexity: Optional reported complexity value
            derived_complexity: Optional derived complexity value
        """
        # Find which complexity bin this discrepancy falls into
        bin_key = None
        for bin_min, bin_max in self.complexity_bins:
            if bin_min <= discrepancy < bin_max or (bin_max == 1.0 and discrepancy == 1.0):
                bin_key = f"{bin_min:.1f}-{bin_max:.1f}"
                break
        
        if bin_key is None:
            # Fallback to highest bin
            bin_key = f"{self.complexity_bins[-1][0]:.1f}-{self.complexity_bins[-1][1]:.1f}"
        
        stats = self.complexity_stats[bin_key]
        stats['count'] += 1
        stats['discrepancy_sum'] += discrepancy
        
        if reported_complexity is not None:
            stats['reported_sum'] += reported_complexity
        if derived_complexity is not None:
            stats['derived_sum'] += derived_complexity
        
        # Track high discrepancies (>0.3 threshold)
        if discrepancy > 0.3:
            stats['high_discrepancy_count'] += 1
    
    def get_complexity_calibration_weight(self, discrepancy: Optional[float]) -> float:
        """
        Get calibration weight based on complexity discrepancy.
        
        Lower discrepancy = higher weight (more reliable calibration signal)
        Higher discrepancy = lower weight (less reliable calibration signal)
        
        Args:
            discrepancy: Complexity-EISV discrepancy (0-1), or None if unavailable
        
        Returns:
            Weight factor (0.0-1.0) for confidence calibration updates
        """
        if discrepancy is None:
            return 1.0  # Default weight if no complexity data
        
        abs_discrepancy = abs(discrepancy)
        
        # Weight function: inverse relationship with discrepancy
        # Low discrepancy (<0.1) → high weight (1.0)
        # Medium discrepancy (0.1-0.3) → medium weight (0.7)
        # High discrepancy (>0.3) → low weight (0.4)
        if abs_discrepancy < 0.1:
            return 1.0
        elif abs_discrepancy < 0.3:
            # Linear interpolation: 0.1 → 1.0, 0.3 → 0.7
            return 1.0 - (abs_discrepancy - 0.1) * 1.5  # (0.3-0.1) * 1.5 = 0.3, so 1.0-0.3=0.7
        else:
            # High discrepancy: weight decreases further
            # 0.3 → 0.4, 0.5 → 0.2, 1.0 → 0.0
            if abs_discrepancy >= 1.0:
                return 0.0
            # Linear: 0.3 → 0.4, 1.0 → 0.0
            return max(0.0, 0.4 - (abs_discrepancy - 0.3) * (0.4 / 0.7))  # 0.4/0.7 ≈ 0.57
    
    def compute_complexity_calibration_metrics(self) -> Dict[str, ComplexityCalibrationBin]:
        """Compute complexity calibration metrics for each bin"""
        results = {}
        
        for bin_key, stats in self.complexity_stats.items():
            if stats['count'] == 0:
                continue
            
            # Parse bin range
            bin_min, bin_max = map(float, bin_key.split('-'))
            
            mean_discrepancy = stats['discrepancy_sum'] / stats['count']
            mean_reported = stats['reported_sum'] / stats['count'] if stats['reported_sum'] > 0 else None
            mean_derived = stats['derived_sum'] / stats['count'] if stats['derived_sum'] > 0 else None
            high_discrepancy_rate = stats['high_discrepancy_count'] / stats['count']
            
            results[bin_key] = ComplexityCalibrationBin(
                bin_range=(bin_min, bin_max),
                count=stats['count'],
                mean_discrepancy=mean_discrepancy,
                mean_reported=mean_reported or 0.0,
                mean_derived=mean_derived or 0.0,
                high_discrepancy_rate=high_discrepancy_rate
            )
        
        return results
    
    def compute_calibration_metrics(self) -> Dict[str, CalibrationBin]:
        """
        Compute STRATEGIC calibration metrics (trajectory health).
        
        This measures trajectory outcomes by confidence level.
        High confidence agents SHOULD end up in better states.
        If they don't, the inverted curve is a VALID signal of overconfidence.
        """
        results = {}
        
        for bin_key, stats in self.bin_stats.items():
            if stats['count'] == 0:
                continue
            
            # Parse bin range
            bin_min, bin_max = map(float, bin_key.split('-'))
            
            # Rename "accuracy" to "trajectory_health" conceptually
            # (keeping variable names for backward compatibility)
            accuracy = stats['actual_correct'] / stats['count']
            expected_accuracy = stats['confidence_sum'] / stats['count']
            calibration_error = abs(accuracy - expected_accuracy)
            
            results[bin_key] = CalibrationBin(
                bin_range=(bin_min, bin_max),
                count=stats['count'],
                predicted_correct=stats['predicted_correct'],
                actual_correct=stats['actual_correct'],
                accuracy=accuracy,  # This is really "trajectory_health"
                expected_accuracy=expected_accuracy,
                calibration_error=calibration_error
            )
        
        return results
    
    def compute_tactical_metrics(self) -> Dict[str, CalibrationBin]:
        """
        Compute TACTICAL calibration metrics (per-decision correctness).
        
        This measures if individual decisions were correct at the time.
        NO retroactive marking - this reflects decision quality, not trajectory.
        Use this for sampling parameter adjustment.
        """
        results = {}
        
        # Initialize tactical_bin_stats if needed (backward compatibility)
        if not hasattr(self, 'tactical_bin_stats'):
            return results  # No tactical data yet
        
        for bin_key, stats in self.tactical_bin_stats.items():
            if stats['count'] == 0:
                continue
            
            # Parse bin range
            bin_min, bin_max = map(float, bin_key.split('-'))
            
            accuracy = stats['actual_correct'] / stats['count']
            expected_accuracy = stats['confidence_sum'] / stats['count']
            calibration_error = abs(accuracy - expected_accuracy)
            
            results[bin_key] = CalibrationBin(
                bin_range=(bin_min, bin_max),
                count=stats['count'],
                predicted_correct=stats['predicted_correct'],
                actual_correct=stats['actual_correct'],
                accuracy=accuracy,  # This is real per-decision accuracy
                expected_accuracy=expected_accuracy,
                calibration_error=calibration_error
            )

        return results

    def compute_tactical_metrics_per_channel(self) -> Dict[str, Dict[str, CalibrationBin]]:
        """
        Compute per-channel tactical calibration metrics.

        Returns {channel: {bin_key: CalibrationBin}} so callers can ask
        "miscalibrated where?" instead of just "miscalibrated".
        """
        results: Dict[str, Dict[str, CalibrationBin]] = {}

        if not hasattr(self, 'tactical_bin_stats_by_channel'):
            return results

        for channel, channel_bins in self.tactical_bin_stats_by_channel.items():
            channel_results: Dict[str, CalibrationBin] = {}
            for bin_key, stats in channel_bins.items():
                if stats['count'] == 0:
                    continue
                bin_min, bin_max = map(float, bin_key.split('-'))
                accuracy = stats['actual_correct'] / stats['count']
                expected_accuracy = stats['confidence_sum'] / stats['count']
                calibration_error = abs(accuracy - expected_accuracy)
                channel_results[bin_key] = CalibrationBin(
                    bin_range=(bin_min, bin_max),
                    count=stats['count'],
                    predicted_correct=stats['predicted_correct'],
                    actual_correct=stats['actual_correct'],
                    accuracy=accuracy,
                    expected_accuracy=expected_accuracy,
                    calibration_error=calibration_error,
                )
            if channel_results:
                results[channel] = channel_results

        return results

    def check_calibration(self, min_samples_per_bin: int = 10, include_complexity: bool = True) -> Tuple[bool, Dict]:
        """
        Check if calibration is acceptable.
        
        Returns TWO-DIMENSIONAL calibration:
        - STRATEGIC (trajectory_health): Do confident agents end up healthy?
        - TACTICAL (per_decision): Are individual decisions correct at the time?
        
        Args:
            min_samples_per_bin: Minimum samples per bin to consider calibrated
            include_complexity: Whether to include complexity calibration metrics
        
        Returns:
            ``(is_calibrated, metrics_dict)``. ``is_calibrated`` is the legacy
            boolean and remains backward compatible. Consumers should use the
            authoritative ``metrics_dict["calibration_status"]`` tri-state plus
            ``metrics_dict["assessability"]`` so skipped bins are not mistaken
            for evidence of calibration.
        """
        # STRATEGIC calibration (trajectory health)
        strategic_metrics = self.compute_calibration_metrics()
        
        # TACTICAL calibration (per-decision)
        tactical_metrics = self.compute_tactical_metrics()
        
        if not strategic_metrics and not tactical_metrics:
            return False, {
                "error": "No calibration data",
                "is_calibrated": False,
                "calibration_status": "unassessed",
                "assessability": {
                    "overall": False,
                    "strategic": False,
                    "tactical": False,
                    "minimum_samples_per_bin": min_samples_per_bin,
                    "reason": "No strategic or tactical calibration bins contain data.",
                },
                "issues": [],
                "advisories": [],
            }

        strategic_eligible_bins = [
            bin_key for bin_key, metrics in strategic_metrics.items()
            if metrics.count >= min_samples_per_bin
        ]
        tactical_eligible_bins = [
            bin_key for bin_key, metrics in tactical_metrics.items()
            if metrics.count >= min_samples_per_bin
        ]
        strategic_assessable = bool(strategic_eligible_bins)
        tactical_assessable = bool(tactical_eligible_bins)
        
        # Check strategic calibration.
        #
        # The strategic truth signal is trajectory_health — a SATURATED proxy.
        # It sits near ~0.97-0.99 across every confidence bin because the basin
        # self-heals nearly everyone regardless of declared confidence. A
        # near-constant outcome carries no calibration information: low-confidence
        # bins look "underconfident" against it by construction, not because an
        # agent is miscalibrated in a way that matters. So the blanket
        # calibration_error > 0.2 check is DEMOTED to advisory here; the only
        # strategic condition that still gates is the genuine danger direction
        # (high confidence paired with low trajectory health).
        issues = []
        strategic_issues = []
        strategic_advisories = []
        for bin_key, bin_metrics in strategic_metrics.items():
            if bin_metrics.count < min_samples_per_bin:
                continue

            # Danger direction: high confidence but low trajectory health — gates.
            if bin_metrics.bin_range[0] >= 0.8 and bin_metrics.accuracy < 0.7:
                strategic_issues.append(
                    f"Bin {bin_key}: high confidence ({bin_metrics.expected_accuracy:.2f}) "
                    f"but low trajectory health ({bin_metrics.accuracy:.2f})"
                )

            # Large error against the saturated proxy — advisory only, does not gate.
            if bin_metrics.calibration_error > 0.2:
                strategic_advisories.append(
                    f"Bin {bin_key}: large strategic calibration error "
                    f"({bin_metrics.calibration_error:.2f}) — advisory, trajectory_health proxy"
                )

        # Check tactical calibration (if we have data).
        #
        # The TACTICAL channel is grounded in hard exogenous outcomes (tests,
        # commands, lint), so its errors are real. Both directions are reported,
        # but only OVERCONFIDENCE gates: declaring more confidence than outcomes
        # justify is the safety-relevant failure. Underconfidence is advisory.
        tactical_issues = []
        tactical_advisories = []
        for bin_key, bin_metrics in tactical_metrics.items():
            if bin_metrics.count < min_samples_per_bin:
                continue

            overconfidence_gap = bin_metrics.expected_accuracy - bin_metrics.accuracy

            if bin_metrics.bin_range[0] >= 0.8 and bin_metrics.accuracy < 0.7:
                # Danger direction: high confidence but low decision accuracy.
                tactical_issues.append(
                    f"Bin {bin_key}: high confidence ({bin_metrics.expected_accuracy:.2f}) "
                    f"but low decision accuracy ({bin_metrics.accuracy:.2f})"
                )
            elif overconfidence_gap > _OVERCONFIDENCE_GATE:
                # Overconfidence in any populated bin: declared confidence
                # materially exceeds the real success rate.
                tactical_issues.append(
                    f"Bin {bin_key}: overconfident — declared {bin_metrics.expected_accuracy:.2f} "
                    f"but only {bin_metrics.accuracy:.2f} of decisions succeeded "
                    f"(gap {overconfidence_gap:.2f})"
                )
            elif -overconfidence_gap > _OVERCONFIDENCE_GATE:
                # Underconfidence — real, but not safety-relevant. Advisory only.
                tactical_advisories.append(
                    f"Bin {bin_key}: underconfident — declared {bin_metrics.expected_accuracy:.2f} "
                    f"but {bin_metrics.accuracy:.2f} succeeded — advisory"
                )

        is_calibrated = len(strategic_issues) == 0 and len(tactical_issues) == 0
        
        result = {
            "is_calibrated": is_calibrated,
            "issues": strategic_issues + tactical_issues,
            # Non-gating observations (underconfidence, saturated-proxy error).
            "advisories": strategic_advisories + tactical_advisories,
            # STRATEGIC calibration (trajectory health) - formerly just "bins"
            "strategic_calibration": {
                "description": "Trajectory health by confidence level (retroactive marking)",
                "use_for": "Agent trust scoring, confidence estimates",
                "assessable": strategic_assessable,
                "eligible_bins": strategic_eligible_bins,
                "bins": {k: {
                    "count": v.count,
                    "trajectory_health": v.accuracy,  # Renamed from "accuracy"
                    "expected_confidence": v.expected_accuracy,
                    "calibration_error": v.calibration_error
                } for k, v in strategic_metrics.items()}
            },
            # Backward compatibility: keep "bins" key pointing to strategic
            "bins": {k: {
                "count": v.count,
                "accuracy": v.accuracy,  # Keep old name for backward compat
                "trajectory_health": v.accuracy,  # Also provide new name
                "expected_accuracy": v.expected_accuracy,
                "calibration_error": v.calibration_error
            } for k, v in strategic_metrics.items()}
        }
        
        # TACTICAL calibration (per-decision)
        if tactical_metrics:
            result["tactical_calibration"] = {
                "description": "Per-decision correctness (no retroactive marking)",
                "use_for": "Sampling parameter adjustment (temperature, top_p)",
                "assessable": tactical_assessable,
                "eligible_bins": tactical_eligible_bins,
                "bins": {k: {
                    "count": v.count,
                    "decision_accuracy": v.accuracy,
                    "expected_confidence": v.expected_accuracy,
                    "calibration_error": v.calibration_error
                } for k, v in tactical_metrics.items()}
            }
        else:
            result["tactical_calibration"] = {
                "description": "Per-decision correctness (no retroactive marking)",
                "use_for": "Sampling parameter adjustment (temperature, top_p)",
                "assessable": False,
                "eligible_bins": [],
                "bins": {},
                "note": "No tactical data yet - call record_tactical_decision() to populate"
            }
        
        # Add complexity calibration if requested
        if include_complexity:
            complexity_metrics = self.compute_complexity_calibration_metrics()
            if complexity_metrics:
                result["complexity_calibration"] = {
                    k: {
                        "count": v.count,
                        "mean_discrepancy": v.mean_discrepancy,
                        "mean_reported": v.mean_reported,
                        "mean_derived": v.mean_derived,
                        "high_discrepancy_rate": v.high_discrepancy_rate
                    } for k, v in complexity_metrics.items()
                }
                
                # Add complexity calibration issues
                total_complexity_samples = sum(v.count for v in complexity_metrics.values())
                high_discrepancy_total = sum(
                    v.count * v.high_discrepancy_rate for v in complexity_metrics.values()
                )
                high_discrepancy_rate = high_discrepancy_total / total_complexity_samples if total_complexity_samples > 0 else 0
                
                if high_discrepancy_rate > 0.5:  # More than 50% high discrepancy
                    issues.append(
                        f"Complexity calibration: {high_discrepancy_rate:.1%} of samples show high discrepancy (>0.3)"
                    )
                    is_calibrated = False
        
        result["is_calibrated"] = is_calibrated
        # `issues` is the gating set. Include complexity issues (which set
        # is_calibrated=False above) so a False verdict is never returned with an
        # empty issues list — that previously made complexity failures invisible.
        result["issues"] = strategic_issues + tactical_issues + issues
        result["advisories"] = strategic_advisories + tactical_advisories

        # Authoritative tri-state contract. A detected failure remains
        # ``miscalibrated`` even when the other arm is unassessed; otherwise both
        # strategic and tactical arms need at least one eligible bin before the
        # overall status can say ``calibrated``. The legacy boolean above stays
        # unchanged so existing callers do not suddenly enter correction paths.
        strategic_status = (
            "miscalibrated" if strategic_issues
            else "calibrated" if strategic_assessable
            else "unassessed"
        )
        tactical_status = (
            "miscalibrated" if tactical_issues
            else "calibrated" if tactical_assessable
            else "unassessed"
        )
        overall_assessable = strategic_assessable and tactical_assessable
        calibration_status = (
            "miscalibrated" if not is_calibrated
            else "calibrated" if overall_assessable
            else "unassessed"
        )
        if overall_assessable:
            unassessed_reason = None
        elif not strategic_assessable and not tactical_assessable:
            unassessed_reason = "Neither calibration arm has an eligible bin."
        elif not strategic_assessable:
            unassessed_reason = "Strategic calibration has no eligible bin."
        else:
            unassessed_reason = "Tactical calibration has no eligible bin."

        result["calibration_status"] = calibration_status
        result["assessability"] = {
            "overall": overall_assessable,
            "strategic": strategic_assessable,
            "tactical": tactical_assessable,
            "minimum_samples_per_bin": min_samples_per_bin,
            "reason": unassessed_reason,
        }
        result["strategic_calibration"]["calibration_status"] = strategic_status
        result["tactical_calibration"]["calibration_status"] = tactical_status
        result["legacy_boolean_note"] = (
            "is_calibrated is retained for backward compatibility and can be "
            "vacuously true when bins are skipped; consume calibration_status "
            "and assessability for decisions."
        )

        # Per-channel breakdown (additive — aggregate fields above are unchanged).
        # Allows callers to ask "miscalibrated where?" instead of just "miscalibrated".
        per_channel_metrics = self.compute_tactical_metrics_per_channel()
        if per_channel_metrics:
            per_channel_response = {}
            for channel, bin_metrics in per_channel_metrics.items():
                channel_samples = sum(b.count for b in bin_metrics.values())
                channel_assessable = any(
                    b.count >= min_samples_per_bin for b in bin_metrics.values()
                )
                channel_issues = []
                channel_advisories = []
                max_gap = 0.0
                for bin_key, b in bin_metrics.items():
                    if b.count < min_samples_per_bin:
                        continue
                    # Mirror the top-level gate: overconfidence gates the
                    # per-channel `calibrated` flag; other large errors are advisory
                    # so per-channel and aggregate verdicts tell one consistent story.
                    overconfidence_gap = b.expected_accuracy - b.accuracy
                    if overconfidence_gap > _OVERCONFIDENCE_GATE:
                        channel_issues.append(
                            f"Bin {bin_key}: overconfident (declared {b.expected_accuracy:.2f}, "
                            f"succeeded {b.accuracy:.2f}, gap {overconfidence_gap:.2f})"
                        )
                    elif b.calibration_error > 0.2:
                        channel_advisories.append(
                            f"Bin {bin_key}: large calibration error ({b.calibration_error:.2f}) — advisory"
                        )
                    if b.calibration_error > max_gap:
                        max_gap = b.calibration_error
                per_channel_response[channel] = {
                    "calibrated": len(channel_issues) == 0,
                    "calibration_status": (
                        "miscalibrated" if channel_issues
                        else "calibrated" if channel_assessable
                        else "unassessed"
                    ),
                    "assessable": channel_assessable,
                    "samples": channel_samples,
                    "calibration_gap": max_gap,
                    "issues": channel_issues,
                    "advisories": channel_advisories,
                }
            result["per_channel_calibration"] = per_channel_response

        # Hygiene guard from sequential tracker (signal_source_outcomes).
        # Surfaces bad_rate_pinned_to_zero so Sentinel can raise an anomaly when
        # a previously-non-zero channel collapses back to a high-prior pin.
        try:
            from src.sequential_calibration import sequential_calibration_tracker
            health = sequential_calibration_tracker.compute_per_channel_health()
            if health:
                result["per_channel_health"] = health
        except Exception as e_health:  # pragma: no cover - defensive
            import logging
            logging.getLogger(__name__).debug("per_channel_health unavailable: %s", e_health)

        result["honesty_note"] = (
            "Calibration ground truth comes from objective outcomes (test pass/fail, command exit codes, "
            "lint results, file operations) as the primary signal. Dialectic peer agreement is a secondary "
            "mixed-proxy signal and is not verified task correctness. Human feedback is optional, not required."
        )

        return is_calibrated, result
    
    def update_ground_truth(self, confidence: float, predicted_correct: bool, 
                           actual_correct: bool, complexity_discrepancy: Optional[float] = None):
        """
        Update calibration with ground truth.

        This allows calibration to work properly by updating actual_correct
        after the fact (e.g., from test results, command outcomes, or review).
        
        IMPORTANT: Each call to update_ground_truth represents a NEW prediction.
        If you're updating ground truth for a prediction that was already recorded
        via record_prediction(), you should track that separately. This method
        will always increment count to ensure proper accounting.
        """
        # Find the bin
        bin_key = None
        for bin_min, bin_max in self.bins:
            if bin_min <= confidence < bin_max or (bin_max == 1.0 and confidence == 1.0):
                bin_key = f"{bin_min:.1f}-{bin_max:.1f}"
                break
        
        if bin_key is None:
            bin_key = f"{self.bins[-1][0]:.1f}-{self.bins[-1][1]:.1f}"
        
        stats = self.bin_stats[bin_key]
        
        # Always record this as a new prediction
        # This ensures count tracks all predictions, even if record_prediction wasn't called
        stats['count'] += 1
        stats['confidence_sum'] += confidence
        if predicted_correct:
            stats['predicted_correct'] += 1
        
        # Update actual correctness
        if actual_correct:
            stats['actual_correct'] += 1
        # Note: We don't increment actual_correct if actual_correct=False because
        # we're tracking how many were actually correct, not total ground truth updates
        
        # Ensure actual_correct never exceeds count (safety check)
        if stats['actual_correct'] > stats['count']:
            stats['actual_correct'] = stats['count']
    
    def get_pending_updates(self) -> int:
        """
        Deprecated: historical "pending ground truth" counter.
        
        The original implementation attempted to infer 'pending' from aggregate bin stats,
        but that is not well-defined once `actual_correct` is treated as a weighted
        correctness/trajectory-health signal (float), and it also failed to decrement
        when `actual_correct=False`.
        
        Dynamic calibration does not require a per-prediction pending queue, so this
        is kept for backward compatibility and always returns 0.
        """
        return 0
    
    def update_from_peer_verification(self, confidence: float, predicted_correct: bool, 
                                     peer_agreed: bool, weight: float = 0.7, 
                                     complexity_discrepancy: Optional[float] = None):
        """
        Update calibration from peer verification (dialectic convergence).
        
        Uses peer agreement weighted at 0.7 to account for overconfidence.
        The "elephant in the room": agents show 1.0 confidence but achieve ~0.7 accuracy.
        This weight calibrates for that reality - peer verification is valuable but not perfect.
        
        Complexity discrepancy further adjusts the weight: agents with high complexity-EISV
        divergence get lower weight (they're less reliable at self-assessment).
        
        Args:
            confidence: Original confidence estimate
            predicted_correct: Whether we predicted correct
            peer_agreed: Whether peer agents agreed (converged)
            weight: Weight for peer verification (default 0.7 = calibrates for overconfidence)
            complexity_discrepancy: Optional complexity-EISV discrepancy for calibration weighting
        """
        # Find the bin
        bin_key = None
        for bin_min, bin_max in self.bins:
            if bin_min <= confidence < bin_max or (bin_max == 1.0 and confidence == 1.0):
                bin_key = f"{bin_min:.1f}-{bin_max:.1f}"
                break
        
        if bin_key is None:
            bin_key = f"{self.bins[-1][0]:.1f}-{self.bins[-1][1]:.1f}"
        
        stats = self.bin_stats[bin_key]
        
        # Record prediction
        stats['count'] += 1
        stats['confidence_sum'] += confidence
        if predicted_correct:
            stats['predicted_correct'] += 1
        
        # Apply complexity calibration weight if available
        complexity_weight = self.get_complexity_calibration_weight(complexity_discrepancy)
        effective_weight = weight * complexity_weight
        
        # Update actual correctness with weighted peer agreement
        # Weight accounts for overconfidence: agents show 1.0 confidence but achieve ~0.7 accuracy
        # This is the "elephant in the room" - high confidence doesn't mean perfect correctness
        # Complexity weight further adjusts: agents with high complexity discrepancy get lower weight
        if peer_agreed:
            # Weighted update: peer agreement counts as partial correctness (weight * complexity_weight)
            # This calibrates for the reality that agents are overconfident
            # AND accounts for complexity mis-assessment (lower weight if high discrepancy)
            stats['actual_correct'] += effective_weight
        
        # Record complexity discrepancy if provided
        if complexity_discrepancy is not None:
            self.record_complexity_discrepancy(abs(complexity_discrepancy))
        
        # Ensure actual_correct never exceeds count (safety check)
        if stats['actual_correct'] > stats['count']:
            stats['actual_correct'] = stats['count']
        
        # Save state after update
        self.save_state()
    
    def update_from_peer_disagreement(self, confidence: float, predicted_correct: bool, 
                                      disagreement_severity: float = 0.5):
        """
        Update calibration from peer disagreement (dialectic escalation/failure).
        
        Disagreement indicates the agent was overconfident - their confidence was too high
        for the actual uncertainty in the situation. This lowers the effective calibration
        by treating disagreement as a signal that confidence should have been lower.
        
        Args:
            confidence: Original confidence estimate (which was too high)
            predicted_correct: Whether we predicted correct
            disagreement_severity: How severe the disagreement was (0.0-1.0)
                                  - 0.5 = moderate disagreement (default)
                                  - 1.0 = complete failure to converge
                                  - 0.0 = minor disagreement
        """
        # Find the bin
        bin_key = None
        for bin_min, bin_max in self.bins:
            if bin_min <= confidence < bin_max or (bin_max == 1.0 and confidence == 1.0):
                bin_key = f"{bin_min:.1f}-{bin_max:.1f}"
                break
        
        if bin_key is None:
            bin_key = f"{self.bins[-1][0]:.1f}-{self.bins[-1][1]:.1f}"
        
        stats = self.bin_stats[bin_key]
        
        # Record prediction
        stats['count'] += 1
        stats['confidence_sum'] += confidence
        if predicted_correct:
            stats['predicted_correct'] += 1
        
        # Disagreement means confidence was too high
        # We treat this as "actual correctness was lower than predicted"
        # The severity determines how much we lower the actual_correct count
        # Higher severity = more overconfidence = lower actual correctness
        
        # If agent predicted correct but peers disagreed, that's a mismatch
        # We reduce actual_correct by the disagreement severity
        # This effectively lowers the calibration accuracy for that confidence bin
        
        # For disagreement: if predicted_correct=True but peers disagreed,
        # then actual correctness should be lower (we were overconfident)
        if predicted_correct:
            # Disagreement means we were wrong to be confident
            # Reduce actual_correct by severity (e.g., 0.5 = half credit)
            # This penalizes overconfidence
            stats['actual_correct'] += (1.0 - disagreement_severity)
        else:
            # If we predicted incorrect, disagreement might actually mean we were right
            # But this is less clear - for now, treat as neutral
            # (Could be enhanced to track "disagreement when predicted wrong" separately)
            stats['actual_correct'] += 0.3  # Small credit for being cautious
        
        # Ensure actual_correct never goes negative (safety check)
        if stats['actual_correct'] < 0:
            stats['actual_correct'] = 0
        
        # Ensure actual_correct never exceeds count (safety check)
        if stats['actual_correct'] > stats['count']:
            stats['actual_correct'] = stats['count']
        
        # Save state after update
        self.save_state()
    
    def _snapshot_state(self) -> dict:
        """Build a JSON-serializable snapshot of the current bin structures.

        Must stay synchronous (no awaits) so a snapshot taken inside the PG
        writer task is atomic with respect to other event-loop tasks.
        """
        # Convert defaultdict to regular dict for JSON serialization
        return {
            'bins': {k: dict(v) for k, v in self.bin_stats.items()},
            'complexity_bins': {k: dict(v) for k, v in self.complexity_stats.items()},
            # Tactical calibration (per-decision, no retroactive marking)
            'tactical_bins': {k: dict(v) for k, v in self.tactical_bin_stats.items()} if hasattr(self, 'tactical_bin_stats') else {},
            # Per-channel breakdown (additive — older readers ignore unknown keys)
            'tactical_bins_by_channel': {
                channel: {k: dict(v) for k, v in bins.items()}
                for channel, bins in self.tactical_bin_stats_by_channel.items()
            } if hasattr(self, 'tactical_bin_stats_by_channel') else {},
            'bins_by_agent': {
                agent_id: {k: dict(v) for k, v in bins.items()}
                for agent_id, bins in getattr(self, 'bins_by_agent', {}).items()
            },
            'tactical_bins_by_agent': {
                agent_id: {k: dict(v) for k, v in bins.items()}
                for agent_id, bins in getattr(self, 'tactical_bins_by_agent', {}).items()
            },
        }

    def save_state(self):
        """Save calibration state to file"""
        try:
            self._save_dirty = True
            if self._backend == "postgres":
                if not self._pg_writer_running:
                    async def _drain():
                        try:
                            await self.flush_state_async()
                        except Exception as exc:
                            self._persistence_error = type(exc).__name__
                            print(f"Warning: calibration save failed: {type(exc).__name__}", file=sys.stderr)
                        finally:
                            self._pg_writer_running = False
                    if self._run_async(_drain):
                        self._pg_writer_running = True
            else:
                self._flush_file()

            # Write JSON snapshot as write-through cache.
            # When postgres is the backend, debounce to <=1 write per 10s (JSON is
            # just a cold-start cache). When JSON is the only backend, always write.
            now = time.monotonic()
            if self._backend != "postgres" or now - self._last_json_write >= 10.0:
                try:
                    self.state_file.parent.mkdir(parents=True, exist_ok=True)
                    if self._backend == "postgres":
                        from src.calibration_file_store import state_lock, write_state
                        with state_lock(self.state_file):
                            write_state(self.state_file, self._snapshot_state())
                    self._last_json_write = now
                except Exception as e_json:
                    print(f"Warning: Failed to write calibration JSON snapshot: {e_json}", file=sys.stderr)
        except Exception as e:
            # Don't fail silently, but don't crash either
            self._persistence_error = type(e).__name__
            print(f"Warning: Failed to save calibration state: {e}", file=sys.stderr)
            return False

    def _next_mutation(self):
        if self._pending_mutation is None:
            after = deepcopy(self._snapshot_state())
            self._pending_mutation = {
                "writer_id": self._writer_id,
                "sequence": self._writer_sequence + 1,
                "mutation": make_mutation(self._storage_snapshot, after),
                "expected_version": self._storage_version,
                "after": after,
            }
        return self._pending_mutation

    def _ack_mutation(self, pending, result):
        # Only changes made after this operation was frozen are still pending.
        remaining = make_mutation(pending["after"], self._snapshot_state())
        canonical = projection_state(result["data"])
        if remaining["kind"] != "additive":
            # The acknowledged operation is durable, but this later local
            # replacement did not observe concurrent durable updates.
            self._apply_state_data(canonical)
            self._storage_snapshot = canonical
            self._storage_version = result["version"]
            self._writer_sequence = pending["sequence"]
            self._pending_mutation = None
            self._save_dirty = False
            raise CalibrationVersionConflict("replacement overlapped an in-flight calibration save")
        self._apply_state_data(apply_mutation(canonical, remaining))
        self._storage_snapshot = canonical
        self._storage_version = result["version"]
        self._writer_sequence = pending["sequence"]
        self._pending_mutation = None
        self._save_dirty = bool(remaining["changes"])
        self._persistence_error = None

    def _flush_file(self):
        from src.calibration_file_store import apply_file_mutation, read_state, state_lock

        while self._save_dirty or self._pending_mutation is not None:
            pending = self._next_mutation()
            try:
                result = apply_file_mutation(
                    self.state_file, **{k: v for k, v in pending.items() if k != "after"},
                )
            except CalibrationVersionConflict:
                with state_lock(self.state_file):
                    current = read_state(self.state_file)
                self._apply_state_data(projection_state(current))
                self._storage_snapshot = self._snapshot_state()
                self._storage_version = current.get("_version", 0)
                self._pending_mutation = None
                self._save_dirty = False
                self._writer_id = str(uuid4())
                self._writer_sequence = 0
                raise
            self._ack_mutation(pending, result)

    async def flush_state_async(self):
        """Await the same single-flight, receipted writer used by ordinary saves."""
        if self._backend != "postgres":
            self._flush_file()
            return
        from src.db import get_db

        async with self._storage_lock:
            db = get_db()
            await self._flush_pg_unlocked(db)

    async def _flush_pg_unlocked(self, db):
        while self._save_dirty or self._pending_mutation is not None:
            pending = self._next_mutation()
            try:
                result = await db.apply_calibration_mutation(
                    **{k: v for k, v in pending.items() if k != "after"},
                )
            except CalibrationVersionConflict:
                # Reject the entire stale local edit; an explicit reset or
                # backfill must be retried from current durable state.
                current = await db.get_calibration()
                self._apply_state_data(projection_state(current))
                self._storage_snapshot = self._snapshot_state()
                self._storage_version = current.get("_version")
                self._pending_mutation = None
                self._save_dirty = False
                self._writer_id = str(uuid4())
                self._writer_sequence = 0
                raise
            self._ack_mutation(pending, result)
    
    def _apply_state_data(self, state_data: dict):
        """Apply loaded state data to bin structures.

        Shared by both sync load_state() and async load_state_async().
        """
        # Read caches must never share mutable counters with the acknowledged
        # baseline used to calculate a writer's next frozen mutation.
        state_data = deepcopy(state_data)
        # Restore bin_stats (STRATEGIC calibration)
        self.bin_stats = defaultdict(lambda: {
            'count': 0,
            'predicted_correct': 0,
            'actual_correct': 0,
            'confidence_sum': 0.0
        })

        for bin_key, stats in state_data.get('bins', {}).items():
            self.bin_stats[bin_key] = stats

        # Restore complexity_stats (backward compatible - may not exist in old state files)
        self.complexity_stats = defaultdict(lambda: {
            'count': 0,
            'discrepancy_sum': 0.0,
            'reported_sum': 0.0,
            'derived_sum': 0.0,
            'high_discrepancy_count': 0
        })

        for bin_key, stats in state_data.get('complexity_bins', {}).items():
            self.complexity_stats[bin_key] = stats

        # Restore tactical_bin_stats (NEW - may not exist in old state files)
        self.tactical_bin_stats = defaultdict(lambda: {
            'count': 0,
            'predicted_correct': 0,
            'actual_correct': 0,
            'confidence_sum': 0.0
        })

        for bin_key, stats in state_data.get('tactical_bins', {}).items():
            self.tactical_bin_stats[bin_key] = stats

        # Per-channel tactical bin stats (may be absent in older state files).
        self.tactical_bin_stats_by_channel = defaultdict(lambda: defaultdict(lambda: {
            'count': 0,
            'predicted_correct': 0,
            'actual_correct': 0,
            'confidence_sum': 0.0,
        }))
        for channel, channel_bins in state_data.get('tactical_bins_by_channel', {}).items():
            for bin_key, stats in channel_bins.items():
                self.tactical_bin_stats_by_channel[channel][bin_key] = stats

        for attribute in ('bins_by_agent', 'tactical_bins_by_agent'):
            setattr(self, attribute, {
                agent_id: {key: dict(stats) for key, stats in bins.items()}
                for agent_id, bins in state_data.get(attribute, {}).items()
            })

    def load_state(self):
        """Load calibration state from JSON file (sync, used at __init__ time).

        Note: _run_async is fire-and-forget so DB loads always return None here.
        The JSON snapshot (written by save_state) serves as the sync-readable cache.
        After the event loop is running, call load_state_async() to load from DB.
        """
        try:
            # Load from JSON snapshot (the sync-readable write-through cache)
            if not self.state_file.exists():
                self._loaded_json_version = 0
                self.reset()
                return
            with open(self.state_file, 'r') as f:
                state_data = json.load(f)

            self._apply_state_data(state_data)
            self._loaded_json_version = state_data.get("_version", 0)
        except Exception as e:
            # If loading fails, reset to empty state
            print(f"Warning: Failed to load calibration state: {e}, resetting", file=sys.stderr)
            self.reset()

    async def load_state_async(self) -> bool:
        """Load calibration state from PostgreSQL (call after event loop is running).

        Falls back to sync JSON load if DB is unavailable.

        Returns True only if canonical DB state was actually applied, False if
        this fell back to the JSON snapshot. Callers may ignore it, but a caller
        that REPORTS the source must use this rather than reading
        ``_backend`` -- that attribute is a config value read once from
        UNITARES_CALIBRATION_BACKEND and never mutated, so it says which backend
        was requested, never which one answered. Empty state falls back to JSON;
        a scoped-only or tactical-only blob is valid canonical state too.
        """
        if self._backend == "postgres":
            try:
                from src.db import get_db
                async with self._storage_lock:
                    db = get_db()
                    await self._flush_pg_unlocked(db)
                    before = self._snapshot_state()
                    result = await db.get_calibration()
                    if result and isinstance(result, dict):
                        state_data = projection_state(result)
                        if any(state_data.values()):
                            remaining = make_mutation(before, self._snapshot_state())
                            if remaining["kind"] != "additive":
                                raise CalibrationVersionConflict("replacement overlapped calibration reload")
                            self._apply_state_data(apply_mutation(state_data, remaining))
                            self._storage_snapshot = state_data
                            self._storage_version = result.get("_version")
                            self._save_dirty = bool(remaining["changes"])
                            return True
            except CalibrationVersionConflict:
                raise
            except Exception as e:
                print(f"Warning: async calibration load failed: {e}", file=sys.stderr)
        # The constructor already loaded the JSON cache. A failed reload must
        # not discard local observations or an ambiguously acknowledged write.
        if not self._save_dirty and self._pending_mutation is None:
            self.load_state()
            self._storage_snapshot = self._snapshot_state()
            if self._backend == "json":
                self._storage_version = self._loaded_json_version
        return False

    def compute_correction_factors(self, min_samples: int = 5) -> Dict[str, float]:
        """
        Compute correction factors for each confidence bin based on historical accuracy.

        AUTO-CALIBRATION: If agents report 90% confidence but are only 70% accurate,
        the correction factor is 0.70/0.90 = 0.78. Multiply reported confidence by
        this factor to get calibrated confidence.

        Args:
            min_samples: Minimum samples in a bin to compute correction (default 5)

        Returns:
            Dict mapping bin_key to correction factor (1.0 = well-calibrated)
        """
        corrections = {}

        # Use tactical metrics (per-decision accuracy) for correction
        for bin_key, stats in self.tactical_bin_stats.items():
            if stats['count'] < min_samples:
                continue

            # Parse bin range for midpoint
            bin_min, bin_max = map(float, bin_key.split('-'))
            expected_accuracy = stats['confidence_sum'] / stats['count']  # Average confidence in bin
            actual_accuracy = stats['actual_correct'] / stats['count']

            if expected_accuracy > 0.01:  # Avoid division by near-zero
                # Correction factor: actual/expected
                # If expected 0.9 but actual 0.7, factor = 0.78
                # If expected 0.5 but actual 0.6, factor = 1.2 (underconfident)
                factor = actual_accuracy / expected_accuracy
                # Asymmetric clip. The downside floor (0.5) guards against a
                # single noisy low-accuracy sample cratering confidence. The
                # upside is widened to 4.0 (was 1.5) so severe lower-bin
                # underconfidence is reported honestly instead of silently
                # capped — a 0.0-0.5 bin running near 1.0 accuracy has a true
                # factor ~4x, which the old 1.5 cap hid. The production path
                # (apply_confidence_correction) additionally bounds the applied
                # output by the bin's measured accuracy.
                factor = max(0.5, min(4.0, factor))
                corrections[bin_key] = factor

        return corrections

    def characterize_failure_modes(self, min_samples: int = 5) -> Dict[str, Any]:
        """Characterize calibration failure modes from current bin data.

        Returns structured failure characterization: ECE, curve inversion,
        per-bin diagnosis, and verdict quality implications.
        """
        strategic = self.compute_calibration_metrics()
        tactical = self.compute_tactical_metrics()

        result: Dict[str, Any] = {
            "strategic": self._characterize_dimension(strategic, min_samples),
            "tactical": self._characterize_dimension(tactical, min_samples),
        }

        # The verdict-quality warning prefers the TACTICAL channel — real
        # exogenous outcomes (tests, commands, lint). The STRATEGIC channel's
        # truth signal (trajectory_health) is a saturated proxy: near-constant
        # across confidence levels, so its "inversion" is jitter, not evidence
        # that confident verdicts are untrustworthy. Drive the warning off real
        # outcomes; fall back to a clearly-labeled proxy note only when there is
        # no tactical data.
        source = None
        proxy = False
        if result["tactical"].get("status") == "analyzed":
            source = result["tactical"]
        elif result["strategic"].get("status") == "analyzed":
            source = result["strategic"]
            proxy = True

        warning = None
        if source is not None:
            label = (" (strategic trajectory_health proxy — a saturated channel, "
                     "not a real-outcome signal)") if proxy else ""
            worst = source.get("worst_bin")
            if source.get("curve_inverted"):
                warning = (
                    "INVERTED calibration curve: agents with HIGH confidence have "
                    "WORSE outcomes. High-confidence 'proceed' verdicts may be the "
                    f"LEAST trustworthy.{label}"
                )
            elif worst and worst.get("calibration_error", 0) > 0.3:
                warning = (
                    f"Severe miscalibration in bin {worst.get('bin')}: "
                    f"calibration error {worst['calibration_error']:.2f}. "
                    f"Verdicts in this confidence range should be treated with caution.{label}"
                )

        result["verdict_quality_warning"] = warning

        return result

    def _characterize_dimension(
        self, bins: Dict[str, CalibrationBin], min_samples: int
    ) -> Dict[str, Any]:
        """Characterize a single calibration dimension (strategic or tactical)."""
        if not bins:
            return {"status": "no_data", "bins_analyzed": 0}

        valid = {k: v for k, v in bins.items() if v.count >= min_samples}
        if not valid:
            return {"status": "insufficient_samples", "bins_analyzed": 0}

        total_count = sum(v.count for v in valid.values())
        ece = sum(v.calibration_error * v.count for v in valid.values()) / total_count

        sorted_bins = sorted(valid.items(), key=lambda x: x[1].expected_accuracy)
        curve_inverted = False
        if len(sorted_bins) >= 2:
            low_conf_acc = sorted_bins[0][1].accuracy
            high_conf_acc = sorted_bins[-1][1].accuracy
            # Require a material margin — a near-ceiling jitter on a saturated
            # channel is noise, not a real inversion.
            curve_inverted = (low_conf_acc - high_conf_acc) > _CURVE_INVERSION_MARGIN

        worst = max(valid.items(), key=lambda x: x[1].calibration_error)

        bin_characterizations = {}
        for k, v in sorted(valid.items()):
            overconfident = v.expected_accuracy > v.accuracy + 0.1
            underconfident = v.accuracy > v.expected_accuracy + 0.1
            bin_characterizations[k] = {
                "count": v.count,
                "expected": round(v.expected_accuracy, 3),
                "actual": round(v.accuracy, 3),
                "calibration_error": round(v.calibration_error, 3),
                "diagnosis": (
                    "overconfident" if overconfident
                    else "underconfident" if underconfident
                    else "well_calibrated"
                ),
            }

        return {
            "status": "analyzed",
            "bins_analyzed": len(valid),
            "total_samples": total_count,
            "ece": round(ece, 4),
            "curve_inverted": curve_inverted,
            "worst_bin": {
                "bin": worst[0],
                "calibration_error": round(worst[1].calibration_error, 3),
                "expected": round(worst[1].expected_accuracy, 3),
                "actual": round(worst[1].accuracy, 3),
            },
            "bins": bin_characterizations,
        }

    def _tactical_signal_age_days(self) -> Optional[float]:
        """Days since the last tactical signal landed in the e-process tracker.

        Returned as a positive float; None if the tracker is unavailable or
        has no recorded signal yet. The sequential tracker shares its write
        path with `record_tactical_decision` (both fire from outcome_event
        on test_passed/test_failed), so its `last_updated` is a faithful
        proxy for "is the tactical bin pipeline alive."
        """
        try:
            from src.sequential_calibration import get_sequential_calibration_tracker
            from datetime import datetime, timezone
            metrics = get_sequential_calibration_tracker().compute_metrics()
            last_updated = metrics.get("last_updated")
            if not last_updated:
                return None
            if isinstance(last_updated, str):
                last_dt = datetime.fromisoformat(last_updated.replace("Z", "+00:00"))
            else:
                last_dt = last_updated
            if last_dt.tzinfo is None:
                last_dt = last_dt.replace(tzinfo=timezone.utc)
            return max(0.0, (datetime.now(timezone.utc) - last_dt).total_seconds() / 86400.0)
        except Exception:
            return None

    def apply_confidence_correction(self, reported_confidence: float,
                                    min_samples: int = 5,
                                    max_staleness_days: float = 7.0) -> Tuple[float, Optional[str]]:
        """
        Apply calibration correction to a reported confidence value.

        AUTO-CALIBRATION LOOP: This closes the learning loop by automatically
        adjusting confidence based on historical accuracy.

        Honest absence: when the tactical signal pipeline is starved (no
        outcome_event for `max_staleness_days`), bins are frozen in time and
        scaling against them is worse than not correcting at all — they
        carry survivorship bias from whichever sample arrived last. Return
        identity with a `calibration_skipped` reason so callers can surface
        the absence instead of silently using stale bins.

        Args:
            reported_confidence: The confidence value reported by the agent [0, 1]
            min_samples: Minimum samples needed to apply correction
            max_staleness_days: If the tactical signal hasn't refreshed in
                this many days, return identity. Default 7.

        Returns:
            Tuple of (corrected_confidence, correction_info)
            - corrected_confidence: Calibrated confidence value [0, 1]
            - correction_info: String describing correction applied or skipped,
              or None when the call is a quiet no-op
        """
        # Clamp input to valid range
        reported_confidence = max(0.0, min(1.0, reported_confidence))

        # Honest absence on stale signal — see docstring.
        age_days = self._tactical_signal_age_days()
        if age_days is not None and age_days > max_staleness_days:
            return reported_confidence, (
                f"calibration_skipped: tactical signal stale "
                f"{age_days:.1f}d (>{max_staleness_days}d threshold)"
            )

        # Find the bin for this confidence
        bin_key = None
        for bin_min, bin_max in self.bins:
            if bin_min <= reported_confidence < bin_max or (bin_max == 1.0 and reported_confidence == 1.0):
                bin_key = f"{bin_min:.1f}-{bin_max:.1f}"
                break

        if bin_key is None:
            return reported_confidence, None

        # Check if we have enough samples for this bin
        stats = self.tactical_bin_stats.get(bin_key)
        if not stats or stats['count'] < min_samples:
            return reported_confidence, None

        # Compute correction
        expected_accuracy = stats['confidence_sum'] / stats['count']
        actual_accuracy = stats['actual_correct'] / stats['count']

        if expected_accuracy < 0.01:
            return reported_confidence, None

        factor = actual_accuracy / expected_accuracy

        if factor >= 1.0:
            # Underconfident bin: the agent reports LESS confidence than the
            # bin's measured accuracy warrants. The previous symmetric clip
            # (factor capped at 1.5) mathematically blocked this correction — a
            # 0.0-0.5 bin running near 1.0 accuracy needs a ~4x lift but was
            # held to 1.5x, so the severe lower-bin underconfidence the
            # calibration audit flagged (bins 0.0-0.5 / 0.5-0.7 / 0.7-0.8) was
            # never actually corrected. Allow the full upward factor, bounded by
            # the bin's *measured* accuracy: actual_accuracy is the evidence
            # ceiling — never claim more confidence than the bin has achieved.
            corrected = min(reported_confidence * factor, actual_accuracy)
        else:
            # Overconfident bin: keep the historical floor so a single noisy
            # low-accuracy sample can't crater confidence. Regime unchanged.
            factor = max(0.5, factor)
            corrected = reported_confidence * factor

        corrected = max(0.0, min(1.0, corrected))  # Clamp to [0, 1]

        # Report when the *realized* correction is significant (> 5% absolute).
        # Keyed on the applied delta rather than the raw factor, because the
        # evidence ceiling can bound the correction below `factor`.
        if abs(corrected - reported_confidence) > 0.05:
            info = (
                f"calibration_adjusted: {reported_confidence:.2f} → {corrected:.2f} "
                f"(factor={factor:.2f}, actual={actual_accuracy:.2f}, n={stats['count']})"
            )
            return corrected, info

        return corrected, None


# Global calibration checker instance (lazy initialization to avoid blocking at import time)
_calibration_checker_instance = None

def get_calibration_checker() -> CalibrationChecker:
    """Get or create calibration checker instance (lazy initialization)"""
    global _calibration_checker_instance
    if _calibration_checker_instance is None:
        _calibration_checker_instance = CalibrationChecker()
    return _calibration_checker_instance

# Create a module-level proxy object that acts like the old calibration_checker
# This defers initialization until first use, preventing blocking at import time
class _CalibrationCheckerProxy:
    """Proxy for calibration_checker that provides lazy access"""
    def __getattr__(self, name):
        return getattr(get_calibration_checker(), name)
    
    def __call__(self, *args, **kwargs):
        # If someone tries to call calibration_checker() directly
        return get_calibration_checker()

calibration_checker = _CalibrationCheckerProxy()
