"""Calibration recording for governance monitor.

Retrospective trajectory validation + strategic/tactical calibration.
"""

import math
import time as _time
from typing import Any, Dict, Optional

from src.calibration import calibration_checker
from src.logging_utils import get_logger

logger = get_logger(__name__)


def run_calibration_recording(
    monitor,
    confidence: Optional[float],
    decision: Dict,
    drift_vector,
    *,
    checkpoint_id: Optional[str] = None,
) -> Optional[Dict]:
    """Retrospective trajectory validation + strategic/tactical calibration.

    Compares previous verdict to current drift norm to assess whether the
    intervention improved the trajectory. Records a trajectory-based tactical
    calibration signal only; the tool-usage feeder was removed (#1321).

    Mutates monitor._prev_verdict_action, monitor._prev_drift_norm,
    monitor._prev_confidence, monitor._prev_checkin_time.

    confidence is the agent report, or None when omitted. Server-derived
    estimates must not be registered or graded as agent predictions.

    Returns trajectory_validation dict or None.
    """
    current_norm = drift_vector.norm if monitor._last_drift_vector else 0.0
    trajectory_validation = None

    now_mono = _time.monotonic()
    elapsed_since_prev = (now_mono - monitor._prev_checkin_time) if monitor._prev_checkin_time else float('inf')

    # Only record trajectory-based calibration when enough time has elapsed
    # (>10s) to prevent rapid-fire calibration pollution from burst check-ins
    if (monitor._prev_verdict_action is not None
            and monitor._prev_drift_norm is not None
            and elapsed_since_prev > 10.0):
        # `improvement` is the trajectory-quality quantity: positive = drift
        # dropped since the previous check-in (the intervention helped).
        improvement = monitor._prev_drift_norm - current_norm
        # `norm_delta` is the plain delta exposed in the payload and must follow
        # the math convention current - prev (positive = norm rose). Keeping the
        # two distinct prevents the field name from contradicting its sign (F3).
        norm_delta = current_norm - monitor._prev_drift_norm

        # Convert improvement to [0, 1] quality signal via sigmoid
        trajectory_quality = 1.0 / (1.0 + math.exp(-improvement * 10.0))

        if (not getattr(monitor, "_simulation_active", False)
                and monitor._prev_confidence is not None
                and monitor._prev_verdict_action in ('proceed', 'pause')
                and abs(improvement) > 0.03):
            # Self-relative signal (drift-norm improvement, not an outcome
            # grade) — route to its own channel and keep it OUT of the
            # aggregate tactical bins, which are reserved for hard-exogenous
            # outcome-graded rows (#1321 semantics unification). Mixing a
            # trajectory-quality heuristic into the same bins as test/task
            # pass-fail re-creates the category error the removed tool-success
            # feeder had, in miniature.
            tactical_kwargs = {
                "confidence": monitor._prev_confidence,
                "decision": monitor._prev_verdict_action,
                "immediate_outcome": (trajectory_quality > 0.5),
                "signal_source": "trajectory",
                "include_in_aggregate": False,
            }
            if getattr(monitor, "_staged_update", False) is True:
                monitor._pending_tactical_calibration = tactical_kwargs
            else:
                calibration_checker.record_tactical_decision(**tactical_kwargs)

        trajectory_validation = {
            'quality': trajectory_quality,
            'prev_verdict': monitor._prev_verdict_action,
            'prev_norm': monitor._prev_drift_norm,
            'current_norm': current_norm,
            'norm_delta': norm_delta,
            'improvement': improvement,
        }

    # Store current verdict for next check-in's validation
    monitor._prev_verdict_action = decision['action']
    monitor._prev_drift_norm = current_norm
    monitor._prev_confidence = confidence
    monitor._prev_checkin_time = now_mono

    # Only an explicit report creates a prediction. Clear the response pointer
    # on omission without invalidating earlier predictions awaiting outcomes.
    monitor._last_prediction_id = None
    if confidence is not None:
        kwargs: Dict[str, Any] = {"decision_action": decision.get("action")}
        if checkpoint_id is not None:
            kwargs["checkpoint_id"] = checkpoint_id
        try:
            monitor.register_tactical_prediction(confidence, **kwargs)
        except TypeError:
            monitor.register_tactical_prediction(
                confidence, decision_action=decision.get("action")
            )

    # The former tool-usage feeder is deliberately gone (#1321). It graded
    # reported confidence against the agent's MCP tool-invocation success rate
    # over the last hour — a ~0.998 near-constant that measures infrastructure
    # reliability, not task outcomes. Firing on every check-in, it supplied
    # ~96% of the strategic/tactical bin mass, manufactured the fleet-wide
    # −0.29 "underconfidence" artifact, and (via the inverted low-confidence
    # scoring it used) taught the corrector to halve honest 0.5–0.7 reports.
    # Calibration ground truth must come from outcome-graded events
    # (evidence_weight-gated in outcome_events.py) — never from tool-call
    # plumbing succeeding.

    return trajectory_validation
