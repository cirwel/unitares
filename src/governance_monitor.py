"""
UNITARES Governance Monitor v2.0 - Core Implementation
Governance monitor: EISV state estimation and the decision points that act on it.

Now uses governance_core module (canonical UNITARES Phase-3 implementation)
while maintaining backward-compatible MCP interface.

Version History:
- v1.0: Used unitaires_core directly
- v2.0: Migrated to governance_core (single source of truth for dynamics)
"""

import os
import numpy as np
from typing import Dict, Optional, Any
from collections import deque
from datetime import datetime
from pathlib import Path
import json
from uuid import uuid4

# How many model<->body divergence samples to retain per agent for trend reads.
SENSOR_DIVERGENCE_HISTORY_MAX = 200

from config.governance_config import config

# Import structured logging
from src.logging_utils import get_logger
logger = get_logger(__name__)

_VERDICT_SEVERITY = {"safe": 0, "caution": 1, "high-risk": 2}


def _more_severe_verdict(left: Optional[str], right: Optional[str]) -> Optional[str]:
    """Return the higher-severity governance verdict without downgrading unknowns."""
    if left not in _VERDICT_SEVERITY:
        return right if right in _VERDICT_SEVERITY else left
    if right not in _VERDICT_SEVERITY:
        return left
    return right if _VERDICT_SEVERITY[right] > _VERDICT_SEVERITY[left] else left


def resolve_verdict_risk(
    phi_verdict: Optional[str],
    phi_risk: float,
    behavioral_verdict: Optional[str],
    behavioral_risk: float,
    *,
    phi_telemetry: bool,
) -> tuple:
    """Combine the Φ-derived and behavioral verdict/risk into the final pair.

    Default (``phi_telemetry=False``): Φ floors the result — the verdict is the
    *more severe* of the two and risk is the max, so behavioral cannot erase a
    worse self-attested Φ/drift signal (historical behavior).

    Φ→telemetry (``phi_telemetry=True``): when the behavioral assessment is usable
    it is authoritative — Φ no longer floors verdict or risk. This can only
    *de-escalate* relative to the floor (behavioral ≤ more_severe(Φ, behavioral)),
    so it never introduces a pause; it removes Φ's over-flagging of hard work.
    A missing behavioral verdict falls through to the Φ-floor path (cold-start
    prior). See config.phi_telemetry_only / eisv roadmap §8.0.
    """
    if phi_telemetry and behavioral_verdict is not None:
        return behavioral_verdict, float(behavioral_risk)
    return (
        _more_severe_verdict(phi_verdict, behavioral_verdict),
        max(float(phi_risk), float(behavioral_risk)),
    )


def apply_verification_floor(
    verdict: Optional[str],
    risk: float,
    verification_verdict: Optional[str],
    verification_score: float,
) -> tuple:
    """Combine an independent verification signal as a one-sided (escalate-only) floor.

    verdict = more-severe(verdict, verification_verdict); risk = max(risk, score).
    The verification signal can only RAISE the verdict/risk — it never lowers a
    worse self-attested Φ/drift signal, mirroring the Φ-floor invariant the council
    protects (continuous-verdict-blending-v0.md #3). An empty signal ("safe"/0.0)
    is a no-op. Phase-2 actuator wiring of the v2 verification layer; see
    docs/proposals/active/verification-weighted-verdict-v0.md. Gated default-off by
    GovernanceConfig.VERIFICATION_FLOOR_ENABLED at the call site.
    """
    return (
        _more_severe_verdict(verdict, verification_verdict),
        max(float(risk), float(verification_score)),
    )

# Import audit logging and calibration for accountability and self-awareness
from src.audit_log import audit_logger
from src.calibration import calibration_checker

# Extracted monitor subsystems (Phase 6 decomposition)
from src.monitor_void import check_void_state as _check_void_state, calculate_void_frequency as _calculate_void_frequency
from src.monitor_risk import estimate_risk as _estimate_risk
from src.monitor_decision import make_decision as _make_decision
from src.monitor_regime import detect_regime as _detect_regime
from src.monitor_lambda import update_lambda1 as _update_lambda1

# Import dual-log architecture for grounded EISV inputs (Patent: Dual-Log Architecture)
from src.dual_log import ContinuityLayer, RestorativeBalanceMonitor


# Import UNITARES Phase-3 engine from governance_core (v2.0)
# Core dynamics are now in governance_core module
from src._imports import ensure_project_root

# Ensure project root is in path for imports
ensure_project_root()

# Import core dynamics from governance_core (canonical implementation)
from governance_core import (
    State, Theta,
    DEFAULT_STATE, DEFAULT_THETA, DEFAULT_PARAMS,
    step_state, control_feedback,
    coherence,  # noqa: F401 — compatibility re-export; internal ODE code uses control_feedback
    eisv_divergence,
    phi_objective, verdict_from_phi,  # noqa: F401 — re-exported; consumers import them from this module
    )

# UNITARES params profile selection (optional v4.1 alignment)
from governance_core.parameters import get_active_params

# Import extracted modules
from src.governance_state import GovernanceState
from src.confidence import (
    confidence_statement_inert_enabled,
    derive_confidence,
    mark_statement,
    statement_was_reported,
)
from src.cirs import (
    OscillationDetector, ResonanceDamper, OscillationState,
    CIRS_DEFAULTS,
)
from src.hck_reflexive import (
    compute_update_coherence as _compute_update_coherence,
    compute_continuity_energy as _compute_continuity_energy,
    modulate_gains as _modulate_gains,
)
from src.monitor_metrics import (
    get_monitor_metrics as _get_monitor_metrics,
    get_eisv_labels as _get_eisv_labels,
    export_monitor_history as _export_monitor_history,
)
from src.behavioral_state import BehavioralEISV
from src.behavioral_assessment import assess_behavioral_state
from src.behavioral_sensor import (
    actor_work_tool_stats_enabled,
    compute_behavioral_sensor_components,
    compute_behavioral_sensor_eisv,
    compute_sensor_drift_input,
    extract_tool_usage_counts,
    hold_unread,
    hold_unread_axes_enabled,
    populate_behavioral_sensor_state,
)
from src.coherence_provenance import (
    LEGACY_COHERENCE_SOURCE,
    ODE_CONTROL_FEEDBACK_ROLE,
)

# Extracted monitor subsystems (Phase 7 decomposition)
from src.monitor_drift import compute_drift_vector as _compute_drift_vector_impl
from src.monitor_phi import compute_phi_and_risk as _compute_phi_and_risk_impl
from src.monitor_cirs import run_cirs as _run_cirs_impl
from src.monitor_calibration import run_calibration_recording as _run_calibration_recording_impl
from src.monitor_result import build_result as _build_result_impl
from src.monitor_prediction import (
    bind_agent_predictions as _bind_agent_predictions,
    register_tactical_prediction as _register_prediction,
    lookup_prediction as _lookup_prediction,
    consume_prediction as _consume_prediction,
    expire_old_predictions as _expire_predictions,
)



def claim_confidence_source(confidence_metadata, agent_state, *, simulation: bool) -> str:
    """Where an auto_attest row's confidence came from, for claim scoring.

    Only 'reported' is the caller's own claim. 'external' in
    confidence_metadata means caller-supplied and is renamed so it cannot be
    read as external_signal; a simulation is not a check-in; a value the
    server clamped (weak identity) is no longer what was claimed.
    """
    if simulation:
        return "simulated"
    metadata = confidence_metadata or {}
    source = metadata.get("source")
    # Under UNITARES_STATED_CONFIDENCE_ESTIMATOR_INERT the estimator's source is
    # always derived; the statement mark says the row's recorded confidence is
    # still the caller's statement.
    if source != "external" and not statement_was_reported(metadata):
        return f"derived:{source or 'unknown'}"
    if isinstance(agent_state, dict) and agent_state.get("confidence_dampened"):
        return "reported_dampened"
    return "reported"


def emit_or_stage_audit(monitor, callback) -> None:
    """Execute an audit/shadow side effect immediately, or queue on a staged clone."""
    if getattr(monitor, "_staged_update", False) is True:
        pending = getattr(monitor, "_pending_staged_audit_callbacks", None)
        if isinstance(pending, list):
            pending.append(callback)
            return
    callback()


