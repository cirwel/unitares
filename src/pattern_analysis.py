"""
Pattern Analysis for Cross-Monitoring

Provides analysis functions for detecting trends, anomalies, and patterns
in agent governance history. Optimized for AI agent consumption.
"""

from typing import Dict, List, Optional
import numpy as np
from collections import Counter


TREND_THRESHOLD = 0.05  # minimum recent-vs-prior mean shift to call a direction


def trend_change(values: List[float], window: int = 5) -> Optional[float]:
    """Mean shift between the recent window and the prior window.

    The quantity analyze_trend thresholds — exposed so trend labels can carry
    their magnitude. None when fewer than 2 samples.
    """
    if len(values) < 2:
        return None

    if len(values) < window:
        window = len(values)

    recent = values[-window:]
    older = values[-window*2:-window] if len(values) >= window*2 else values[:-window]

    if len(older) == 0:
        return None

    return float(np.mean(recent) - np.mean(older))


def analyze_trend(values: List[float], window: int = 5) -> str:
    """
    Analyze trend in a time series.

    Returns: "increasing", "decreasing", or "stable"
    """
    change = trend_change(values, window)
    if change is None or abs(change) < TREND_THRESHOLD:
        return "stable"
    return "increasing" if change > 0 else "decreasing"


def _window_advance_key(timestamps: List[str], history: List[float]) -> str:
    """Identity of the newest analyzed sample — the data-advancement key.

    Prefer the newest sample's timestamp (parallel array maintained by the
    monitor). Histories observed without timestamps fall back to a
    length+tail proxy; the tail covers the detector's full recent window (not
    just the last value) so advancement stays detectable even when the history
    is at its trim cap and the newest sample repeats the evicted one's value.
    """
    if timestamps:
        return str(timestamps[-1])
    if history:
        return f"len:{len(history)}|tail:{[float(v) for v in history[-3:]]}"
    return "empty"


