"""Backlog-compression characterization test for §7.1 delivery-time assessment.

Measures EISV ODE/EMA trajectory divergence when check-ins queued during a
database stall are delivered as a rapid backlog burst at delivery time
(§7.1 default: assess at delivery, record ``received_at``, mark ``late=True``,
no unapproved EISV ODE changes) vs. steady real-time cadence.

Produces quantitative data for the operator's §7.1 revisit trigger on whether
backlog compression warrants introducing ``received_at``-based ``dt`` integration.
"""

from __future__ import annotations

from datetime import datetime, timedelta
import random
from unittest.mock import patch

import numpy as np
import pytest

from config.governance_config import config
from src.governance_monitor import UNITARESMonitor


class _FakeClock:
    def __init__(self, start: datetime) -> None:
        self.current = start

    def now(self) -> datetime:
        return self.current


def _run_sequence(
    timestamps: list[datetime],
    *,
    complexities: list[float],
    confidences: list[float],
    seed: int = 42,
) -> list[dict]:
    random.seed(seed)
    np.random.seed(seed)
    clock = _FakeClock(timestamps[0])
    results: list[dict] = []

    class _PatchedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.now()

    with patch("src.governance_monitor.datetime", _PatchedDatetime):
        monitor = UNITARESMonitor("backlog-char-agent", load_state=False)
        monitor.last_update = timestamps[0]
        for ts, comp, conf in zip(timestamps, complexities, confidences):
            clock.current = ts
            out = monitor.process_update(
                {
                    "response_text": f"checkpoint at {ts.isoformat()}",
                    "complexity": comp,
                    "ethical_drift": [0.02, 0.01, 0.0],
                },
                confidence=conf,
                task_type="convergent",
            )
            metrics = out.get("metrics", {})
            decision = out.get("decision", {})
            results.append(
                {
                    "E": float(metrics.get("E", monitor.state.E)),
                    "I": float(metrics.get("I", monitor.state.I)),
                    "S": float(metrics.get("S", monitor.state.S)),
                    "V": float(metrics.get("V", monitor.state.V)),
                    "ode_E": float(monitor.state.E),
                    "ode_I": float(monitor.state.I),
                    "ode_S": float(monitor.state.S),
                    "ode_V": float(monitor.state.V),
                    "ode_time": float(monitor.state.time),
                    "coherence": float(metrics.get("coherence", monitor.state.coherence)),
                    "risk_score": float(metrics.get("risk_score", 0.0)),
                    "action": decision.get("action"),
                }
            )
    return results


@pytest.mark.parametrize(
    ("stall_seconds", "burst_spacing_s", "count"),
    [
        # Short stall below DT_EXPECTED_INTERVAL (15 s): minimal dt compression.
        (10.0, 0.05, 10),
        # Realistic Stage 2 drill stall: 20 s outage, 10 queued check-ins drained in 0.5 s.
        (20.0, 0.05, 10),
        # Severe outage: 9 min stall (exceeds DT_MAX clamping), 10 check-ins drained in 0.5 s.
        (540.0, 0.05, 10),
    ],
)
def test_backlog_compression_ode_trajectory_characterization(
    stall_seconds: float,
    burst_spacing_s: float,
    count: int,
):
    """Quantify steady-cadence vs. delivery-time burst ODE/EMA state divergence."""
    t0 = datetime(2027, 1, 2, 14, 0, 0)
    cadence_s = stall_seconds / max(count - 1, 1)

    steady_times = [t0 + timedelta(seconds=i * cadence_s) for i in range(count)]
    # Burst: item 0 arrives at t0; items 1..N-1 are delivered at t0 + stall_seconds
    # spaced by burst_spacing_s as BEAM drains the per-agent queue in FIFO order.
    burst_times = [t0] + [
        t0 + timedelta(seconds=stall_seconds + (i - 1) * burst_spacing_s)
        for i in range(1, count)
    ]

    complexities = [0.35 + 0.03 * (i % 4) for i in range(count)]
    confidences = [0.78 for _ in range(count)]

    steady = _run_sequence(steady_times, complexities=complexities, confidences=confidences)
    burst = _run_sequence(burst_times, complexities=complexities, confidences=confidences)

    # Compute end-of-burst and peak per-step divergence across both reported metrics
    # (which transition to behavioral EMA) and raw ODE integrator state (`ode_*`).
    final_s, final_b = steady[-1], burst[-1]
    deltas = {
        dim: abs(final_b[dim] - final_s[dim])
        for dim in ("E", "I", "S", "V", "ode_E", "ode_I", "ode_S", "ode_V", "coherence", "risk_score")
    }
    max_step_deltas = {
        dim: max(abs(b[dim] - s[dim]) for s, b in zip(steady, burst))
        for dim in ("E", "I", "S", "V", "ode_E", "ode_I", "ode_S", "ode_V", "coherence", "risk_score")
    }

    # Verify structural invariants:
    # 1. Step 0 matches within micro-noise tolerance (both start at t0).
    assert steady[0]["action"] == burst[0]["action"]
    for dim in ("E", "I", "S", "V", "ode_E", "ode_I", "ode_S", "ode_V", "coherence"):
        assert abs(burst[0][dim] - steady[0][dim]) < 0.005
    assert abs(burst[0]["risk_score"] - steady[0]["risk_score"]) < 0.02
    # 2. All EISV state variables remain finite and within valid physical bounds.
    for row in burst:
        assert 0.0 <= row["E"] <= 1.0
        assert 0.0 <= row["I"] <= 1.0
        assert 0.0 <= row["S"] <= 1.0
        assert -2.0 <= row["V"] <= 2.0
        assert 0.0 <= row["ode_E"] <= 1.0
        assert 0.0 <= row["ode_I"] <= 1.0
        assert 0.0 <= row["ode_S"] <= 1.0
        assert -2.0 <= row["ode_V"] <= 2.0
        assert 0.0 <= row["coherence"] <= 1.0
        assert 0.0 <= row["risk_score"] <= 1.0
    # 3. For a benign convergent sequence, delivery-time compression does not induce
    #    spurious pause verdicts.
    assert [r["action"] for r in burst] == [r["action"] for r in steady]
    # 4. Record exact measured divergence for operator §7.1 revisit documentation:
    if stall_seconds <= config.DT_EXPECTED_INTERVAL:
        assert max_step_deltas["ode_E"] < 0.05
        assert max_step_deltas["ode_I"] < 0.05
        assert max_step_deltas["ode_S"] < 0.05
        assert max_step_deltas["risk_score"] < 0.05
    elif stall_seconds <= 60.0:
        assert max_step_deltas["ode_E"] < 0.08
        assert max_step_deltas["ode_I"] < 0.05
        assert max_step_deltas["ode_S"] < 0.08
        assert max_step_deltas["risk_score"] < 0.05
    else:
        # Anti-false-pass: confirm patched clock actually drove DT_MAX clamping
        # (burst integrates less total ODE time than steady cadence) and non-zero ODE delta.
        assert final_b["ode_time"] < final_s["ode_time"]
        assert max_step_deltas["ode_E"] > 0.005
        assert max_step_deltas["ode_S"] > 0.005
        # Even across a 9-minute stall + rapid 10-item burst, state remains bounded.
        assert max_step_deltas["ode_E"] < 0.35
        assert max_step_deltas["ode_I"] < 0.35
        assert max_step_deltas["ode_S"] < 0.35
        assert deltas["risk_score"] < 0.25