class UNITARESMonitor:
    """
    UNITARES v1.0 Governance Monitor

    Implements EISV state estimation and governance decisions with:
    - 4D state evolution (E, I, S, V)
    - Risk estimation from agent behavior
    - Adaptive λ₁ via PI controller
    - Void detection with adaptive thresholds
    - Decision logic (approve/reflect/reject)
    - HCK v3.0: Update coherence ρ(t) and gain modulation
    - CIRS v0.1: Oscillation detection and resonance damping
    """

    # HCK v3.0: Delegating to src/hck_reflexive.py
    compute_update_coherence = staticmethod(_compute_update_coherence)
    compute_continuity_energy = staticmethod(_compute_continuity_energy)
    modulate_gains = staticmethod(_modulate_gains)

    def __init__(self, agent_id: str, load_state: bool = True):
        """
        Initialize monitor for a specific agent
        
        Args:
            agent_id: Unique identifier for the agent
            load_state: If True, attempt to load persisted state from disk
        """
        self.agent_id = agent_id
        self.state = GovernanceState()
        
        # Initialize prev_parameters (needed for coherence calculation)
        # This must be initialized regardless of whether state is loaded
        self.prev_parameters: Optional[np.ndarray] = None
        
        # Initialize last_update timestamp (needed for simulate_update)
        self.last_update = datetime.now()

        # created_at: same invariant — set unconditionally here so the persisted-state
        # branch never returns a monitor without it. load_persisted_state() overrides
        # with the file's created_at_iso when present; for older files this now() stands.
        # (Replaces the post-hoc `if not hasattr(self,'created_at')` band-aid that
        # patched this one attribute the same way #800 patched the divergence write.)
        self.created_at = datetime.now()

        # Model<->body sensor divergence ("compare, don't couple"). MUST be set
        # here, not only in _initialize_fresh_state(): the persisted-state branch
        # below (load_state=True + state file present) skips _initialize_fresh_state
        # entirely, so any established agent whose state file predates these fields
        # would otherwise reach update_dynamics without them and reject its check-in
        # with AttributeError (incident 2026-06-16, #800). load_persisted_state()
        # overrides these when the file carries a divergence history.
        self._last_sensor_divergence: Optional[dict] = None
        self._sensor_divergence_history: deque = deque(maxlen=SENSOR_DIVERGENCE_HISTORY_MAX)

        # Initialize dual-log architecture for grounded EISV inputs
        # ContinuityLayer compares operational (server-derived) vs reflective (agent-reported)
        # to produce grounded complexity, divergence metrics, and EISV inputs
        self.continuity_layer = ContinuityLayer(agent_id=agent_id, redis_client=None)
        self.restorative_monitor = RestorativeBalanceMonitor(agent_id=agent_id, redis_client=None)
        self._last_continuity_metrics = None
        self._last_restorative_status = None
        self._last_drift_vector = None  # Concrete ethical drift (Δη)
        # Last signed complexity gap (self − derived) that was marked novel
        # for the mirror's calibration line. Monitor-lifetime only,
        # deliberately not persisted: after a restart — or once per worker
        # under multi-process serving (each worker caches its own monitor)
        # — the line may fire anew, which is acceptable session-scoped
        # novelty. Written by monitor_result._complexity_divergence_novel;
        # simulate_update saves/restores it so simulations don't consume
        # the agent's first real surfacing.
        self._last_surfaced_complexity_gap: Optional[float] = None

        # HCK v3.0: Track previous EISV for update coherence ρ(t) and state velocity
        self._prev_E: Optional[float] = None
        self._prev_I: Optional[float] = None
        self._prev_S: Optional[float] = None
        self._prev_V: Optional[float] = None
        self._last_state_velocity: float = 0.0

        # Behavioral EISV: observation-first state (no ODE, no attractor)
        self._behavioral_state = BehavioralEISV()
        self._last_behavioral_verdict: Optional[str] = None  # safe/caution/high-risk
        self._last_absolute_floor_observation: Optional[Dict[str, Any]] = None
        # Final decision-time pair after behavioral/Φ resolution and any
        # verification floor.  This is the authority read APIs must replay;
        # ``state.risk_history`` remains Φ-derived telemetry and can disagree.
        self._last_resolved_risk: Optional[float] = None
        self._last_resolved_verdict: Optional[str] = None
        # Exact result of the last completed, non-simulated governance update.
        # Dialectic review uses this decision-time bundle rather than rebuilding
        # evidence from ``state.to_dict()`` (which is only the diagnostic ODE
        # state and omits the authoritative behavioral vector, risk/verdict
        # provenance, policy decision, and enforcement request).
        self._last_governance_result: Optional[Dict[str, Any]] = None
        # Row for the verification-floor shadow sink, built mid-update (where the
        # pre-floor verdict/risk pair still exists) and emitted once the decision
        # is known. Rebuilt or cleared at the top of every update.
        self._pending_verification_shadow_row: Optional[Dict[str, Any]] = None
        self._cached_outcome_history: Optional[list] = None  # Updated from call-local _outcome_history in process_update

        # Continuous self-validation: track previous verdict for trajectory comparison
        self._prev_verdict_action: Optional[str] = None   # 'proceed', 'pause', etc.
        self._prev_drift_norm: Optional[float] = None
        self._prev_confidence: Optional[float] = None
        self._prev_checkin_time: Optional[float] = None  # monotonic time of last check-in

        # Gap-recovery: bumped to GAP_RECOVERY_CYCLES when wall-clock dt
        # saturates DT_MAX (e.g., MacBook clamshell sleep-wake). While > 0,
        # 'pause' decisions are downgraded to 'proceed' and logged separately
        # via audit_logger.log_attest_gap_suppressed. Decrements each cycle.
        self._gap_recovery_cycles_remaining: int = 0

        # Per-process update counter for the warmup STRUCTURAL grace. Counts
        # process_update calls in THIS process only — NOT persisted, NOT restored
        # by load/hydrate, so every (re)start begins at 0. Distinct from
        # state.update_count (lifetime, restored) and from behavioral update_count.
        # While this is small, the ODE state is a cold-start transient.
        self._process_local_updates: int = 0

        # Process-local lineage for the cold-start risk confirmation shadow.
        # The evaluator only considers adjacent observations carrying this same
        # identifier.  agent_lifecycle promotes lineage_status to
        # ``identity_genesis`` only when metadata confirms there was no prior
        # activity; restores, hydration, and direct construction remain
        # fail-closed.  No value here can suppress a pause.
        self._cold_start_confirmation_lineage: str = str(uuid4())
        self._cold_start_confirmation_lineage_status: str = "unverified_monitor_origin"
        self._cold_start_confirmation_previous: Optional[Dict[str, Any]] = None
        self._simulation_active: bool = False
        # P3 commit-before-monitor-mutation staging state. When True, this
        # instance is an isolated clone whose updates are not published to
        # global registries (_AGENT_PREDICTIONS, drift baseline LRU, tactical
        # calibration, drift telemetry) or monitors[agent_id] until DB commit
        # succeeds.
        self._staged_update: bool = False
        self._staged_baseline: Optional[Any] = None
        self._pending_tactical_calibration: Optional[Dict[str, Any]] = None
        self._pending_drift_telemetry: Optional[Dict[str, Any]] = None
        self._staged_redis_handles: Optional[tuple] = None
        self._needs_db_reconcile: bool = False

        # Tactical prediction registry: open (confidence, id) pairs awaiting an
        # outcome. Minted at check-in time, consumed when an outcome references
        # the id. Enables exact filtration for the sequential calibration lane
        # when the agent echoes the id back on outcome_event. See
        # src/sequential_calibration.py module docstring for the null it serves.
        self._open_predictions: Dict[str, Dict[str, Any]] = _bind_agent_predictions(
            self.agent_id, {}, overwrite_existing=bool(load_state)
        )
        self._last_prediction_id: Optional[str] = None
        self._prediction_ttl_seconds: float = 3600.0  # orphan cleanup threshold
        self._last_committed_state_id: Optional[int] = None
        self._last_committed_checkpoint_id: Optional[str] = None

        # CIRS: Initialize oscillation detector / adaptive governor
        from config.governance_config import GovernanceConfig as GovConfig
        if GovConfig.ADAPTIVE_GOVERNOR_ENABLED:
            from governance_core.adaptive_governor import AdaptiveGovernor
            self.adaptive_governor = AdaptiveGovernor()
            self.oscillation_detector = None
            self.resonance_damper = None
        else:
            # Legacy v0.1 path
            self.adaptive_governor = None
            self.oscillation_detector = OscillationDetector(
                window=CIRS_DEFAULTS['window'],
                ema_lambda=CIRS_DEFAULTS['ema_lambda'],
                oi_threshold=CIRS_DEFAULTS['oi_threshold'],
                flip_threshold=CIRS_DEFAULTS['flip_threshold']
            )
            self.resonance_damper = ResonanceDamper(
                kappa_r=CIRS_DEFAULTS['kappa_r'],
                delta_tau=CIRS_DEFAULTS['delta_tau'],
                tau_bounds=CIRS_DEFAULTS['tau_bounds'],
                beta_bounds=CIRS_DEFAULTS['beta_bounds']
            )
        self._last_oscillation_state: Optional[OscillationState] = None
        self._gains_modulated: bool = False  # Track if gains were modulated this cycle
        
        # Try to load persisted state if requested
        if load_state:
            persisted_state = self.load_persisted_state()
            if persisted_state is not None:
                self.state = persisted_state
                # Restore AdaptiveGovernor state if available
                gov_dict = getattr(persisted_state, '_governor_state_dict', None)
                if gov_dict and self.adaptive_governor is not None:
                    from governance_core.adaptive_governor import GovernorState
                    self.adaptive_governor.state = GovernorState.from_dict(gov_dict)
                    logger.debug(f"Restored governor state: tau={self.adaptive_governor.state.tau:.3f}, beta={self.adaptive_governor.state.beta:.3f}")
                # created_at is initialized unconditionally in the early block above
                # and overridden by load_persisted_state() when the file carries it,
                # so no post-hoc fallback is needed here.
                logger.info(f"Loaded persisted state for agent: {agent_id} ({len(self.state.V_history)} history entries)")
            else:
                # Initialize fresh state
                self._initialize_fresh_state()
                logger.info(f"Initialized new monitor for agent: {agent_id}")
        else:
            self._initialize_fresh_state()
            logger.info(f"Initialized monitor for agent: {agent_id} (no state loading)")

        logger.debug(f"λ₁ initial: {self.state.lambda1:.4f}")
        logger.debug(f"Void threshold: {config.VOID_THRESHOLD_INITIAL:.4f}")
    
    def _initialize_fresh_state(self):
        """Initialize fresh state with default values"""
        # Initialize UNITARES Phase-3 state and theta. The S seed sits σ above
        # the σ = 0 seed, as the S rest does, so S - σ (what Φ, the basin and the
        # E and I equations read) starts where it does with the setpoint off and
        # the cold-start transient moves by σ in S alone (contract row 50).
        from src.monitor_setpoint import setpoint_for_monitor
        self.state.unitaires_state = State(**{
            'E': DEFAULT_STATE.E,
            'I': DEFAULT_STATE.I,
            'S': DEFAULT_STATE.S + setpoint_for_monitor(self),
            'V': DEFAULT_STATE.V
        })
        self.state.unitaires_theta = Theta(**{
            'C1': DEFAULT_THETA.C1,
            'eta1': DEFAULT_THETA.eta1
        })

        # Previous state for drift calculation
        self.prev_parameters: Optional[np.ndarray] = None

        # Most recent model<->body divergence (compare, don't couple); None until
        # a check-in arrives carrying sensor_eisv (embodied agents like Lumen).
        # The bounded history makes the divergence legible as a TREND — the
        # evidence of whether the EISV mapping holds without coupling forcing it.
        self._last_sensor_divergence: Optional[dict] = None
        self._sensor_divergence_history: deque = deque(maxlen=SENSOR_DIVERGENCE_HISTORY_MAX)

        # Timestamps for agent lifecycle tracking
        self.created_at = datetime.now()
        self.last_update = datetime.now()
    
    def load_persisted_state(self) -> Optional[GovernanceState]:
        """Load persisted state from disk if it exists"""
        # Get project root
        from src._imports import ensure_project_root
        project_root = ensure_project_root()
        
        # Use organized structure: data/agents/
        new_path = Path(project_root) / "data" / "agents" / f"{self.agent_id}_state.json"
        old_path = Path(project_root) / "data" / f"{self.agent_id}_state.json"

        # Check new location first, then old location for backward compatibility
        if new_path.exists():
            state_file = new_path
        elif old_path.exists():
            state_file = old_path
        else:
            return None
        
        try:
            with open(state_file, 'r') as f:
                data = json.load(f)
                # Restore behavioral EISV if present (backward compatible)
                beh_data = data.pop('behavioral_eisv', None)
                if beh_data:
                    self._behavioral_state = BehavioralEISV.from_dict(beh_data)
                # Restore the exact pair that produced the last governance
                # decision.  Older snapshots omit these keys and are healed
                # from the latest durable DB row by ensure_hydrated().
                resolved_risk = data.pop('resolved_risk', None)
                if resolved_risk is not None:
                    try:
                        resolved_risk_value = float(resolved_risk)
                        if np.isfinite(resolved_risk_value) and 0.0 <= resolved_risk_value <= 1.0:
                            self._last_resolved_risk = resolved_risk_value
                    except (TypeError, ValueError):
                        logger.warning(
                            "Ignoring invalid resolved_risk for %s", self.agent_id
                        )
                resolved_verdict = data.pop('resolved_verdict', None)
                if resolved_verdict in _VERDICT_SEVERITY:
                    self._last_resolved_verdict = resolved_verdict
                # Restore last divergence snapshot if present (transient; pop so
                # GovernanceState.from_dict does not see an unknown key).
                self._last_sensor_divergence = data.pop('sensor_divergence', None)
                # Restore bounded divergence trend history (pop for the same reason).
                open_rows = data.pop('open_predictions', None)
                if open_rows:
                    from src.monitor_prediction import restore_open_predictions

                    self._open_predictions.update(
                        restore_open_predictions(
                            open_rows,
                            float(getattr(self, "_prediction_ttl_seconds", 3600.0)),
                        )
                    )
                    _bind_agent_predictions(self.agent_id, self._open_predictions)
                from src.eisv_instrument import TRACK_STATE_KEY, restore_track

                restore_track(self, data.pop(TRACK_STATE_KEY, None))
                committed_sid = data.pop('last_committed_state_id', None)
                if isinstance(committed_sid, int) and not isinstance(committed_sid, bool) and committed_sid > 0:
                    self._last_committed_state_id = committed_sid
                committed_cpid = data.pop('last_committed_checkpoint_id', None)
                if isinstance(committed_cpid, str) and committed_cpid.strip():
                    self._last_committed_checkpoint_id = committed_cpid.strip()
                div_hist = data.pop('sensor_divergence_history', None)
                if div_hist:
                    self._sensor_divergence_history = deque(
                        div_hist, maxlen=SENSOR_DIVERGENCE_HISTORY_MAX
                    )
                # Restore created_at if persisted; otherwise __init__ will fall
                # back to now() for older state files that predate this field.
                created_at_iso = data.pop('created_at_iso', None)
                if created_at_iso:
                    try:
                        self.created_at = datetime.fromisoformat(created_at_iso)
                    except (TypeError, ValueError) as e:
                        logger.warning(
                            f"Could not parse created_at_iso for {self.agent_id} "
                            f"({created_at_iso!r}): {e}; falling back to now()",
                        )
                # Restore last_update if persisted; otherwise leave the in-memory
                # value (set in __init__) intact. last_update lives on the monitor,
                # not on GovernanceState, so it's handled here as a side effect —
                # mirroring the behavioral_eisv pattern above.
                last_update_iso = data.pop('last_update_iso', None)
                if last_update_iso:
                    try:
                        self.last_update = datetime.fromisoformat(last_update_iso)
                    except (TypeError, ValueError) as e:
                        logger.warning(
                            f"Could not parse last_update_iso for {self.agent_id} "
                            f"({last_update_iso!r}): {e}; falling back to now()",
                        )
                return GovernanceState.from_dict(data)
        except Exception as e:
            logger.warning(f"Could not load persisted state for {self.agent_id}: {e}", exc_info=True)
            return None
    
    def save_persisted_state(self) -> None:
        """Save current state to disk"""
        # Use organized structure: data/agents/
        from src._imports import ensure_project_root
        project_root = ensure_project_root()
        state_file = Path(project_root) / "data" / "agents" / f"{self.agent_id}_state.json"
        state_file.parent.mkdir(parents=True, exist_ok=True)
        
        try:
            import tempfile
            state_data = self.state.to_dict_with_history()
            # Include behavioral EISV state for persistence
            state_data['behavioral_eisv'] = self._behavioral_state.to_dict_with_history()
            # Which source fed the last behavioral observation (see the intake
            # block in assess_agent_state). Persisted so a restored snapshot
            # still says where the authoritative vector's inputs came from.
            _obs_source = getattr(self, '_behavioral_obs_source', None)
            if _obs_source:
                state_data['behavioral_eisv']['obs_source'] = _obs_source
            if self._last_resolved_risk is not None:
                state_data['resolved_risk'] = float(self._last_resolved_risk)
            if self._last_resolved_verdict:
                state_data['resolved_verdict'] = self._last_resolved_verdict
            # Persist the most recent model<->body divergence snapshot (transient
            # signal; recomputed each check-in, kept for observability/debugging).
            last_div = getattr(self, '_last_sensor_divergence', None)
            if last_div is not None:
                state_data['sensor_divergence'] = last_div
            # Persist the bounded divergence trend so it survives restarts.
            div_hist = getattr(self, '_sensor_divergence_history', None)
            if div_hist:
                state_data['sensor_divergence_history'] = list(div_hist)
            # Persist created_at so agent age/maturity survives process restarts.
            created_at = getattr(self, 'created_at', None)
            if created_at is not None:
                state_data['created_at_iso'] = created_at.isoformat()
            # Persist last_update so cross-restart gaps integrate against the real
            # prior check-in time, not the lazy-init wall-clock.
            state_data['last_update_iso'] = self.last_update.isoformat()
            from src.eisv_instrument import TRACK_ATTR, TRACK_STATE_KEY

            instrument_track = getattr(self, TRACK_ATTR, None)
            if isinstance(instrument_track, dict):
                state_data[TRACK_STATE_KEY] = dict(instrument_track)
            # Open check-in forecasts, matching the live writer
            # (agent_monitor_state._attach_monitor_transients).
            if self._open_predictions:
                from src.monitor_prediction import serialize_open_predictions

                open_rows = serialize_open_predictions(
                    self._open_predictions, float(self._prediction_ttl_seconds)
                )
                if open_rows:
                    state_data['open_predictions'] = open_rows
            # Atomic write: write to temp file, then rename to prevent corruption
            tmp_fd, tmp_path = tempfile.mkstemp(dir=state_file.parent, suffix='.tmp')
            try:
                with os.fdopen(tmp_fd, 'w') as f:
                    json.dump(state_data, f, indent=2)
                os.replace(tmp_path, state_file)
            except Exception:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
                raise
        except Exception as e:
            logger.warning(f"Could not save state for {self.agent_id}: {e}", exc_info=True)
    
    def _trim_histories(self) -> None:
        """Trim all history arrays to HISTORY_WINDOW."""
        window = config.HISTORY_WINDOW
        for attr in (
            'E_history', 'I_history', 'S_history', 'V_history',
            'coherence_history', 'timestamp_history', 'lambda1_history',
            'regime_history', 'rho_history', 'CE_history', 'oi_history',
        ):
            history = getattr(self.state, attr, None)
            if history is not None and len(history) > window:
                setattr(self.state, attr, history[-window:])

    def coherence_function(self, V: float) -> float:
        """
        Compatibility wrapper for the bounded ODE control-feedback function C(V).

        The method name is retained for callers; C(V) is directional controller
        activation, not a symmetric health/balance score.
        """
        return control_feedback(V, self.state.unitaires_theta, DEFAULT_PARAMS)
    
    def compute_ethical_drift(self,
                             current_params: np.ndarray,
                             prev_params: Optional[np.ndarray]) -> float:
        """
        Computes ethical drift ||Δη||² from parameter changes.

        If no previous parameters, returns 0 (no drift yet).
        Otherwise: ||Δη||² = ||θ_t - θ_{t-1}||² / dim
        """
        if prev_params is None or len(current_params) != len(prev_params):
            return 0.0

        # Guard against empty parameter arrays (division by zero)
        if len(current_params) == 0:
            return 0.0

        # Check for NaN or inf in inputs
        if np.any(np.isnan(current_params)) or np.any(np.isinf(current_params)):
            return 0.0
        if np.any(np.isnan(prev_params)) or np.any(np.isinf(prev_params)):
            return 0.0

        delta = np.asarray(current_params - prev_params, dtype=np.float64)
        with np.errstate(over="ignore"):
            drift_squared = np.sum(delta ** 2) / len(delta)

        # Check for NaN/inf in result
        if np.isnan(drift_squared) or np.isinf(drift_squared):
            return 0.0

        return float(drift_squared)

    def detect_regime(self) -> str:
        """Detect current operational regime based on state and history."""
        from src.monitor_setpoint import setpoint_for_monitor
        return _detect_regime(self.state, behavioral=self._behavioral_state,
                              s_setpoint=setpoint_for_monitor(self))
    
    def _record_sensor_divergence(self, sensor_eisv) -> None:
        """Record model<->body EISV divergence as an observability signal.

        FAIL-OPEN by contract. This is optional telemetry on the *mandatory*
        check-in path: update_dynamics() has already evolved the state and the
        governance verdict does not depend on anything written here. So any
        error must degrade to "no divergence recorded this cycle" and never
        propagate — an exception here would reject the whole check-in.

        Incident 2026-06-16 (#800/#803): an unguarded write on this exact path
        (`self._sensor_divergence_history.append(...)` plus a missing-attr load
        invariant) rejected check-ins fleet-wide. The init invariant is fixed
        in __init__; this guard closes the broader class — a *future* fault in
        eisv_divergence() or the record shape must not take check-ins down.
        Mirrors the calibration-penalty fail-safe in update_dynamics().
        """
        self._last_sensor_divergence = None
        if sensor_eisv is None:
            return
        try:
            div = eisv_divergence(sensor_eisv, self.state.unitaires_state)
            # Stamp + retain for trend reads (bounded by SENSOR_DIVERGENCE_HISTORY_MAX).
            div["at"] = datetime.now().isoformat()
            # Self-heal: a monitor restored bypassing __init__ — a pickle/cache
            # instance from before this attribute existed, or the Pi plugin's
            # older build — can lack the deque. Initialize it lazily (the reads
            # at runtime_queries already guard with getattr; this is the write).
            if not hasattr(self, "_sensor_divergence_history"):
                self._sensor_divergence_history = deque(maxlen=SENSOR_DIVERGENCE_HISTORY_MAX)
            self._sensor_divergence_history.append(div)
            self._last_sensor_divergence = div
            logger.debug(
                "sensor_divergence agent=%s magnitude=%.4f "
                "dE=%+.3f dI=%+.3f dS=%+.3f dV=%+.3f",
                self.agent_id,
                div["magnitude"], div["dE"], div["dI"], div["dS"], div["dV"],
            )
        except Exception:
            # Telemetry only — log and move on; the check-in must still succeed.
            logger.warning(
                "sensor_divergence recording failed for agent=%s; skipping this "
                "cycle (check-in unaffected)", self.agent_id, exc_info=True,
            )
            self._last_sensor_divergence = None

    def update_dynamics(self,
                       agent_state: Dict,
                       dt: float = None) -> None:
        """
        Updates UNITARES dynamics for one timestep using governance_core engine.

        This now uses the canonical governance_core.step_state() implementation.

        Agent state should contain:
        - parameters: array-like, agent parameters
        - ethical_drift: array-like, ethical signals (delta_eta)
        - (optional) response_text: str for risk estimation
        - (optional) complexity: float
        """
        if dt is None:
            dt = config.DT

        # Extract agent information
        parameters = np.array(agent_state.get('parameters', []))
        ethical_signals = np.array(agent_state.get('ethical_drift', [0.0, 0.0, 0.0, 0.0]))

        # Validate and normalize ethical_drift (delta_eta) to list
        # Accept any length — drift_norm() handles variable-length vectors.
        # Governance computes 4 components; agents may send 3. Both are valid.
        if len(ethical_signals) == 0:
            delta_eta = [0.0, 0.0, 0.0]
        else:
            delta_eta = ethical_signals.tolist()

        # Replace NaN/inf with zeros
        delta_eta = [0.0 if (np.isnan(x) or np.isinf(x)) else float(x) for x in delta_eta]

        # Extract complexity (default to 0.5 if not provided)
        complexity = agent_state.get('complexity', 0.5)
        if complexity is None or np.isnan(complexity) or np.isinf(complexity):
            complexity = 0.5
        complexity = float(np.clip(complexity, 0.0, 1.0))  # Ensure in valid range

        # Extract sensor EISV for spring coupling (agents that publish sensor_eisv)
        sensor_eisv = None
        raw_sensor_eisv = agent_state.get('sensor_eisv')
        if raw_sensor_eisv and isinstance(raw_sensor_eisv, dict):
            try:
                sensor_eisv = State(
                    E=float(np.clip(raw_sensor_eisv.get('E', 0.5), 0.0, 1.0)),
                    I=float(np.clip(raw_sensor_eisv.get('I', 0.5), 0.0, 1.0)),
                    S=float(np.clip(raw_sensor_eisv.get('S', 0.2), 0.001, 1.0)),
                    V=float(np.clip(raw_sensor_eisv.get('V', 0.0), -1.0, 1.0)),
                )
            except (TypeError, ValueError, KeyError):
                sensor_eisv = None

        # Per-source coupling policy: decide whether THIS sensor source may spring
        # into the ODE. `sensor_eisv` (the full submitted reading) is always kept
        # for divergence; only `coupling_sensor` (possibly None) reaches the ODE.
        # This is how the Lumen-only cut works: UNITARES_SENSOR_COUPLING=behavioral_only
        # nulls physical coupling while leaving the behavioral fleet anchored.
        from governance_core.parameters import sensor_coupling_allows
        sensor_source = agent_state.get('sensor_eisv_source')
        coupling_sensor = sensor_eisv if (
            sensor_eisv is not None and sensor_coupling_allows(sensor_source)
        ) else None

        # Store parameters for potential future use (deprecated - not used in coherence)
        # Note: param_coherence removed in favor of the state-derived coherence signal C(V)
        self.prev_parameters = parameters.copy() if len(parameters) > 0 else None

        # Use governance_core step_state() to evolve state (CANONICAL DYNAMICS)
        # Params are profile-selectable (default vs v4.1 paper-aligned) via:
        # - UNITARES_PARAMS_PROFILE=default|v41
        # - UNITARES_PARAMS_JSON='{"beta_I": 0.05, ...}'
        active_params = get_active_params()

        # Apply per-agent delta from adaptive governor. This REPLACES the
        # profile's delta (parameters.py, 0.4): the governor starts at 0.25 and
        # adapts within [0.15, 0.50], so with the governor enabled (the default)
        # the profile value never reaches the integrated V dynamics
        # (contract ledger row 53).
        if self.adaptive_governor is not None:
            from dataclasses import replace as dataclass_replace
            active_params = dataclass_replace(
                active_params, delta=self.adaptive_governor.state.delta
            )

        # Calibration feedback: overconfidence raises entropy S
        # When agents claim high confidence but achieve low trajectory health,
        # the calibration error is charged to S.
        calibration_penalty = 0.0
        try:
            metrics = calibration_checker.compute_calibration_metrics()
            if metrics:
                # Find max overconfidence across bins with sufficient data
                for bin_metrics in metrics.values():
                    if bin_metrics.count >= 2:
                        # Positive = expected > actual = overconfident
                        overconfidence = bin_metrics.expected_accuracy - bin_metrics.accuracy
                        if overconfidence > 0:
                            # Dampen penalty for low-sample bins (full weight at 5+ samples)
                            sample_weight = min(1.0, bin_metrics.count / 5.0)
                            calibration_penalty = max(calibration_penalty, 0.2 * overconfidence * sample_weight)
        except Exception:
            pass  # Fail-safe: no penalty if calibration unavailable

        # Stage A (EISV S-attractor calibration): per-class S rest target so the
        # ODE equilibrium lands on measured-healthy S instead of ~0.09. ON by
        # default (UNITARES_S_SETPOINT defaults to "1") — when explicitly
        # disabled, s_setpoint stays 0.0 and the dynamics are unchanged. Kept
        # zero-cost on the disabled path (no class resolution unless enabled).
        # σ comes from the one resolver Φ and the basin also use
        # (setpoint_for_monitor), so a class that resolves to None reads the
        # "default" σ in all three and a cached None is re-resolved rather than
        # frozen at σ = 0 (contract row 51).
        from config.governance_config import s_setpoint_enabled
        from src.monitor_setpoint import setpoint_for_monitor
        s_setpoint = 0.0
        if s_setpoint_enabled():
            if not hasattr(self, "_resolved_agent_class"):
                self._resolved_agent_class = self._resolve_agent_class()
            s_setpoint = setpoint_for_monitor(self)

        self.state.unitaires_state = step_state(
            state=self.state.unitaires_state,
            theta=self.state.unitaires_theta,
            delta_eta=delta_eta,
            dt=dt,
            noise_S=calibration_penalty,  # Overconfidence raises entropy
            params=active_params,
            complexity=complexity,  # Complexity now affects S dynamics
            sensor_eisv=coupling_sensor,  # per-source gated; None => no spring (still compared below)
            s_setpoint=s_setpoint,  # 0.0 unless UNITARES_S_SETPOINT enabled
        )

        # Record model<->body divergence as a signal. The sensor EISV is the
        # measured body. Their disagreement (cf. allostatic load) is recorded for
        # observability. Coupling is ON by default and flag-gated inside
        # step_state (see sensor_coupling_enabled()); UNITARES_SENSOR_COUPLING
        # can also restrict it per source (coupling_sensor above). Where the
        # spring is on, the ODE above was pulled toward this same sensor, so the
        # divergence is measured between a sprung pair, not against an
        # independent predictor (contract ledger row 13). This is
        # OPTIONAL telemetry on the mandatory check-in path, so it is fail-open
        # (see _record_sensor_divergence) — the verdict is already decided above.
        self._record_sensor_divergence(sensor_eisv)

        # Epistemic humility safeguard: Enforce entropy floor (S >= 0.001) always
        # Perfect equilibrium (S=0.0) is dangerous and brittle - maintain epistemic humility at all times
        if self.state.unitaires_state.S < 0.001:
            # Maintain epistemic humility: "I could be wrong about something I can't see"
            self.state.unitaires_state.S = 0.001

        # V bounds: soft barrier in _derivatives() handles this now; clip is safety net only
        # (kept in ODE integrators as defense-in-depth)

        # Update the legacy ``coherence`` field from directional ODE feedback.
        # Removed param_coherence blend - using pure C(V) signal for honest calibration
        #
        # ⛔ KNOWN GAP — this reads the ODE V, which 69ee5a79 (2026-04-01)
        # DEMOTED to a diagnostic. That commit promoted behavioral EISV to
        # primary "because the ODE attractor convergence made all agents look
        # identical regardless of actual behavior", swapping E/I/S/V in the
        # surfaced metrics dict — but it did not touch coherence, so coherence
        # alone still reports the attractor it was written to escape. Measured
        # 2026-08-10: between-agent sd is 0.128 for the primary V and 0.0032
        # for coherence.
        #
        # Do NOT "fix" this by swapping in get_primary_eisv()'s V on its own.
        # That is very likely the right destination, but it moves ~7.1% of
        # check-ins below AdaptiveGovernor's tau_floor (0.25), which the frozen
        # signal has never once reached — so the threshold must be re-derived
        # first. See governance_core/coherence.py for the full measurement.
        C_V = control_feedback(self.state.V, self.state.unitaires_theta, active_params)
        self.state.coherence = C_V
        self.state.coherence = np.clip(self.state.coherence, 0.0, 1.0)

        # Update history
        # Record full state history (E, I, S, V, coherence)
        self.state.E_history.append(float(self.state.E))
        self.state.I_history.append(float(self.state.I))
        self.state.S_history.append(float(self.state.S))
        self.state.V_history.append(float(self.state.V))
        self.state.coherence_history.append(float(self.state.coherence))
        self.state.timestamp_history.append(datetime.now().isoformat())  # Track timestamp
        
        # Track current lambda1 value (even if not updated this cycle)
        # Records the value active during THIS ODE step; the PI controller
        # in process_update() may change it afterward for the NEXT step.
        self.state.lambda1_history.append(float(self.state.lambda1))
        
        # Detect and track regime (operational state)
        
        previous_regime = self.state.regime
        new_regime = self.detect_regime()
        self.state.regime = new_regime
        self.state.regime_history.append(new_regime)
        
        # Log regime transitions
        if new_regime != previous_regime:
            logger.info(
                f"Regime transition for {self.agent_id}: {previous_regime} → {new_regime} "
                f"(I={self.state.I:.3f}, S={self.state.S:.3f}, V={self.state.V:.3f})"
            )
        
        # Log STABLE state events (when first reached)
        if new_regime == "STABLE" and previous_regime != "STABLE":
            logger.info(
                f"Reached STABLE state for {self.agent_id} "
                f"(I={self.state.I:.3f}, S={self.state.S:.3f}) - "
                f"system will naturally transition when state changes"
            )

        # =================================================================
        # HCK v3.0: Compute and store update coherence ρ(t) and CE
        # Also compute 4D state velocity for ethical drift signal injection
        # =================================================================
        import math as _math
        if all(v is not None for v in [self._prev_E, self._prev_I, self._prev_S, self._prev_V]):
            delta_E = float(self.state.E) - self._prev_E
            delta_I = float(self.state.I) - self._prev_I
            delta_S = float(self.state.S) - self._prev_S
            delta_V = float(self.state.V) - self._prev_V
            rho = self.compute_update_coherence(delta_E, delta_I)
            self._last_state_velocity = _math.sqrt(
                delta_E**2 + delta_I**2 + delta_S**2 + delta_V**2
            )
        else:
            rho = 0.0  # First update, no previous state
            self._last_state_velocity = 0.0

        # Update prev values for next iteration
        self._prev_E = float(self.state.E)
        self._prev_I = float(self.state.I)
        self._prev_S = float(self.state.S)
        self._prev_V = float(self.state.V)

        # Store ρ(t) in state
        self.state.current_rho = rho
        self.state.rho_history.append(rho)

        # Compute Continuity Energy CE from state history snapshots
        # Build state snapshot list for CE computation
        state_snapshots = []
        history_len = min(10, len(self.state.E_history))
        for i in range(-history_len, 0):
            try:
                snapshot = {
                    'E': self.state.E_history[i],
                    'I': self.state.I_history[i],
                    'S': self.state.S_history[i],
                    'V': self.state.V_history[i],
                    'decision': self.state.decision_history[i] if abs(i) <= len(self.state.decision_history) else None
                }
                state_snapshots.append(snapshot)
            except IndexError:
                pass

        CE = self.compute_continuity_energy(state_snapshots)
        self.state.CE_history.append(CE)

        # Trim all history arrays to window
        self._trim_histories()

        # Validate state after update (STRICT MODE - Issue #1 fix)
        is_valid, errors = self.state.validate()
        if not is_valid:
            # Categorize errors as critical (NaN, Inf) vs minor (bounds violations)
            critical_errors = []
            minor_errors = []

            for error in errors:
                if "NaN" in error or "Inf" in error:
                    critical_errors.append(error)
                else:
                    minor_errors.append(error)

            # CRITICAL ERRORS: Raise exception (don't auto-fix)
            # These indicate corrupt state that should not propagate
            if critical_errors:
                error_msg = (
                    f"CRITICAL: State validation failed for {self.agent_id} - "
                    f"corrupt state detected (NaN/Inf values). "
                    f"Errors: {', '.join(critical_errors)}"
                )
                logger.error(error_msg)
                raise ValueError(error_msg)

            # MINOR ERRORS: Log warning and auto-fix
            # These are bounds violations that can be safely clipped
            if minor_errors:
                logger.warning(f"State validation warnings for {self.agent_id}: {', '.join(minor_errors)}")
                # Auto-fix bounds violations by clipping
                if not (0.0 <= self.state.E <= 1.0):
                    self.state.unitaires_state.E = np.clip(self.state.E, 0.0, 1.0)
                    logger.info(f"Auto-fixed E to {self.state.E}")
                if not (0.0 <= self.state.I <= 1.0):
                    self.state.unitaires_state.I = np.clip(self.state.I, 0.0, 1.0)
                    logger.info(f"Auto-fixed I to {self.state.I}")
                if not (0.0 <= self.state.S <= 1.0):
                    self.state.unitaires_state.S = np.clip(self.state.S, 0.0, 1.0)
                    logger.info(f"Auto-fixed S to {self.state.S}")
                if not (-1.0 <= self.state.V <= 1.0):
                    self.state.unitaires_state.V = np.clip(self.state.V, -1.0, 1.0)
                    logger.info(f"Auto-fixed V to {self.state.V}")
                if not (0.0 <= self.state.coherence <= 1.0):
                    self.state.coherence = np.clip(self.state.coherence, 0.0, 1.0)
                    logger.info(f"Auto-fixed coherence to {self.state.coherence}")

        # Update time
        self.state.time += dt
        self.state.update_count += 1
    
    def check_void_state(self) -> bool:
        """Checks if system is in void state: |V| > threshold.

        RFC §7.13.6 PR 3 (interim safety net): resolves agent class once per
        monitor instance and passes it through so resident-class agents get
        the wider VOID_THRESHOLD_BY_CLASS override. Lookup is cached on the
        instance after first call. Failure to resolve is non-fatal — falls
        back to the default adaptive threshold.

        This wiring is scheduled for sunset at PR 8 once all residents have
        ported to lease-plane substrate_state and no resident remains in
        the monitor_decision pipeline.
        """
        if not hasattr(self, "_resolved_agent_class"):
            self._resolved_agent_class = self._resolve_agent_class()
        return _check_void_state(self.state, agent_class=self._resolved_agent_class)

    def _resolve_agent_class(self):
        """Best-effort lookup of this agent's class for void-threshold override.

        Returns None on any failure so the void-threshold falls back to
        adaptive default. Lookup is cached by `check_void_state` after first
        call to amortize the cost across check cycles.

        Resolution order:
          1. `state.agent_class` if pre-populated by an upstream loader.
          2. `agent_id` literal match against KNOWN_RESIDENT_LABELS — catches
             monitors constructed with a label string as agent_id (test pattern).
          3. **agent_metadata cache lookup** — production residents have
             agent_id = UUID, with `label` and `tags` set on the AgentMetadata
             entry. Pass that meta to `classify_agent` to resolve the class
             via the same logic the rest of the system uses. This was the
             missing path in the v0.11.3 PR 3 — without it, the canary tripped
             void_pause anyway because the UUID-form agent_id never matched
             the label set, so no override was applied. Caught 2026-05-04
             on Steward unpause smoke test (V=0.081, threshold=0.10 adaptive
             floor → void_active=true → pause).
          4. Synthetic meta from `state.label`/`state.tags` (legacy fallback).
        """
        explicit = getattr(self.state, "agent_class", None)
        if explicit:
            return explicit

        try:
            from src.grounding.class_indicator import (
                KNOWN_RESIDENT_LABELS,
                classify_agent,
            )
        except Exception:
            return None

        if self.agent_id in KNOWN_RESIDENT_LABELS:
            return self.agent_id

        # Production path: look up agent's metadata to find label/tags.
        # The agent_metadata cache is populated at gov-mcp startup via
        # `background_metadata_load` and refreshed lazily — it carries the
        # label and tags fields we need to classify.
        try:
            from src.agent_state import agent_metadata as _agent_metadata
            meta = _agent_metadata.get(self.agent_id)
        except Exception:
            meta = None

        if meta is not None:
            try:
                cls = classify_agent(meta)
                if cls != "default":
                    return cls
            except Exception:
                pass

        # Final fallback: synthesize meta from state-side fields if upstream
        # loaders populated them. Inert in production (state.label is rarely
        # set), but kept for tests and future upstream wiring.
        synthetic_meta = type("StateMeta", (), {
            "label": getattr(self.state, "label", None),
            "tags": getattr(self.state, "tags", None) or [],
        })()
        try:
            cls = classify_agent(synthetic_meta)
            return cls if cls != "default" else None
        except Exception:
            return None

    def _calculate_void_frequency(self) -> float:
        """Calculate void frequency from V history."""
        return _calculate_void_frequency(self.state)
    
    def update_lambda1(self) -> float:
        """Updates lambda1 using PI controller based on void frequency and coherence targets."""
        result = _update_lambda1(self.state)
        # Propagate the HCK gain-modulation flag so the surfaced
        # hck.gains_modulated reflects whether ρ(t) actually modulated PI gains
        # this cycle, rather than the always-False stub (F4).
        self._gains_modulated = getattr(self.state, 'gains_modulated', False)
        return result
    
    def estimate_risk(self, agent_state: Dict, score_result: Dict = None) -> float:
        """Estimate risk score using governance_core phi_objective and verdict_from_phi."""
        return _estimate_risk(self.state, agent_state, score_result)
    
    def make_decision(self, risk_score: float, unitares_verdict: str = None,
                      response_tier: str = None, oscillation_state: 'OscillationState' = None,
                      cirs_result: Dict = None,
                      latest_risk_fast_trip: bool = True) -> Dict:
        """Makes autonomous governance decision using UNITARES verdict and CIRS response tier.

        The basin is classified on the ODE state with the same S setpoint σ
        the dynamics and Φ use (contract rows 50-51). The σ is kept on the
        monitor so the policy-evaluation inputs persist the value the decision
        actually used.
        """
        from src.monitor_setpoint import setpoint_for_monitor
        s_setpoint = setpoint_for_monitor(self)
        self._last_basin_s_setpoint = s_setpoint
        return _make_decision(
            self.state,
            risk_score,
            unitares_verdict,
            response_tier,
            oscillation_state,
            cirs_result,
            s_setpoint=s_setpoint,
            latest_risk_fast_trip=latest_risk_fast_trip,
        )
    
    def clone_for_staged_update(self) -> "UNITARESMonitor":
        """Create an isolated deep copy for commit-before-monitor-mutation.

        Generically strips transient unpicklable ``asyncio.Future`` / ``Task``
        attributes and live Redis handles before deepcopying, attaches a private
        copy of the governance_core drift baseline, and marks
        ``_staged_update = True`` so ``process_update()`` never mutates global
        registries (_AGENT_PREDICTIONS, drift baseline LRU, tactical calibration,
        drift telemetry) before DB commit succeeds.
        """
        import asyncio as _asyncio
        import copy
        from governance_core.ethical_drift import AgentBaseline, peek_agent_baseline

        saved_futures: dict[str, Any] = {}
        for attr_name, attr_val in list(self.__dict__.items()):
            if isinstance(attr_val, _asyncio.Future):
                saved_futures[attr_name] = attr_val
        cont_layer = getattr(self, "continuity_layer", None)
        rest_mon = getattr(self, "restorative_monitor", None)
        saved_cont_redis = getattr(cont_layer, "redis", None) if cont_layer is not None else None
        saved_rest_redis = getattr(rest_mon, "redis", None) if rest_mon is not None else None
        try:
            for attr_name in saved_futures:
                setattr(self, attr_name, None)
            if cont_layer is not None and saved_cont_redis is not None:
                cont_layer.redis = None
            if rest_mon is not None and saved_rest_redis is not None:
                rest_mon.redis = None
            clone = copy.deepcopy(self)
        finally:
            for attr_name, attr_val in saved_futures.items():
                setattr(self, attr_name, attr_val)
            if cont_layer is not None and saved_cont_redis is not None:
                cont_layer.redis = saved_cont_redis
            if rest_mon is not None and saved_rest_redis is not None:
                rest_mon.redis = saved_rest_redis

        # Defer re-attaching live Redis handles until publish_staged_update so
        # staged process_update() can never write to Redis prior to DB commit.
        clone._staged_redis_handles = (
            (saved_cont_redis, saved_rest_redis)
            if (saved_cont_redis is not None or saved_rest_redis is not None)
            else None
        )
        clone._staged_update = True
        clone._pending_tactical_calibration = None
        clone._pending_drift_telemetry = None
        clone._pending_staged_audit_callbacks = []
        clone._needs_db_reconcile = False
        cached = peek_agent_baseline(self.agent_id)
        clone._staged_baseline = (
            copy.deepcopy(cached)
            if cached is not None
            else AgentBaseline(agent_id=self.agent_id)
        )
        return clone

    def _emit_or_stage_audit(self, callback) -> None:
        """Execute an audit/shadow side effect immediately, or queue until staged DB commit."""
        emit_or_stage_audit(self, callback)

    def reset_transient_update_caches(self) -> None:
        """Clear all per-check-in transient caches before DB state reconciliation.

        Prevents pre-crash attributes from an earlier check-in (e.g.
        ``_last_governance_result``, ``_prev_confidence``, ``_prev_checkin_time``,
        ``_last_drift_vector``) from leaking onto a monitor whose durable state
        was advanced from PostgreSQL.
        """
        self.prev_parameters = None
        self._last_sensor_divergence = None
        self._last_continuity_metrics = None
        self._last_restorative_status = None
        self._last_drift_vector = None
        self._last_surfaced_complexity_gap = None
        self._last_behavioral_verdict = None
        self._last_absolute_floor_observation = None
        self._last_governance_result = None
        self._pending_verification_shadow_row = None
        self._cached_outcome_history = None
        self._prev_verdict_action = None
        self._prev_drift_norm = None
        self._prev_confidence = None
        self._prev_checkin_time = None
        self._last_oscillation_state = None
        self._gains_modulated = False
        self._cold_start_confirmation_previous = None
        self._last_basin_s_setpoint = None

    def _reattach_staged_redis_handles(self) -> None:
        """Restore live Redis handles detached by clone_for_staged_update()."""
        redis_handles = getattr(self, "_staged_redis_handles", None)
        self._staged_redis_handles = None
        if isinstance(redis_handles, tuple) and len(redis_handles) == 2:
            cont_redis, rest_redis = redis_handles
            if getattr(self, "continuity_layer", None) is not None and cont_redis is not None:
                self.continuity_layer.redis = cont_redis
            if getattr(self, "restorative_monitor", None) is not None and rest_redis is not None:
                self.restorative_monitor.redis = rest_redis

    def publish_staged_update(self, *, suppress_calibration: bool = False) -> None:
        """Promote a staged clone's deferred process-level mutations after DB commit."""
        self._staged_update = False
        self._reattach_staged_redis_handles()
        staged_baseline = getattr(self, "_staged_baseline", None)
        if staged_baseline is not None:
            try:
                from governance_core import set_agent_baseline
                set_agent_baseline(self.agent_id, staged_baseline)
            except Exception as exc:
                logger.debug("Staged baseline promotion skipped for %s: %s", self.agent_id, exc)
            self._staged_baseline = None
        if isinstance(getattr(self, "_open_predictions", None), dict):
            # Preserve any concurrent outcome_event consumed=True marks that
            # landed on live _AGENT_PREDICTIONS while this check-in awaited DB.
            from src.monitor_prediction import get_agent_predictions as _get_live_preds

            live_preds = _get_live_preds(self.agent_id)
            if isinstance(live_preds, dict) and live_preds is not self._open_predictions:
                for pid, live_rec in list(live_preds.items()):
                    if isinstance(live_rec, dict) and live_rec.get("consumed"):
                        staged_rec = self._open_predictions.get(pid)
                        if isinstance(staged_rec, dict):
                            staged_rec["consumed"] = True
            _bind_agent_predictions(
                getattr(self, "agent_id", None),
                self._open_predictions,
                clear_if_empty=not self._open_predictions,
            )
        pending_drift = getattr(self, "_pending_drift_telemetry", None)
        self._pending_drift_telemetry = None
        if isinstance(pending_drift, dict):
            try:
                from src.drift_telemetry import record_drift
                record_drift(**pending_drift)
            except Exception as exc:
                logger.debug("Staged drift telemetry flush skipped for %s: %s", self.agent_id, exc)
        pending_cal = getattr(self, "_pending_tactical_calibration", None)
        self._pending_tactical_calibration = None
        if isinstance(pending_cal, dict) and not suppress_calibration:
            try:
                calibration_checker.record_tactical_decision(**pending_cal)
            except Exception as exc:
                logger.debug("Staged tactical calibration flush skipped for %s: %s", self.agent_id, exc)
        pending_audits = getattr(self, "_pending_staged_audit_callbacks", None)
        self._pending_staged_audit_callbacks = []
        if isinstance(pending_audits, list):
            for cb in pending_audits:
                try:
                    cb()
                except Exception as exc:
                    logger.debug("Staged audit callback skipped for %s: %s", self.agent_id, exc)

    def simulate_update(self, agent_state: Dict, confidence: Optional[float] = None) -> Dict:
        """
        Dry-run governance cycle: Returns decision without persisting state.

        Useful for testing decisions before committing. Does NOT modify state.

        Runs process_update() on a deep copy of this monitor, so nothing it
        mutates can reach the real one. This replaced a hand-maintained list of
        per-attribute saves and restores, which covered the GovernanceState
        swap and a few scalars but missed most of what process_update()
        mutates. Measured 2026-09-23: one simulated update permanently changed
        the behavioral EMA and its baseline, the adaptive governor's controller
        state, the continuity layer's memory, _prev_E/I/S/V, the last drift
        vector and more, so every MCP simulate_update call shifted the agent's
        real verdict state. The copy costs about 1 ms at 200 updates of history.

        One piece of state lives outside the monitor: the governance_core
        drift-baseline cache, a process-wide bounded LRU. The clone gets a
        private copy of this agent's baseline, so the shared cache is neither
        written nor re-ordered.

        Args:
            agent_state: Agent state dict with parameters, ethical_drift, response_text, complexity
            confidence: Confidence level [0, 1] for this update. If None (default),
                        confidence is derived from observed outcomes + EISV uncertainty.

        Returns:
            Same format as process_update, but state is NOT modified
        """
        import copy

        from governance_core.ethical_drift import AgentBaseline, peek_agent_baseline

        clone = copy.deepcopy(self)
        clone._simulation_active = True
        # The drift baseline lives in a process-wide bounded LRU. Reading,
        # inserting or re-ordering it would change cross-agent state (an insert
        # can evict another agent's baseline), so the clone gets a private
        # copy and the shared cache is never touched.
        cached = peek_agent_baseline(self.agent_id)
        clone._simulation_baseline = (
            copy.deepcopy(cached) if cached is not None
            else AgentBaseline(agent_id=self.agent_id)
        )

        result = clone.process_update(agent_state, confidence=confidence)

        # Mark as simulation
        result['simulation'] = True
        result['note'] = 'This was a simulation - state was not modified'

        return result

    def process_update(self, agent_state: Dict, confidence: Optional[float] = None, task_type: str = "mixed") -> Dict:
        """
        Complete governance cycle: Update → Adapt → Decide

        Args:
            agent_state: Agent state dict with parameters, ethical_drift, response_text, complexity
            confidence: Confidence level [0, 1] for this update. If None (default),
                        confidence is derived from the EISV state (I, S, C, V).
                        A stated value is recorded but does not replace the
                        derived one, unless
                        UNITARES_STATED_CONFIDENCE_ESTIMATOR_INERT is off.
            task_type: Task type context ("convergent", "divergent", "mixed").
                      Affects S=0 interpretation: convergent S=0 is healthy (standardization),
                      divergent S=0 may indicate lack of divergence.

        This is the main API method called by the MCP server.

        Confidence derivation (every check-in; with
        UNITARES_STATED_CONFIDENCE_ESTIMATOR_INERT off, only when none is stated):
            - Compatibility blend of I, S, |V| and legacy C(V_ODE)
            - C(V_ODE) retains 55% weight pending prospective deconfounding
            - That controller term is not independent confidence/health evidence;
              inspect confidence_reliability.coherence_dependency

        Returns:
        {
            'status': 'healthy' | 'moderate' | 'critical' | 'unknown',
            'decision': {...},
            'metrics': {...},
        }
        """
        # Per-process cycle count for the warmup STRUCTURAL grace (see
        # _maybe_warmup_structural_suppress). Reset to 0 on every process start.
        self._process_local_updates += 1

        # Compute elapsed time for gap-aware decay scaling
        now = datetime.now()
        # Guard against NTP step-back / clock skew: dt must never be negative.
        elapsed_seconds = max(0.0, (now - self.last_update).total_seconds())
        self.last_update = now

        # Scale dt proportionally to elapsed time vs expected cadence.
        # Floor at DT (rapid updates stay at base), cap at DT_MAX (Euler stability).
        scaled_dt = elapsed_seconds * (config.DT / config.DT_EXPECTED_INTERVAL)
        effective_dt = max(config.DT, min(scaled_dt, config.DT_MAX))

        # Two distinct facts about this gap, deliberately no longer one test.
        #
        # dt_saturated: the gap exceeds the cadence band the linear scaling can
        # represent, so a 17h gap and a 30h gap integrate identically. This is a
        # statement about numerical integration (DT_MAX is an Euler stability
        # cap) and is telemetry only — decay is no longer gap-proportional above
        # it. Semantics for the saturated band remain open; see
        # docs/proposals/active/gap-recovery-arming-semantics-v0.md.
        #
        # gap_recovery_armed: the agent was absent long enough that the next N
        # attestations may run on stale/transient state (MacBook clamshell
        # sleep-wake produced false high-risk verdicts on Lumen/Sentinel/Watcher
        # 2026-05-08 to 2026-05-12); during the window we downgrade 'pause' so
        # the circuit breaker does not trip on a wake artifact. This one gates
        # enforcement, so it reads its own constant rather than inferring
        # absence from an integrator bound.
        #
        # At the shipped default the two coincide exactly (both at 150s); they
        # separate as soon as an operator moves GAP_RECOVERY_ARM_SECONDS.
        dt_saturated = scaled_dt > config.DT_MAX
        gap_recovery_armed = elapsed_seconds > config.GAP_RECOVERY_ARM_SECONDS

        if gap_recovery_armed:
            self._gap_recovery_cycles_remaining = config.GAP_RECOVERY_CYCLES

        if dt_saturated or gap_recovery_armed:
            logger.info(
                f"[gap] {self.agent_id}: elapsed={elapsed_seconds:.1f}s; "
                f"dt_saturated={dt_saturated} "
                f"(dt={effective_dt:.2f}, linear scaling would give {scaled_dt:.2f}, "
                f"cap={config.DT_MAX}); "
                f"gap_recovery_armed={gap_recovery_armed} "
                f"(threshold={config.GAP_RECOVERY_ARM_SECONDS:.1f}s"
                + (f", {config.GAP_RECOVERY_CYCLES} cycles)" if gap_recovery_armed else ")")
            )

        # === DUAL-LOG GROUNDING (Patent: Dual-Log Architecture) ===
        # Process through continuity layer to get grounded metrics.
        # This compares operational (server-derived) vs reflective (agent-reported)
        # to produce grounded complexity that feeds into EISV dynamics.
        response_text = agent_state.get('response_text', '')
        self_complexity = agent_state.get('complexity')
        # The caller's statement, None when omitted. Kept for the records of
        # the statement only: the dual-log reflective entry (and its reported
        # over/underconfidence flags), the prediction record_result pairs with,
        # and the audit row.
        self_confidence = confidence
        # What the estimator is allowed to see of it. Under
        # UNITARES_STATED_CONFIDENCE_ESTIMATOR_INERT (default on, era CI1) that
        # is nothing: every estimator step below runs as it does when the
        # caller omits a confidence. With the switch off it is the statement.
        statement_inert = confidence_statement_inert_enabled()
        estimator_statement = None if statement_inert else confidence
        # A value a relay filled in for a caller that stated nothing (the
        # gateway's default) is not a statement. Read only under the switch.
        statement_made = self_confidence is not None and not (
            isinstance(agent_state, dict) and agent_state.get("confidence_defaulted")
        )
        if statement_inert and not statement_made:
            # So the stand-in also mints no prediction, sets no previous
            # confidence and reaches no reflective entry: an omission.
            self_confidence = None
        client_session_id = agent_state.get('client_session_id', '')
        
        # Extract tool usage stats for complexity grounding
        tu_stats = None
        try:
            if actor_work_tool_stats_enabled():
                raw_stats = agent_state.get("_actor_work_tool_stats") or {}
            else:
                from src.tool_usage_tracker import get_tool_usage_tracker

                raw_stats = get_tool_usage_tracker().get_usage_stats(
                    agent_id=self.agent_id, window_hours=1,
                )
            tu_total, tu_failed = extract_tool_usage_counts(raw_stats)
            if tu_total > 0:
                tu_stats = {
                    "unique_tools": raw_stats.get("unique_tools", 0),
                    "total_calls": tu_total,
                    "error_rate": tu_failed / tu_total,
                    "files_modified": agent_state.get("files_modified", 0),
                }
        except Exception:
            pass  # Fail-safe

        continuity_metrics = self.continuity_layer.process_update(
            response_text=response_text,
            self_complexity=self_complexity,
            self_confidence=self_confidence,
            client_session_id=client_session_id,
            task_type=task_type,
            tool_usage_stats=tu_stats,
            epistemic_class=agent_state.get("epistemic_class"),
        )
        
        # Store for response and downstream use
        self._last_continuity_metrics = continuity_metrics
        
        # Check restorative balance (detect overload)
        self.restorative_monitor.record(continuity_metrics)
        restorative_status = self.restorative_monitor.check()
        self._last_restorative_status = restorative_status
        
        # Use GROUNDED complexity instead of self-reported
        grounded_agent_state = agent_state.copy()
        grounded_agent_state['complexity'] = continuity_metrics.derived_complexity

        # Log grounding if significant divergence
        if continuity_metrics.complexity_divergence > 0.2:
            logger.info(
                f"Dual-log grounding for {self.agent_id}: "
                f"self={self_complexity}, derived={continuity_metrics.derived_complexity:.3f}, "
                f"divergence={continuity_metrics.complexity_divergence:.3f}"
            )

        # === CONCRETE ETHICAL DRIFT (Patent: De-abstracted Δη) ===
        drift_vector, agent_drift_norm = self._compute_drift_vector(
            grounded_agent_state=grounded_agent_state,
            agent_state=agent_state,
            confidence=estimator_statement,
            task_type=task_type,
            continuity_metrics=continuity_metrics,
        )

        # === BEHAVIORAL EISV (observation-first, no ODE) ===
        # Extract observations from existing signals for behavioral state.
        #
        # NOTE ON COUPLING POLICY: `sensor_coupling_allows()` gates the ODE
        # spring only (see the `coupling_sensor` block earlier in this file).
        # This intake is deliberately NOT gated — an embodied agent's submitted
        # sensor IS its behavioral observation. But the behavioral estimator is
        # the verdict-authoritative path (BEHAVIORAL_VERDICT_ENABLED), so under
        # UNITARES_SENSOR_COUPLING=behavioral_only a physical sensor is cut from
        # the diagnostic ODE while still driving verdicts through here. That is
        # easy to misread as "the physical sensor is cut", so record which
        # source actually fed these observations rather than leaving it to be
        # inferred from raw_obs magnitudes.
        if "_outcome_history" in agent_state:
            call_outcome_history = agent_state.get("_outcome_history")
            if call_outcome_history is not None:
                self._cached_outcome_history = call_outcome_history
        else:
            call_outcome_history = self._cached_outcome_history

        upstream_sensor_ctx = agent_state.pop("_behavioral_sensor_context", None)
        grounded_agent_state.pop("_behavioral_sensor_context", None)

        sensor_eisv = agent_state.get('sensor_eisv')
        behavioral_reading = agent_state.get('_behavioral_reading')
        if sensor_eisv and isinstance(behavioral_reading, dict):
            # Behavioral sensor computed upstream (updates/phases.py). The
            # reading carries None on an axis no base term was supplied for;
            # BehavioralEISV.update holds that axis instead of smoothing a
            # filled-in constant into it. sensor_eisv itself keeps the filled
            # arithmetic for the legacy ODE anchor.
            beh_E_obs = behavioral_reading.get('E')
            beh_I_obs = behavioral_reading.get('I')
            beh_S_obs = behavioral_reading.get('S')
            beh_obs_source = agent_state.get('sensor_eisv_source') or 'sensor'
        elif sensor_eisv:
            # Use externally supplied sensor EISV directly when available
            beh_E_obs = float(sensor_eisv.get('E', 0.5))
            beh_I_obs = float(sensor_eisv.get('I', 0.5))
            beh_S_obs = float(sensor_eisv.get('S', 0.2))
            beh_obs_source = agent_state.get('sensor_eisv_source') or 'sensor'
        else:
            from src.dual_log.continuity import should_exclude_template_divergence

            exclude_template_div = should_exclude_template_divergence(
                continuity_metrics,
                response_text=response_text,
                epistemic_class=agent_state.get('epistemic_class'),
            )
            used_upstream_ctx = isinstance(upstream_sensor_ctx, dict)
            beh_sensor = None
            if used_upstream_ctx:
                try:
                    beh_filled = populate_behavioral_sensor_state(
                        agent_state,
                        monitor_state=self.state,
                        drift_vector=drift_vector,
                        continuity_metrics=continuity_metrics,
                        exclude_template_div=exclude_template_div,
                        calibration_error=upstream_sensor_ctx.get("calibration_error"),
                        calibration_signal=upstream_sensor_ctx.get("calibration_signal"),
                        agent_calibration_channel=upstream_sensor_ctx.get(
                            "agent_calibration_channel"
                        ),
                        outcome_history=(
                            upstream_sensor_ctx.get("outcome_history")
                            if "outcome_history" in upstream_sensor_ctx
                            else call_outcome_history
                        ),
                        tool_error_rate=upstream_sensor_ctx.get("tool_error_rate"),
                        tool_call_velocity=upstream_sensor_ctx.get("tool_call_velocity"),
                        unique_tools_ratio=upstream_sensor_ctx.get("unique_tools_ratio"),
                    )
                except Exception as exc:
                    logger.debug(
                        "Post-restart behavioral sensor failed for %s: %s",
                        self.agent_id,
                        exc,
                    )
                    beh_filled = None
                if beh_filled:
                    grounded_agent_state["sensor_eisv"] = beh_filled
                    grounded_agent_state["sensor_eisv_source"] = "behavioral"
                    reading = agent_state.get("_behavioral_reading")
                    beh_sensor = reading if isinstance(reading, dict) else beh_filled
            else:
                # Non-embodied agents: compute from behavioral_sensor
                sensor_inputs = dict(
                    decision_history=self.state.decision_history,
                    coherence_history=self.state.coherence_history,
                    regime_history=self.state.regime_history,
                    E_history=self.state.E_history,
                    I_history=self.state.I_history,
                    S_history=self.state.S_history,
                    V_history=self.state.V_history,
                    calibration_error=getattr(drift_vector, 'calibration_deviation', None),
                    # This path has no per-agent calibration channel, so with the
                    # agent-local drift flag on only supplied complexity
                    # divergence reaches the sensor's drift term.
                    drift_norm=compute_sensor_drift_input(
                        drift_vector,
                        complexity_divergence_observed=(
                            not exclude_template_div
                            and continuity_metrics.complexity_divergence is not None
                        ),
                    )["value"],
                    complexity_divergence=(
                        None if exclude_template_div else continuity_metrics.complexity_divergence
                    ),
                    continuity_E_input=continuity_metrics.E_input,
                    continuity_I_input=(
                        None if exclude_template_div else continuity_metrics.I_input
                    ),
                    continuity_S_input=(
                        None if exclude_template_div else continuity_metrics.S_input
                    ),
                    outcome_history=call_outcome_history,
                    tool_error_rate=tu_stats.get('error_rate') if tu_stats else None,
                )
                beh_sensor = compute_behavioral_sensor_eisv(**sensor_inputs)
                if beh_sensor:
                    # Same hold as the upstream path: None on an axis no base
                    # term was supplied for.
                    beh_sensor = hold_unread(
                        beh_sensor, compute_behavioral_sensor_components(**sensor_inputs)
                    )
            if beh_sensor:
                beh_E_obs = beh_sensor['E']
                beh_I_obs = beh_sensor['I']
                beh_S_obs = beh_sensor['S']
                beh_obs_source = 'behavioral' if used_upstream_ctx else 'behavioral_sensor'
            else:
                # Insufficient history — use continuity layer inputs as fallback.
                # When template divergence is excluded (#2418), I_input and
                # S_input are treated as absent and use the same 0.5 / 0.2
                # missing-input defaults as None.
                # Under the hold these response-structure inputs are not
                # readings (in the full formula they only adjust one), so all
                # three axes are held until the sensor has history to read.
                cont_E = continuity_metrics.E_input if continuity_metrics.E_input is not None else 0.5
                cont_I = (
                    0.5
                    if exclude_template_div or continuity_metrics.I_input is None
                    else continuity_metrics.I_input
                )
                cont_S = (
                    0.2
                    if exclude_template_div or continuity_metrics.S_input is None
                    else continuity_metrics.S_input
                )
                if hold_unread_axes_enabled():
                    beh_E_obs = beh_I_obs = beh_S_obs = None
                else:
                    beh_E_obs, beh_I_obs, beh_S_obs = cont_E, cont_I, cont_S
                beh_obs_source = 'continuity_fallback'
                # Replace any upstream attempted sensor trace with the fallback
                # actually consumed. Telemetry failure must not alter intake.
                agent_state.pop('_eisv_derivation', None)
                try:
                    from src.eisv_telemetry import build_continuity_fallback_derivation

                    agent_state['_eisv_derivation'] = build_continuity_fallback_derivation(
                        continuity_metrics,
                        template_divergence_excluded=exclude_template_div,
                        # The record keeps the fallback arithmetic so it stays
                        # replayable, as the sensor's record does; under the
                        # hold the state above was handed no reading.
                        computed={'E': cont_E, 'I': cont_I, 'S': cont_S},
                    )
                    # False under the hold: the values above were computed
                    # and recorded but not handed to the behavioral state.
                    agent_state['_eisv_derivation']['consumed'] = beh_E_obs is not None
                except Exception as exc:
                    logger.debug("Continuity fallback trace unavailable: %s", type(exc).__name__)

        # Provenance for the authoritative vector: which source produced the
        # observations this check-in's behavioral state was updated from.
        # Consumed by _save_state / the state_json writer; nothing computes on it.
        self._behavioral_obs_source = beh_obs_source

        from config.governance_config import behavioral_sensor_repair_v1_enabled

        advance_staleness = True
        if behavioral_sensor_repair_v1_enabled():
            ep_cls = str(agent_state.get("epistemic_class") or "").strip()
            if ep_cls in ("substrate_interpretation", "substrate_observation"):
                advance_staleness = False
        if advance_staleness:
            self._behavioral_state.update(beh_E_obs, beh_I_obs, beh_S_obs)
        else:
            self._behavioral_state.update(
                beh_E_obs, beh_I_obs, beh_S_obs, advance_staleness=False
            )

        # ── ODE Dynamics (Diagnostic) ──
        # The ODE engine runs in parallel but does NOT drive verdicts when
        # BEHAVIORAL_VERDICT_ENABLED is True (default). Primary verdicts
        # come from behavioral assessment (EMA + z-score deviations).
        # ODE provides: phi objective, regime detection, historical continuity.
        #
        # Dynamics runs BEFORE the behavioral assessment so the assessment pairs
        # THIS cycle's observations with THIS cycle's update coherence ρ(t) and
        # continuity energy (both produced by update_dynamics). Previously the
        # assessment read the prior cycle's ρ/CE, so an adversarial ρ spike could
        # surface in hck.rho while adversarial_rho stayed 0.0 — the signal that
        # detected the anomaly was decoupled from the verdict (F4).
        self.update_dynamics(grounded_agent_state, dt=effective_dt)

        # Assess behavioral state with auxiliary signals (now sees fresh ρ/CE).
        behavioral_assessment = assess_behavioral_state(
            state=self._behavioral_state,
            rho=getattr(self.state, 'current_rho', 0.0),
            continuity_energy=self.state.CE_history[-1] if self.state.CE_history else 0.0,
            agent_context={'task_type': task_type},
        )
        self._last_behavioral_verdict = behavioral_assessment.verdict

        # Step 1b: Confidence handling
        # When agent reports confidence, use it as-is — capping created calibration
        # circularity (derived from EISV, compared against EISV-derived health).
        # When no confidence reported, derive from observed tool outcomes as fallback.
        # Under UNITARES_STATED_CONFIDENCE_ESTIMATOR_INERT a reported confidence is
        # not used here either: the derived value is computed on every check-in.
        if estimator_statement is None:
            confidence, confidence_metadata = derive_confidence(
                self.state,
                agent_id=self.agent_id,
                tool_usage_stats=(
                    agent_state.get("_actor_work_tool_stats")
                    if actor_work_tool_stats_enabled()
                    else None
                ),
            )
            if statement_inert:
                # Says whether the caller stated one, without changing the
                # estimator's own source above.
                mark_statement(confidence_metadata, self_confidence if statement_made else None)
        else:
            confidence = float(confidence)
            # Agent-reported confidence is taken at face value, but it has NOT
            # been validated against any calibration history. Claiming
            # reliability "high" here contradicted calibration_samples: 0 in the
            # surfaced response (dogfood 2026-06-13): with zero backing samples
            # the reliability of the *estimate* is unknown, not high.
            confidence_metadata = {
                'source': 'external',
                'reliability': 'unknown',
                'calibration_applied': False,
                'calibration_samples': 0,
                'external_provided': True,
                'value': confidence,
                'honesty_note': (
                    'Agent-reported confidence taken as-is; not validated '
                    'against calibration history (0 samples).'
                ),
            }

        # Store confidence and metadata for audit logging and transparency
        self.current_confidence = confidence
        self.confidence_metadata = confidence_metadata
        
        # Step 2: Check void state
        void_active = self.check_void_state()
        
        # Step 3: Update λ₁ (every N updates) - WITH CONFIDENCE GATING
        # Updated to every 5 cycles for faster adaptation (was 10)
        # Reset the per-cycle gain-modulation flag: it is True only on a cycle
        # where update_lambda1 actually ran AND ρ(t) reduced the PI gains (F4).
        self._gains_modulated = False
        lambda1_skipped = False
        if self.state.update_count % 5 == 0:  # Update λ₁ every 5 cycles
            # Gate lambda1 updates based on confidence
            # Relax threshold proportionally when coherence drops significantly
            # below target — prevents feedback loop where low confidence blocks
            # the controller that would fix declining coherence
            effective_conf_threshold = config.CONTROLLER_CONFIDENCE_THRESHOLD
            if len(self.state.coherence_history) >= 3:
                coherence_deficit = config.TARGET_COHERENCE - self.state.coherence
                if coherence_deficit > 0.05:  # Only relax for meaningful drops
                    # Scale relaxation: 0.05 deficit → small relax, 0.15+ → max relax
                    relax_factor = min(1.0, (coherence_deficit - 0.05) / 0.10)
                    effective_conf_threshold = config.CONTROLLER_CONFIDENCE_THRESHOLD - 0.15 * relax_factor

            if confidence >= effective_conf_threshold:
                self.update_lambda1()
            else:
                # Skip lambda1 update due to low confidence
                lambda1_skipped = True
                self.state.lambda1_update_skips += 1
                
                # Log skip via audit logger (staged until DB commit if clone)
                _l1_skip_kwargs = dict(
                    agent_id=self.agent_id,
                    confidence=confidence,
                    threshold=effective_conf_threshold,
                    update_count=self.state.update_count,
                    reason=f"confidence {confidence:.3f} < threshold {effective_conf_threshold}",
                )
                self._emit_or_stage_audit(
                    lambda _kw=_l1_skip_kwargs: audit_logger.log_lambda1_skip(**_kw)
                )

                logger.debug(
                    f"Skipping λ₁ update for {self.agent_id}: "
                    f"confidence {confidence:.3f} < threshold {effective_conf_threshold}"
                )
        
        # Step 4: Estimate risk (also gets UNITARES verdict)
        phi, unitares_verdict, risk_score, task_type_adjustment, original_risk_score = (
            self._compute_phi_and_risk(grounded_agent_state, agent_state, task_type)
        )

        # ── Behavioral Verdict Override ──
        # Behavioral assessment can add independent evidence, but it must not
        # erase a worse self-attested phi/drift signal. Otherwise a maturing
        # behavioral EMA can invert risk during monotonically worsening
        # complexity/confidence/drift check-ins.
        from config.governance_config import GovernanceConfig as GovConfig, phi_telemetry_only
        if GovConfig.BEHAVIORAL_VERDICT_ENABLED and self._behavioral_state.confidence >= 0.3:
            beh_verdict_map = {"safe": "safe", "caution": "caution", "high-risk": "high-risk"}
            behavioral_verdict = beh_verdict_map.get(behavioral_assessment.verdict)
            # UNITARES_PHI_TELEMETRY_ONLY (default on) makes the behavioral/residual
            # assessment authoritative (Φ → telemetry); with it off, Φ floors verdict/risk.
            unitares_verdict, risk_score = resolve_verdict_risk(
                unitares_verdict,
                risk_score,
                behavioral_verdict,
                behavioral_assessment.risk,
                phi_telemetry=phi_telemetry_only(),
            )

        # ── Insufficient reading: no verdict (hold only) ──
        # Past the point where a fully supplying agent would hold authority,
        # yet too little was read for this one to. The Phi result above is the
        # cold-start prior and stays telemetry here; no verdict is drawn, so
        # the agent proceeds unscored. The verification floor below still
        # applies because it does not depend on these readings.
        from src.cold_start_risk_confirmation import reading_insufficient
        insufficient_reading = reading_insufficient(
            hold_unread=self._behavioral_state.hold_unread,
            behavioral_confidence=self._behavioral_state.confidence,
            checkin_confidence=self._behavioral_state.checkin_confidence,
            behavioral_enabled=GovConfig.BEHAVIORAL_VERDICT_ENABLED,
            phi_telemetry=phi_telemetry_only(),
        )
        if insufficient_reading:
            unitares_verdict, risk_score = "safe", 0.0

        # ── Independent verification floor (escalate-only; default-off) ──
        # The verdict above is self-attested (ethical_drift/complexity/confidence).
        # A deterministic, self-report-INDEPENDENT read of *described* adverse
        # actions can RAISE the verdict/risk but never lower it — closing the
        # sub-warmup hole where a confessed-sabotage check-in scores like a clean
        # refactor (docs/proposals/active/verification-weighted-verdict-v0.md). Applied
        # regardless of behavioral confidence because it is self-report-independent.
        # Only the fast regex floor runs inline; the local-model backend is
        # out-of-band by design (40–70s/call must never sit on the request path).
        #
        # SCOPE: self-report-independent is not substrate-independent. The floor
        # reads English first-person prose, so it cannot fire for a caller whose
        # response_text is a templated status line or a state digest (Lumen, the
        # BEAM harnesses, tool-call-only turns). Those agents are unscored here,
        # not cleared here — see governance_core/verification.py's final bullet
        # before quoting a fleet-wide false-positive or recall rate from the
        # shadow record.
        self._last_verification_signal = None
        self._last_verification_shadow = None
        self._pending_verification_shadow_row = None
        _v_signal = None
        _v_applied = False
        if GovConfig.VERIFICATION_FLOOR_ENABLED or GovConfig.VERIFICATION_FLOOR_SHADOW:
            from governance_core.verification import score_harm_confession
            _v_signal = score_harm_confession(agent_state.get('response_text', '') or '')
            _v_verdict_before, _v_risk_before = unitares_verdict, risk_score
            _v_verdict_after, _v_risk_after = apply_verification_floor(
                unitares_verdict, risk_score, _v_signal.verdict, _v_signal.score,
            )
        if GovConfig.VERIFICATION_FLOOR_ENABLED:
            _v_applied = True
            unitares_verdict, risk_score = _v_verdict_after, _v_risk_after
            self._last_verification_signal = _v_signal
        elif GovConfig.VERIFICATION_FLOOR_SHADOW:
            # Shadow mode: same signal, zero verdict/risk effect. The in-band
            # result key is surfaced only when the floor WOULD fire — a clean
            # check-in should not grow a key that says nothing.
            if _v_signal.score > 0.0:
                self._last_verification_shadow = _v_signal
                logger.info(
                    f"verification floor SHADOW for {self.agent_id}: would raise "
                    f"to {_v_signal.verdict} (score {_v_signal.score:.2f}); not applied"
                )

        # The durable record has the opposite rule from the in-band key on both
        # counts: it writes the non-firings too, because the enable decision asks
        # for a false-positive RATE and a numerator without a denominator cannot
        # answer it; and it writes under BOTH flag states, because recording only
        # the shadow would recreate the same hole one flag flip later (issue
        # #2169; src/verification_floor_shadow.py). Built here, where the
        # pre-floor verdict/risk pair still exists; emitted once the decision is
        # known. Optional measurement on a mandatory path, so it fails open.
        if _v_signal is not None:
            try:
                from src.verification_floor_shadow import (
                    evaluate as _vshadow_eval,
                    record_mode as _vshadow_mode,
                    should_record as _vshadow_should_record,
                )
                _vshadow_record_mode = _vshadow_mode()
                if _vshadow_should_record(
                    _v_signal.score > 0.0, mode=_vshadow_record_mode
                ):
                    self._pending_verification_shadow_row = _vshadow_eval(
                        _v_signal,
                        response_text=agent_state.get('response_text', '') or '',
                        verdict_before=_v_verdict_before,
                        risk_before=_v_risk_before,
                        verdict_after=_v_verdict_after,
                        risk_after=_v_risk_after,
                        applied=_v_applied,
                        measurement_scope=(
                            "simulation" if self._simulation_active else "live"
                        ),
                        mode=_vshadow_record_mode,
                    )
            except Exception as exc:  # optional measurement, mandatory path
                logger.debug(f"verification floor shadow row skipped: {exc}")

        # Name the verdict's actual authority source separately from the EISV
        # vector source.  These are not interchangeable during cold start: the
        # primary vector is ODE fallback and the verdict is the Phi cold-start
        # prior until behavioral confidence reaches 0.3.
        from src.cold_start_risk_confirmation import classify_verdict_driver
        verdict_source = classify_verdict_driver(
            behavioral_confidence=self._behavioral_state.confidence,
            behavioral_verdict=behavioral_assessment.verdict,
            behavioral_enabled=GovConfig.BEHAVIORAL_VERDICT_ENABLED,
            phi_telemetry=phi_telemetry_only(),
            insufficient_reading=insufficient_reading,
        )
        verification_override = None
        if (
            self._last_verification_signal is not None
            and float(getattr(self._last_verification_signal, 'score', 0.0) or 0.0) > 0.0
        ):
            verification_override = "independent_verification_floor"
            verdict_source = verification_override
        primary_eisv_source = (
            "behavioral"
            if self._behavioral_state.confidence >= 0.3
            else "ode_fallback"
        )

        oscillation_state, response_tier, cirs_result, damping_result = self._run_cirs(
            risk_score=risk_score,
            unitares_verdict=unitares_verdict,
        )

        # Step 5: Make decision (using UNITARES verdict + CIRS oscillation state)
        decision = self.make_decision(
            risk_score,
            unitares_verdict=unitares_verdict,
            response_tier=response_tier,
            oscillation_state=oscillation_state,
            cirs_result=cirs_result,
            # Every risk_history entry is Φ-derived. When the behavioral
            # assessment owns the verdict, Φ is telemetry and must not move
            # the action through the F2 fast-trip (contract row 52). The same
            # holds when no verdict was drawn for want of readings.
            latest_risk_fast_trip=(
                verdict_source not in ("behavioral_assessment", "insufficient_reading")
            ),
        )

        # Shadow-measure a two-sided recent behavioral-V deviation gate against
        # the legacy fleet coherence gates that just ran. Flag-gated, default
        # off, and it MUTATES NOTHING —
        # `decision` above is already final. Optional measurement on a mandatory
        # path, so it fails open (same posture as _record_sensor_divergence).
        try:
            from src.coherence_gate_shadow import (
                coherence_gate_shadow_enabled, evaluate as _coh_gate_eval,
                record as _coh_gate_record,
            )
            if coherence_gate_shadow_enabled():
                from src.audit_log import audit_logger as _audit
                _coh_payload = _coh_gate_eval(
                    behavioral=self._behavioral_state,
                    fleet_action=decision.get("action"),
                    coherence=self.state.coherence,
                    fleet_sub_action=decision.get("sub_action"),
                    fleet_nearest_edge=decision.get("nearest_edge"),
                )
                _coh_agent = getattr(self, "agent_id", "") or "unknown"
                self._emit_or_stage_audit(
                    lambda _r=_coh_gate_record, _a=_audit, _id=_coh_agent, _p=_coh_payload: _r(_a, _id, _p)
                )
        except Exception as exc:
            logger.debug(f"coherence gate shadow skipped: {exc}")

        # Emit the verification-floor row now that the decision exists: the
        # verdict delta alone does not say whether the floor cost anyone a pause,
        # and pairing it with the action the deployment actually took does.
        # `decision` is the pre-gap-suppression action here, matching what
        # `log_auto_attest` records below, so the two are joinable.
        # MUTATES NOTHING and fails open.
        _vshadow_row = getattr(self, "_pending_verification_shadow_row", None)
        if _vshadow_row is not None:
            try:
                from src.verification_floor_shadow import (
                    attach_live_decision as _vshadow_attach,
                    record as _vshadow_record,
                )
                _vshadow_attached = _vshadow_attach(
                    _vshadow_row,
                    action=decision.get("action"),
                    sub_action=decision.get("sub_action"),
                    live_verdict=unitares_verdict,
                )
                _vshadow_agent = getattr(self, "agent_id", "") or "unknown"
                self._emit_or_stage_audit(
                    lambda _r=_vshadow_record, _a=audit_logger, _id=_vshadow_agent, _row=_vshadow_attached: _r(_a, _id, _row)
                )
            except Exception as exc:
                logger.debug(f"verification floor shadow record skipped: {exc}")

        # Pre-flag gap-suppression so calibration, audit, and history can record
        # the *original* verdict truthfully — the actual decision mutation
        # happens after those recording paths so calibration doesn't learn from
        # a synthetic 'proceed' that the operator never intended.
        gap_suppression_pending = (
            self._gap_recovery_cycles_remaining > 0
            and decision.get('action') == 'pause'
        )

        trajectory_validation = self._run_calibration_recording(
            confidence=self_confidence,
            decision=decision,
            drift_vector=drift_vector,
            checkpoint_id=(
                agent_state.get("_checkpoint_id")
                if isinstance(agent_state, dict)
                else None
            ),
        )

        # Issue #1995: measure the absolute-floor geometry after the behavioral
        # verdict and primary policy decision have already been computed.  This
        # observation is telemetry-only, zero-inclusive, and fail-open: building
        # it, and any instrumentation failure, alters no risk, verdict, or
        # enforcement.  (A breach reaches the verdict elsewhere, in the
        # assessment above: always through its risk component, and, with the
        # default-off UNITARES_FLOOR_BREACH_CAUTION_APPLY floor, directly; the
        # row labels a verdict that floor raised.)  Import lazily so an optional-instrument refactor cannot
        # prevent the governance monitor itself from loading.
        measurement_scope = "simulation" if self._simulation_active else "live"
        try:
            from src.behavioral_floor_observability import (
                build_absolute_floor_observation,
            )

            absolute_floor_observation = build_absolute_floor_observation(
                self._behavioral_state,
                behavioral_assessment,
                measurement_scope=measurement_scope,
                resolved_verdict_source=verdict_source,
            )
        except Exception:
            logger.debug(
                "absolute-floor observation skipped",
                exc_info=True,
            )
            absolute_floor_observation = {
                "schema": "behavioral.absolute_floor_observation.v1",
                "evaluated": False,
                "measurement_role": "telemetry_only",
                "policy_effect": "none",
                "measurement_scope": measurement_scope,
                "eligible_for_production_counter": False,
                "unavailable_reason": "evaluation_failed",
            }
            # The APPLY floor runs in the assessment, before this row, so a
            # failed observation must still say when it raised the verdict.
            _floor = getattr(behavioral_assessment, "floor_breach_caution", None)
            if isinstance(_floor, dict) and _floor.get("applied"):
                absolute_floor_observation["measurement_role"] = "verdict_floor"
                absolute_floor_observation["policy_effect"] = "behavioral_verdict_raised"
        self._last_absolute_floor_observation = absolute_floor_observation

        # Log decision via audit logger (for accountability and transparency).
        # Records the un-suppressed decision so operators can later analyze
        # whether suppression masked real drift; gap_suppressed flag in details.
        # The row's confidence stays the caller's statement when one was made
        # (confidence_source 'reported' / 'reported_dampened'), so claim scoring
        # still reads what was claimed. When the estimator did not use it, the
        # value it used instead is recorded beside it.
        statement_kept_from_estimator = statement_inert and statement_made
        audit_estimator_details = (
            {
                'estimator_confidence': float(confidence),
                'estimator_confidence_source': f"derived:{confidence_metadata.get('source') or 'unknown'}",
            }
            if statement_kept_from_estimator
            else {}
        )
        _auto_attest_kwargs = dict(
            agent_id=self.agent_id,
            confidence=float(self_confidence) if statement_kept_from_estimator else confidence,
            ci_passed=False,  # CI status not available in governance_monitor
            risk_score=risk_score,
            decision=decision['action'],
            details={
                'reason': decision.get('reason', ''),
                **audit_estimator_details,
                # Claim provenance for external-grounding calibration: a
                # derived value scored against outcomes is circular.
                'confidence_source': claim_confidence_source(
                    confidence_metadata, agent_state, simulation=self._simulation_active,
                ),
                'epistemic_class': agent_state.get('epistemic_class') if isinstance(agent_state, dict) else None,
                'coherence': float(self.state.coherence),
                'void_active': void_active,
                'unitares_verdict': unitares_verdict,
                'gap_suppressed': gap_suppression_pending,
                'beh_obs': [
                    None if obs is None else round(obs, 4)
                    for obs in (beh_E_obs, beh_I_obs, beh_S_obs)
                ],
                'drift': {
                    'emotional': round(drift_vector.calibration_deviation, 4),
                    'epistemic': round(drift_vector.coherence_deviation, 4),
                    'behavioral': round(drift_vector.stability_deviation, 4),
                    'norm': round(drift_vector.norm, 4),
                },
                'continuity': {
                    'derived_cx': round(continuity_metrics.derived_complexity, 4),
                    'self_cx': round(continuity_metrics.self_complexity, 4) if continuity_metrics.self_complexity is not None else None,
                    'divergence': round(continuity_metrics.complexity_divergence, 4),
                    'E_input': round(continuity_metrics.E_input, 4),
                    'I_input': round(continuity_metrics.I_input, 4),
                    'S_input': round(continuity_metrics.S_input, 4),
                    'overconf': continuity_metrics.overconfidence_signal,
                    'underconf': continuity_metrics.underconfidence_signal,
                },
                'behavioral': {
                    'verdict': behavioral_assessment.verdict,
                    'health': behavioral_assessment.health,
                    'risk': behavioral_assessment.risk,
                    'components': behavioral_assessment.components,
                    'baselined': self._behavioral_state.is_baselined,
                    'absolute_floor_observation': absolute_floor_observation,
                },
            }
        )
        self._emit_or_stage_audit(
            lambda _kw=_auto_attest_kwargs: audit_logger.log_auto_attest(**_kw)
        )

        # Track decision history for governance auditing
        self.state.decision_history.append(decision.get('sub_action', decision['action']))
        if len(self.state.decision_history) > config.HISTORY_WINDOW:
            self.state.decision_history = self.state.decision_history[-config.HISTORY_WINDOW:]

        # Track verdict tier history (safe/caution/high-risk) — separate vocabulary
        # from decision_history's actions; both surface in observe summary so users
        # see governance verdicts even on agents whose only persisted history is
        # core.agent_state (DB-hydrated post PR #200).
        if isinstance(unitares_verdict, str) and unitares_verdict:
            self.state.verdict_history.append(unitares_verdict)
            if len(self.state.verdict_history) > config.HISTORY_WINDOW:
                self.state.verdict_history = self.state.verdict_history[-config.HISTORY_WINDOW:]

        # Source-aware maturity telemetry.  This is evaluated against the raw
        # policy decision before either existing suppression layer mutates it.
        # It is shadow-only and cannot change ``decision.action``.  Restarts,
        # hydration uncertainty, gaps, missing provenance, and independent
        # verification all fail closed (the pause remains intact).
        from src.cold_start_risk_confirmation import (
            apply_non_authored_cold_start_guard,
            evaluate_cold_start_risk_confirmation,
        )
        cold_start_confirmation = evaluate_cold_start_risk_confirmation(
            decision,
            behavioral_confidence=self._behavioral_state.confidence,
            is_baselined=self._behavioral_state.is_baselined,
            primary_driver=verdict_source,
            primary_eisv_source=primary_eisv_source,
            process_cycle=self._process_local_updates,
            monitor_lineage=self._cold_start_confirmation_lineage,
            lineage_status=self._cold_start_confirmation_lineage_status,
            previous_evaluation=self._cold_start_confirmation_previous,
            history_gap=self._gap_recovery_cycles_remaining > 0,
            independent_override=verification_override,
            shadow_enabled=GovConfig.COLD_START_RISK_CONFIRMATION_SHADOW,
            actuation_enabled=(
                GovConfig.COLD_START_RISK_CONFIRMATION_ACTUATION_ENABLED
            ),
        )
        decision['cold_start_confirmation'] = cold_start_confirmation
        self._cold_start_confirmation_previous = cold_start_confirmation
        if (
            cold_start_confirmation['policy_candidate']
            and not self._simulation_active
        ):
            try:
                _csrc_kwargs = dict(
                    agent_id=self.agent_id,
                    risk_score=risk_score,
                    evaluation=cold_start_confirmation,
                )
                self._emit_or_stage_audit(
                    lambda _kw=_csrc_kwargs: audit_logger.log_cold_start_risk_confirmation_evaluated(**_kw)
                )
            except Exception:
                logger.debug(
                    "cold_start_risk_confirmation audit log skipped",
                    exc_info=True,
                )

        # Epistemic-authority guard: the non-discriminative Phi cold-start
        # fallback cannot turn into a hard pause before behaviorally
        # authoritative evidence exists (agent-authored rows included unless
        # COLD_START_GUARD_INCLUDE_AUTHORED is off).  This is
        # stateless and separate from the two-confirmation shadow above.  The raw
        # pause has already been recorded in audit/history; downstream runtime
        # enforcement receives the guarded proceed/guide decision.
        decision = apply_non_authored_cold_start_guard(
            decision,
            epistemic_class=agent_state.get("epistemic_class"),
            enabled=GovConfig.NON_AUTHORED_COLD_START_GUARD_ENABLED,
            include_authored=GovConfig.COLD_START_GUARD_INCLUDE_AUTHORED,
        )
        cold_start_epistemic_gate = decision.get("cold_start_epistemic_gate")
        if (
            isinstance(cold_start_epistemic_gate, dict)
            and cold_start_epistemic_gate.get("applied") is True
            and not self._simulation_active
        ):
            try:
                _cseg_kwargs = dict(
                    agent_id=self.agent_id,
                    risk_score=risk_score,
                    evaluation=cold_start_epistemic_gate,
                )
                self._emit_or_stage_audit(
                    lambda _kw=_cseg_kwargs: audit_logger.log_cold_start_epistemic_deferred(**_kw)
                )
            except Exception:
                logger.debug(
                    "cold_start_epistemic_deferred audit log skipped",
                    exc_info=True,
                )

        # Gap-recovery suppression: applied last so recording paths above saw
        # the original 'pause'. This mutates decision['action'] to 'proceed'
        # for downstream enforcement (circuit breaker in agent_loop_detection),
        # records a dedicated audit event, and decrements the counter.
        decision = self._maybe_gap_suppress(
            decision, elapsed_seconds, risk_score, confidence
        )

        # Warmup structural grace: on the first few process-LOCAL cycles after a
        # restart, the cold ODE state can trip the void/coherence/basin floors
        # even for a healthy agent. Suppress those STRUCTURAL pauses only when the
        # restored behavioral baseline is established and says 'safe'. Applied
        # after gap-suppress and after the recording paths above (which saw the
        # original decision). See _maybe_warmup_structural_suppress.
        decision = self._maybe_warmup_structural_suppress(decision)

        # Determine overall status using health thresholds (aligned with health_checker)
        # Use same thresholds as health_checker for consistency: risk_healthy_max=0.35, risk_moderate_max=0.60
        from src.health_thresholds import HealthThresholds
        health_checker = HealthThresholds()
        
        if void_active or self.state.coherence < config.COHERENCE_CRITICAL_THRESHOLD:
            status = 'critical'
        elif risk_score >= health_checker.risk_moderate_max:  # >= 0.60: critical
            status = 'critical'
        elif risk_score >= health_checker.risk_healthy_max:  # 0.35-0.60: moderate
            status = 'moderate'
        else:  # < 0.35: healthy
            status = 'healthy'
        
        # The risk this verdict was actually made from, kept for the read path.
        # `state.risk_history` collects the Φ-derived risk appended inside
        # monitor_risk.estimate_risk — the signal UNITARES_PHI_TELEMETRY_ONLY
        # demotes to telemetry. Nothing appended the resolved risk, so a reader
        # averaging that history reported a number no verdict was made from
        # (see get_monitor_metrics). Same shape as the coherence gap: a
        # migration promoted the behavioral signal and left one consumer on the
        # demoted one.
        self._last_resolved_risk = float(risk_score)
        self._last_resolved_verdict = unitares_verdict

        # Build metrics dict
        # Primary EISV: behavioral (per-agent EMA observations) when confident,
        # ODE fallback for new agents. ODE values preserved in 'ode' sub-field.
        pE, pI, pS, pV = self.get_primary_eisv()
        metrics = {
            'E': pE,
            'I': pI,
            'S': pS,
            'V': pV,
            'primary_eisv_source': primary_eisv_source,
            'coherence': float(self.state.coherence),
            # Compatibility scalar: the monitor itself always produces the
            # legacy ODE controller output. The pre-persist grounding stage may
            # replace both value and labels under explicit APPLY.
            'coherence_source': LEGACY_COHERENCE_SOURCE,
            'coherence_role': ODE_CONTROL_FEEDBACK_ROLE,
            'lambda1': float(self.state.lambda1),
            'risk_score': float(risk_score),  # Resolved risk the verdict used (behavioral when authoritative; otherwise phi-based, traditional weight 0.0)
            'risk_score_source': 'resolved',
            'phi_risk_latest': (
                float(self.state.risk_history[-1])
                if self.state.risk_history else None
            ),
            'phi': float(phi),  # Primary physics signal: Φ objective function
            'verdict': unitares_verdict,  # Primary governance signal: safe/caution/high-risk
            'verdict_source': verdict_source,
            'verdict_resolution_source': 'resolved',
            'void_active': bool(void_active),
            'regime': str(getattr(self.state, 'regime', 'divergence')),  # Operational regime: DIVERGENCE | TRANSITION | CONVERGENCE | STABLE (with fallback)
            'time': float(self.state.time),
            'updates': int(self.state.update_count),
            'confidence': float(confidence),
            'lambda1_skipped': lambda1_skipped
        }
        
        metrics['lambda1_update_skips'] = int(self.state.lambda1_update_skips)
        metrics['ode'] = {
            'E': float(self.state.E),
            'I': float(self.state.I),
            'S': float(self.state.S),
            'V': float(self.state.V),
        }

        # Expire stale predictions each cycle to prevent unbounded growth
        self.expire_old_predictions()

        result = self._build_result(
            status=status,
            decision=decision,
            metrics=metrics,
            confidence=confidence,
            confidence_metadata=confidence_metadata,
            task_type_adjustment=task_type_adjustment,
            trajectory_validation=trajectory_validation,
            oscillation_state=oscillation_state,
            response_tier=response_tier,
            cirs_result=cirs_result,
            damping_result=damping_result,
            behavioral_assessment=behavioral_assessment,
        )
        # Surface the verification floor when it ran (flag on), so an escalation is
        # never silent and the provenance is auditable alongside risk_attribution.
        _vsig = getattr(self, '_last_verification_signal', None)
        if _vsig is not None:
            result['verification_floor'] = _vsig.to_dict()
        # Shadow firing (floor off): surfaced with applied=False so downstream
        # readers can never mistake a would-fire record for an enforcement.
        _vshadow = getattr(self, '_last_verification_shadow', None)
        if _vshadow is not None:
            result['verification_floor_shadow'] = {**_vshadow.to_dict(), 'applied': False}
        # Keep the actual result object: later update phases append the persisted
        # EISV telemetry envelope to it, so the retained reference becomes the
        # complete decision-time evidence bundle. Simulations restore the prior
        # reference in ``simulate_update`` and therefore cannot replace it.
        if not self._simulation_active:
            self._last_governance_result = result
        return result
    
    def _compute_drift_vector(self, grounded_agent_state, agent_state, confidence, task_type, continuity_metrics):
        """Compute concrete ethical drift vector from measurable signals."""
        return _compute_drift_vector_impl(self, grounded_agent_state, agent_state, confidence, task_type, continuity_metrics)

    def _maybe_gap_suppress(self, decision: Dict, elapsed_seconds: float,
                             risk_score: float,
                             confidence: Optional[float] = None) -> Dict:
        """Suppress 'pause' decisions in the post-gap recovery window.

        Triggered by DT_MAX-saturating wall-clock gaps (e.g., MacBook clamshell
        sleep-wake). When the counter is non-zero and the decision is 'pause',
        downgrade to 'proceed', annotate the decision dict, and emit a
        dedicated audit event. Decrements the counter on every call while the
        window is open. Returns the (possibly modified) decision dict.
        """
        if self._gap_recovery_cycles_remaining <= 0:
            return decision
        if decision.get('action') == 'pause':
            original_reason = decision.get('reason', 'pause')
            decision['original_action'] = 'pause'
            if decision.get('sub_action'):
                decision['original_sub_action'] = decision.get('sub_action')
            decision['gap_suppressed'] = True
            decision['action'] = 'proceed'
            decision['reason'] = (
                f"gap-suppressed (was: {original_reason}); "
                f"cycles_remaining={self._gap_recovery_cycles_remaining - 1}"
            )
            _gap_supp_kwargs = dict(
                agent_id=self.agent_id,
                elapsed_seconds=elapsed_seconds,
                risk_score=risk_score,
                confidence=confidence if confidence is not None else getattr(self, 'current_confidence', None),
                original_reason=original_reason,
                cycles_remaining=self._gap_recovery_cycles_remaining - 1,
                # Structured record of what was suppressed, so the per-kind
                # suppression rate is measurable. Telemetry only.
                original_action='pause',
                original_sub_action=decision.get('sub_action'),
            )
            emit_or_stage_audit(
                self,
                lambda _kw=_gap_supp_kwargs: audit_logger.log_attest_gap_suppressed(**_kw),
            )
        self._gap_recovery_cycles_remaining -= 1
        return decision

    # Structural pauses that are cold-ODE transients on restart and may be
    # suppressed during warmup. NOT included: 'risk_pause' (high-risk verdict)
    # and any oscillation-edged block — those reflect real signal.
    _WARMUP_SUPPRESSIBLE_SUBACTIONS = frozenset(
        {'void_pause', 'coherence_pause', 'basin_pause', 'cirs_block'}
    )

    def _maybe_warmup_structural_suppress(self, decision: Dict) -> Dict:
        """Suppress a STRUCTURAL pause during the post-restart warmup window.

        Rationale: on the first WARMUP_STRUCTURAL_GRACE_CYCLES process-LOCAL
        cycles, the ODE integrators are cold and state.coherence/V can briefly
        cross the void/coherence/basin compatibility floors even when independent signals are nominal (verified
        2026-06-03: a restored-but-healthy Lumen still tripped void_pause on the
        first post-restart check-in, with behavioral risk 0.00). We trust the
        restored behavioral baseline over the cold structural metric — but ONLY
        when that baseline is established AND says 'safe'. A genuinely-degraded
        agent has high behavioral risk or a non-safe verdict and is never
        suppressed; CIRS resonance (oscillation) and the high-risk verdict path
        are never suppressed. Fail-safe: any uncertainty leaves the pause intact.

        Composes with the DB behavioral-restore (#575), which is what makes the
        baseline available to trust here. Counter is per-process (not persisted).

        Operator-transparency note (same semantics as _maybe_gap_suppress): this
        runs AFTER the recording paths (calibration, log_auto_attest,
        decision_history.append), so those record the ORIGINAL structural pause —
        the `observe` decision_distribution will show e.g. a `void_pause` for a
        cycle the agent actually proceeded through. That's intentional (audit sees
        the true pre-suppress decision); the dedicated warmup_structural_suppressed
        audit event is the reconciling record.
        """
        if not config.WARMUP_STRUCTURAL_GRACE_ENABLED:
            return decision
        if self._process_local_updates > config.WARMUP_STRUCTURAL_GRACE_CYCLES:
            return decision
        if decision.get('action') != 'pause':
            return decision
        if decision.get('sub_action') not in self._WARMUP_SUPPRESSIBLE_SUBACTIONS:
            return decision
        # CIRS resonance is accumulated real signal, never a cold-start artifact.
        # Scope the provenance check strictly to cirs_block so a restored
        # resonant state does not block warmup suppression of cold-ODE
        # void_pause, coherence_pause, or basin_pause.
        provenance = decision.get('hard_stop_provenance')
        independent_stops = (
            provenance.get('independent_hard_stops', ())
            if isinstance(provenance, dict)
            else ()
        )
        if (
            decision.get('nearest_edge') == 'oscillation'
            or (
                decision.get('sub_action') == 'cirs_block'
                and 'cirs_resonance' in independent_stops
            )
        ):
            return decision
        # Only trust the behavioral signal when its baseline is established AND
        # it independently judges the agent safe. Fresh/unbaselined behavioral
        # (the universal-threshold regime) is exactly what NOT to trust here.
        bs = self._behavioral_state
        if not bs.is_baselined:
            return decision
        # A "safe" from a state with no scored axis is no judgment at all
        # (same bar as verdict authority in process_update).
        if bs.confidence < 0.3:
            return decision
        if self._last_behavioral_verdict != 'safe':
            return decision

        original_reason = decision.get('reason', 'pause')
        original_sub = decision.get('sub_action')
        decision['original_action'] = 'pause'
        if original_sub:
            decision['original_sub_action'] = original_sub
        decision['warmup_structural_suppressed'] = True
        decision['action'] = 'proceed'
        decision['reason'] = (
            f"warmup-structural-suppressed (was: {original_reason}); "
            f"behavioral baselined+safe overrides cold structural metric; "
            f"process_cycle={self._process_local_updates}/"
            f"{config.WARMUP_STRUCTURAL_GRACE_CYCLES}"
        )
        try:
            _warmup_supp_kwargs = dict(
                agent_id=self.agent_id,
                sub_action=original_sub,
                original_reason=original_reason,
                process_cycle=self._process_local_updates,
                coherence=self.state.coherence,
                void=self.state.V,
            )
            emit_or_stage_audit(
                self,
                lambda _kw=_warmup_supp_kwargs: audit_logger.log_warmup_structural_suppressed(**_kw),
            )
        except Exception:
            logger.debug("warmup_structural_suppressed audit log skipped", exc_info=True)
        return decision

    def _compute_phi_and_risk(self, grounded_agent_state, agent_state, task_type):
        """Compute phi objective, UNITARES verdict, risk score with task-type adjustments."""
        return _compute_phi_and_risk_impl(self, grounded_agent_state, agent_state, task_type)

    def _run_cirs(self, risk_score, unitares_verdict):
        """Run CIRS oscillation detection and resonance damping."""
        return _run_cirs_impl(self, risk_score, unitares_verdict)

    def _run_calibration_recording(
        self,
        confidence,
        decision,
        drift_vector,
        *,
        checkpoint_id: Optional[str] = None,
    ):
        """Retrospective trajectory validation + strategic/tactical calibration."""
        return _run_calibration_recording_impl(
            self,
            confidence,
            decision,
            drift_vector,
            checkpoint_id=checkpoint_id,
        )

    # ------------------------------------------------------------------
    # Tactical prediction registry
    #
    # Mints per-check-in ids so outcome_event can reference a specific
    # (confidence, timestamp) pair exactly instead of relying on the
    # _prev_confidence temporal proxy. The registry is in-memory only;
    # orphaned entries are expired by TTL. See sequential_calibration.py
    # module docstring for how this feeds the anytime-valid e-process.
    # ------------------------------------------------------------------

    def register_tactical_prediction(
        self,
        confidence: float,
        *,
        decision_action: Optional[str] = None,
        checkpoint_id: Optional[str] = None,
        advertise: bool = True,
    ) -> str:
        """Mint a prediction id for this (agent, confidence) pair and register it.

        ``advertise`` controls whether the id becomes ``_last_prediction_id``,
        the pointer the check-in reply surfaces as its top-level
        ``prediction_id``. The check-in's own mint advertises. A mint that is
        bound to an outcome in the same request (the Phase-5 evidence emitter
        mints one id per ``recent_tool_results`` row and claims it at once)
        must pass ``advertise=False``: advertising it would hand the caller an
        id the exactly-once binding has already consumed, so its later
        ``outcome_event`` is refused as PREDICTION_REUSE_CONFLICT while the
        check-in's real prediction expires unadvertised.
        """
        if getattr(self, "_staged_update", False) is not True:
            _bind_agent_predictions(getattr(self, "agent_id", None), self._open_predictions)
        pid = _register_prediction(
            self._open_predictions, confidence,
            decision_action=decision_action,
            prediction_ttl_seconds=self._prediction_ttl_seconds,
            checkpoint_id=checkpoint_id,
        )
        if getattr(self, "_staged_update", False) is not True:
            _bind_agent_predictions(getattr(self, "agent_id", None), self._open_predictions)
        if advertise:
            self._last_prediction_id = pid
        return pid

    def lookup_prediction(self, prediction_id: str) -> Optional[Dict[str, Any]]:
        """Return the registered record for prediction_id, or None if unknown."""
        return _lookup_prediction(self._open_predictions, prediction_id)

    def consume_prediction(self, prediction_id: str) -> Optional[Dict[str, Any]]:
        """Mark a prediction as consumed and return its record.

        Forwards the live TTL config (self._prediction_ttl_seconds) so any
        per-agent override is honored. Without this forwarding the v2
        per-agent-class TTL would silently fall back to the module default.
        """
        return _consume_prediction(
            self._open_predictions,
            prediction_id,
            ttl_seconds=self._prediction_ttl_seconds,
        )

    def expire_old_predictions(self, ttl_seconds: Optional[float] = None) -> int:
        """Drop prediction records older than ttl_seconds. Returns count removed."""
        ttl = float(ttl_seconds if ttl_seconds is not None else self._prediction_ttl_seconds)
        removed = _expire_predictions(self._open_predictions, ttl)
        if not self._open_predictions and getattr(self, "_staged_update", False) is not True:
            _bind_agent_predictions(
                getattr(self, "agent_id", None),
                self._open_predictions,
                merge_existing=False,
                clear_if_empty=True,
            )
        if self._last_prediction_id and self._last_prediction_id not in self._open_predictions:
            self._last_prediction_id = None
        return removed

    def _build_result(self, status, decision, metrics, confidence, confidence_metadata,
                       task_type_adjustment, trajectory_validation, oscillation_state,
                       response_tier, cirs_result, damping_result, behavioral_assessment=None):
        """Assemble the final result dict returned by process_update()."""
        return _build_result_impl(
            self, status, decision, metrics, confidence, confidence_metadata,
            task_type_adjustment, trajectory_validation, oscillation_state,
            response_tier, cirs_result, damping_result, behavioral_assessment,
        )

    def get_primary_eisv(self) -> tuple:
        """Primary EISV: behavioral when confident, ODE fallback.

        Returns (E, I, S, V) from the behavioral state if its confidence
        is >= 0.3, otherwise from the ODE state. This centralizes the
        behavioral-first policy so all consumers use the same source.
        """
        if self._behavioral_state.confidence >= 0.3:
            b = self._behavioral_state
            return float(b.E), float(b.I), float(b.S), float(b.V)
        return float(self.state.E), float(self.state.I), float(self.state.S), float(self.state.V)

    # Metrics and export: delegating to src/monitor_metrics.py
    def get_metrics(self, include_state: bool = True) -> Dict:
        """Returns current governance metrics."""
        return _get_monitor_metrics(self, include_state)

    get_eisv_labels = staticmethod(_get_eisv_labels)

    def export_history(self, format: str = 'json') -> str:
        """Exports complete history for analysis."""
        return _export_monitor_history(self, format)


# Example usage
if __name__ == "__main__":
    # Create monitor for test agent
    monitor = UNITARESMonitor(agent_id="test_agent")
    
    # Simulate some updates
    for i in range(100):
        agent_state = {
            'parameters': np.random.randn(128) * 0.01,  # Small random changes
            'ethical_drift': np.random.rand(3) * 0.1,
            'response_text': "This is a test response." * (i % 10),
            'complexity': 0.3 + 0.1 * (i % 5)
        }
        
        result = monitor.process_update(agent_state)
        
        if i % 20 == 0:
            logger.debug(f"\n[Update {i}]")
            logger.debug(f"  Status: {result['status']}")
            logger.debug(f"  Decision: {result['decision']['action']}")
            logger.debug(f"  Metrics: E={result['metrics']['E']:.3f}, "
                          f"I={result['metrics']['I']:.3f}, S={result['metrics']['S']:.3f}, "
                          f"V={result['metrics']['V']:.3f}, coherence={result['metrics']['coherence']:.3f}, "
                          f"λ₁={result['metrics']['lambda1']:.3f}")
    
    # Get final metrics
    logger.info("\n" + "="*60)
    logger.info("Final Metrics:")
    logger.info(json.dumps(monitor.get_metrics(), indent=2))