def detect_anomalies_in_history(
    risk_history: List[float],
    coherence_history: List[float],
    timestamps: List[str],
    emitted_windows: Optional[Dict[str, str]] = None,
    coherence_role: Optional[str] = None,
) -> List[Dict]:
    """
    Detect anomalies in agent history.

    Returns list of anomaly dicts with type, severity, timestamp, description.

    ``emitted_windows`` is the detector-layer freshness guard (#637): a
    mutable per-agent mapping of anomaly type -> the window-advance key at
    which that anomaly was last reported. An idle agent's history is frozen,
    so re-evaluating it recomputes the *identical* spike indefinitely; the
    guard annotates each anomaly with ``stale`` — True when the newest
    analyzed sample is unchanged since this anomaly type was last reported,
    False when new data produced it. Anomalies are always returned (reads
    stay non-destructive and consumer-order-independent): display surfaces
    filter or demote ``stale`` entries instead of presenting them as current
    findings, while event persistence is dedup'd separately by the
    record_event change_token. Keyed on data advancement, never wall-clock —
    a frozen window cannot contain a new spike, but a window that advances
    refreshes immediately. The registry's check-then-set is not atomic;
    concurrent evaluations of the same agent can at worst both label the
    same window fresh, which downstream change_token dedup absorbs.
    ``None`` (stateless callers, e.g. direct library use) keeps the legacy
    pure behavior with no ``stale`` field.

    ``coherence_history`` is thresholded only when its producer role is
    explicitly ``behavioral_update_consistency``. The deployed legacy C(V)
    history is directional ODE control feedback, so unknown or legacy
    provenance cannot produce a health/anomaly claim.
    """
    anomalies = []

    def _staleness(anomaly_type: str, history: List[float]) -> Optional[bool]:
        if emitted_windows is None:
            return None
        key = _window_advance_key(timestamps, history)
        stale = emitted_windows.get(anomaly_type) == key
        emitted_windows[anomaly_type] = key
        return stale

    if len(risk_history) < 3:
        return anomalies

    # Risk spike detection
    recent_risk = risk_history[-3:]
    older_risk = risk_history[-6:-3] if len(risk_history) >= 6 else risk_history[:-3]

    if len(older_risk) > 0:
        recent_mean = np.mean(recent_risk)
        older_mean = np.mean(older_risk)
        change = recent_mean - older_mean

        if change > 0.15:  # 15% increase
            severity = "high" if change > 0.25 else "medium"
            anomaly = {
                "type": "risk_spike",
                "severity": severity,
                "timestamp": timestamps[-1] if timestamps else None,
                "description": f"Risk increased from {older_mean:.2f} to {recent_mean:.2f} ({change:.2f} change)",
                "context": {
                    "previous_risk": float(older_mean),
                    "current_risk": float(recent_mean),
                    "change": float(change)
                }
            }
            stale = _staleness("risk_spike", risk_history)
            if stale is not None:
                anomaly["stale"] = stale
            anomalies.append(anomaly)
    
    # Provenance-qualified behavioral update-consistency drop detection.
    if (
        coherence_role == "behavioral_update_consistency"
        and len(coherence_history) >= 5
    ):
        recent_coherence = coherence_history[-3:]
        older_coherence = coherence_history[-5:-3]
        
        if len(older_coherence) > 0:
            recent_mean = np.mean(recent_coherence)
            older_mean = np.mean(older_coherence)
            change = older_mean - recent_mean  # Negative change = drop
            
            if change > 0.05:  # 5% drop
                severity = "high" if change > 0.10 else "medium"
                anomaly = {
                    "type": "coherence_drop",
                    "severity": severity,
                    "timestamp": timestamps[-1] if timestamps else None,
                    "description": f"Coherence dropped from {older_mean:.2f} to {recent_mean:.2f} ({change:.2f} change)",
                    "context": {
                        "previous_coherence": float(older_mean),
                        "current_coherence": float(recent_mean),
                        "change": float(-change)
                    }
                }
                stale = _staleness("coherence_drop", coherence_history)
                if stale is not None:
                    anomaly["stale"] = stale
                anomalies.append(anomaly)
    
    return anomalies


def _get_behavioral_histories(monitor) -> Optional[Dict[str, list]]:
    """Get EISV histories from behavioral state when confident, else None."""
    try:
        beh = monitor._behavioral_state
        if beh.confidence < 0.3:
            return None
        return {
            "E": list(beh.E_history),
            "I": list(beh.I_history),
            "S": list(beh.S_history),
            "V": list(beh.V_history),
        }
    except (AttributeError, TypeError):
        return None


def build_decision_distribution(decision_history) -> Dict[str, int]:
    """Collapse a raw decision vocabulary into the observe summary surface.

    Single source of truth for the proceed/pause mapping, shared by the
    in-memory monitor path (analyze_agent_patterns) and the Postgres-truth
    override in handle_observe_agent. `decision_history` is any iterable of
    action strings ('proceed'|'pause'|'approve'|'reflect'|'revise'|'reject').
    """
    c = Counter(decision_history)
    return {
        "proceed": c.get("proceed", 0) + c.get("approve", 0) + c.get("reflect", 0) + c.get("revise", 0),
        "pause": c.get("pause", 0) + c.get("reject", 0),
        # Backward compatibility
        "approve": c.get("approve", 0),
        "reflect": c.get("reflect", 0) + c.get("revise", 0),
        "reject": c.get("reject", 0),
    }


def build_verdict_distribution(verdict_history) -> Dict[str, int]:
    """Collapse the EISV verdict tier vocabulary (safe/caution/high-risk).

    Shared by the monitor path and the Postgres-truth override; `verdict_history`
    is any iterable of verdict tier strings.
    """
    c = Counter(verdict_history)
    return {
        "safe": c.get("safe", 0),
        "caution": c.get("caution", 0),
        "high-risk": c.get("high-risk", 0),
        "total": sum(c.values()),
    }


def analyze_agent_patterns(
    monitor,
    include_history: bool = True
) -> Dict:
    """
    Analyze patterns in an agent's governance history.

    Returns structured analysis optimized for AI consumption.
    """
    state = monitor.state

    try:
        current_metrics = monitor.get_metrics()
        if not isinstance(current_metrics, dict):
            current_metrics = {}
    except (AttributeError, TypeError, ValueError):
        current_metrics = {}
    coherence_source = current_metrics.get("coherence_source", "unknown")
    coherence_role = current_metrics.get("coherence_role", "unknown")
    coherence_history_interpretable = (
        coherence_role == "behavioral_update_consistency"
    )

    # Current state — behavioral-first EISV
    from src.reading_coverage import axis_readings_for_monitor
    try:
        pE, pI, pS, pV = monitor.get_primary_eisv()
        eisv_source, eisv_axis_readings = axis_readings_for_monitor(monitor)
    except (AttributeError, TypeError, ValueError):
        pE, pI, pS, pV = float(state.E), float(state.I), float(state.S), float(state.V)
        # The raw estimator state: the same numbers the ODE fallback shows.
        eisv_source, eisv_axis_readings = "ode_fallback", None
    # Match the non-analysis observe projection and the last verdict. The
    # rolling history below is Phi telemetry, not resolved decision risk.
    risk_score = current_metrics.get("risk_score")
    phi_risk_latest = current_metrics.get("phi_risk_latest")
    current_state = {
        "E": pE,
        "I": pI,
        "S": pS,
        "V": pV,
        "primary_eisv_source": eisv_source,
        "axis_readings": eisv_axis_readings,
        "coherence": float(state.coherence),
        "coherence_source": coherence_source,
        "coherence_role": coherence_role,
        "risk_score": float(risk_score) if risk_score is not None else None,
        "risk_score_source": current_metrics.get("risk_score_source"),
        "phi_risk_latest": phi_risk_latest,
        "lambda1": float(state.lambda1),
        "update_count": state.update_count
    }

    # EISV histories: behavioral-first, ODE fallback
    beh_hist = _get_behavioral_histories(monitor)
    e_hist = beh_hist["E"] if beh_hist else state.E_history
    i_hist = beh_hist["I"] if beh_hist else state.I_history
    s_hist = beh_hist["S"] if beh_hist else state.S_history
    v_hist = beh_hist["V"] if beh_hist else state.V_history

    # Pattern analysis
    patterns = {}

    if len(state.risk_history) >= 2:
        patterns["risk_trend"] = analyze_trend(state.risk_history)
    else:
        patterns["risk_trend"] = "stable"

    if coherence_history_interpretable and len(state.coherence_history) >= 2:
        patterns["coherence_trend"] = analyze_trend(state.coherence_history)
    else:
        patterns["coherence_trend"] = None
    patterns["coherence_trend_provenance"] = {
        "source": coherence_source,
        "role": coherence_role,
        "interpretable": coherence_history_interpretable,
        "health_evidence": coherence_history_interpretable,
    }

    if len(e_hist) >= 2:
        patterns["E_trend"] = analyze_trend(e_hist)
    else:
        patterns["E_trend"] = "stable"

    # Overall trend
    if coherence_history_interpretable:
        if patterns.get("risk_trend") == "decreasing" and patterns.get("coherence_trend") == "increasing":
            patterns["trend"] = "improving"
        elif patterns.get("risk_trend") == "increasing" and patterns.get("coherence_trend") == "decreasing":
            patterns["trend"] = "degrading"
        else:
            patterns["trend"] = "stable"
    else:
        patterns["trend"] = {
            "decreasing": "improving",
            "increasing": "degrading",
        }.get(patterns.get("risk_trend"), "stable")
    risk_change = trend_change(state.risk_history)
    patterns["trend_provenance"] = {
        "risk_source": "phi_history",
        "role": "diagnostic_trend_not_policy_verdict",
        "formula": (
            "risk_plus_behavioral_consistency.v2"
            if coherence_history_interpretable
            else "risk_trend_only.v2"
        ),
        "legacy_coherence_excluded": not coherence_history_interpretable,
        # A direction label without its size reads alarmist on noise-scale
        # movement; surface the mean shift the label was derived from.
        "risk_change": round(risk_change, 4) if risk_change is not None else None,
        "threshold": TREND_THRESHOLD,
    }

    # Anomaly detection — with the per-monitor freshness guard (#637).
    # Monitors are cached per agent (get_or_create_monitor, never evicted),
    # so this dict remembers across evaluations which window each anomaly was
    # last reported at; frozen idle histories get their recomputed spike
    # labeled stale=True instead of masquerading as a current finding on
    # every observe/detect_anomalies poll. In-memory only: a restart labels
    # each persisting anomaly fresh once, then staleness tracking resumes.
    # The isinstance check (not getattr-default) keeps MagicMock-based
    # monitors from masquerading as a registry.
    emitted_windows = getattr(monitor, "_anomaly_emitted_windows", None)
    if not isinstance(emitted_windows, dict):
        emitted_windows = {}
        try:
            monitor._anomaly_emitted_windows = emitted_windows
        except (AttributeError, TypeError):
            pass  # slotted/frozen monitor: degrade to per-call (legacy) behavior
    timestamps = state.timestamp_history if hasattr(state, 'timestamp_history') else []
    anomalies = detect_anomalies_in_history(
        state.risk_history,
        state.coherence_history,
        timestamps,
        emitted_windows=emitted_windows,
        coherence_role=coherence_role,
    )
    for anomaly in anomalies:
        if anomaly["type"] == "risk_spike":
            anomaly["risk_source"] = "phi_history"
            anomaly["role"] = "diagnostic_trend_not_policy_verdict"

    # Summary statistics
    # verdict_history (safe/caution/high-risk) is a separate vocabulary from
    # decision_history (proceed/pause/...) — both surfaced so DB-hydrated
    # agents whose state_json rows lack the (newer) action key still expose a
    # non-empty governance signal via verdict_distribution.
    decision_history = getattr(state, 'decision_history', [])
    verdict_history = getattr(state, 'verdict_history', [])

    summary = {
        "total_updates": state.update_count,
        "mean_risk": float(np.mean(state.risk_history)) if state.risk_history else 0.0,
        "mean_risk_source": "phi_history",
        "mean_coherence": float(np.mean(state.coherence_history)) if state.coherence_history else 0.0,
        "mean_coherence_provenance": {
            "source": coherence_source,
            "role": coherence_role,
            "health_evidence": coherence_history_interpretable,
        },
        "decision_distribution": build_decision_distribution(decision_history),
        "verdict_distribution": build_verdict_distribution(verdict_history),
    }

    result = {
        "current_state": current_state,
        "patterns": patterns,
        "anomalies": anomalies,
        "summary": summary
    }

    if include_history and len(state.risk_history) > 0:
        # Include recent history (last 10 updates) — behavioral EISV, ODE risk/coherence
        recent_window = min(10, len(state.risk_history))
        eisv_window = min(10, len(e_hist))
        result["recent_history"] = {
            "timestamps": timestamps[-recent_window:] if timestamps else [],
            "risk_history": [float(r) for r in state.risk_history[-recent_window:]],
            "risk_history_source": "phi_history",
            "coherence_history": [float(c) for c in state.coherence_history[-recent_window:]],
            "coherence_history_provenance": {
                "source": coherence_source,
                "role": coherence_role,
                "health_evidence": coherence_history_interpretable,
            },
            "E_history": [float(e) for e in e_hist[-eisv_window:]],
            "I_history": [float(i) for i in i_hist[-eisv_window:]],
            "S_history": [float(s) for s in s_hist[-eisv_window:]],
            "V_history": [float(v) for v in v_hist[-eisv_window:]]
        }

    return result
