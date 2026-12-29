"""
UNITARES Governance Framework v1.0 - Configuration
All concrete decision points implemented - no placeholders!
"""

from dataclasses import dataclass
from typing import ClassVar, Dict, Tuple, Optional, List
class _LazyNumpy:
    def __getattr__(self, name):
        import numpy
        return getattr(numpy, name)
np = _LazyNumpy()

import logging
import os

logger = logging.getLogger(__name__)


# =================================================================
# Basin Region Definitions
# =================================================================
# Basins are named regions in EISV + coherence + risk state space.
# They replace qualitative labels with well-defined geometric regions
# that drive state-machine transitions (proceed/guide/pause/dialectic).
#
# Classification order: LOW checked first (any critical breach),
# then HIGH (all dimensions healthy), then BOUNDARY (everything else).

@dataclass(frozen=True)
class BasinRegion:
    """A named region in governance state space with explicit bounds.

    HIGH is conjunctive (all bounds must hold).
    LOW is disjunctive (any single breach triggers it) — see classify_basin().
    BOUNDARY is the complement (neither HIGH nor LOW).
    """
    name: str
    # EISV bounds
    E_min: float = 0.0
    I_min: float = 0.0
    S_max: float = 1.0       # upper bound (lower S is better)
    V_abs_max: float = 1.0   # upper bound on |V|
    # Derived-metric bounds
    coherence_min: float = 0.0
    risk_max: float = 1.0    # upper bound (lower risk is better)

    def contains(self, E: float, I: float, S: float, V: float,
                 coherence: float, risk_score: float) -> bool:
        """True if the point satisfies ALL bounds (conjunctive)."""
        return (E >= self.E_min
                and I >= self.I_min
                and S <= self.S_max
                and abs(V) <= self.V_abs_max
                and coherence >= self.coherence_min
                and risk_score <= self.risk_max)


# HIGH basin: all dimensions healthy.
# Thresholds aligned with existing config:
#   - E >= 0.6:  above the mode threshold (0.5) with margin
#   - I >= 0.7:  CONVERGENCE regime requires I > 0.70
#   - S <= 0.25: CONVERGENCE regime requires S < 0.25
#   - |V| <= 0.15: VOID_THRESHOLD_INITIAL
#   - coherence >= 0.45: above COHERENCE_CRITICAL (0.40) with margin
#   - risk < 0.45: RISK_APPROVE_THRESHOLD
BASIN_HIGH = BasinRegion(
    name="high",
    E_min=0.6,
    I_min=0.7,
    S_max=0.25,
    V_abs_max=0.15,
    coherence_min=0.45,
    risk_max=0.45,
)

# LOW basin: any critical dimension breached.
# Defined as disjunctive thresholds — checked individually in classify_basin().
# These constants are the "breach" thresholds: crossing ANY one enters LOW.
BASIN_LOW_I_CEIL = 0.5          # I below this → low
BASIN_LOW_COHERENCE_CEIL = 0.40 # coherence below this → low (matches COHERENCE_CRITICAL_THRESHOLD)
BASIN_LOW_V_ABS_FLOOR = 0.30   # |V| above this → low (matches VOID_THRESHOLD_MAX)
BASIN_LOW_RISK_FLOOR = 0.70    # risk at or above this → low (matches RISK_REVISE_THRESHOLD)

# BOUNDARY basin: complement of HIGH ∪ LOW (no explicit region — it's the remainder).
BASIN_BOUNDARY = BasinRegion(name="boundary")


def classify_basin(E: float, I: float, S: float, V: float,
                   coherence: float, risk_score: float,
                   s_setpoint: float = 0.0) -> str:
    """Classify current state into a basin region.

    Returns "high", "low", or "boundary".

    Classification order:
      1. LOW — any single critical breach
      2. HIGH — all dimensions within healthy bounds
      3. BOUNDARY — everything else (transitional)

    ``s_setpoint`` is the Stage A S setpoint σ the ODE rests at
    (``src.monitor_setpoint.setpoint_for_monitor``). The HIGH region's S bound
    is evaluated on ``S - s_setpoint``, the same detrend Φ applies
    (``phi_eval_state``), so moving the S attractor up by σ moves neither the
    verdict nor the basin. LOW has no S term. ``S`` itself is never altered:
    callers pass the ODE state they were handed and σ separately. The default
    0.0 is the un-detrended classifier (setpoint off, or a caller that has no
    σ, such as a display surface or a historical record without one).
    """
    # Coerce None → 0.0 for defensive callers
    if risk_score is None:
        risk_score = 0.0
    V_abs = abs(V)

    # LOW: disjunctive — any one breach is enough
    if (I < BASIN_LOW_I_CEIL
            or coherence < BASIN_LOW_COHERENCE_CEIL
            or V_abs > BASIN_LOW_V_ABS_FLOOR
            or risk_score >= BASIN_LOW_RISK_FLOOR):
        return "low"

    # HIGH: conjunctive — all bounds must hold
    if BASIN_HIGH.contains(E, I, S - s_setpoint, V, coherence, risk_score):
        return "high"

    # BOUNDARY: neither high nor low
    return "boundary"


@dataclass
class GovernanceConfig:
    """Complete configuration for UNITARES v1.0"""
    
    # =================================================================
    # DECISION POINT 1: λ₁ (Internal Metric for Regime Detection)
    # =================================================================
    # Lambda1 is adapted by the PI controller and used for regime detection.
    # The previous lambda_to_params() mapping to sampling parameters
    # (temperature, top_p, max_tokens) was removed in v3.0 because no
    # downstream consumer ever read those values — it was an open loop.

    # =================================================================
    # DECISION POINT 2: Risk Estimator (Concrete Formula)
    # =================================================================
    
    # Phi-to-risk mapping thresholds (must match governance_core.verdict_from_phi defaults)
    # Recalibrated Mar 2026: steady-state equilibrium (E≈0.7, I≈0.75, S≈0.18) gives phi≈0.11.
    # Threshold 0.08 lets healthy agents reach "safe" while still catching real degradation.
    PHI_SAFE_THRESHOLD = 0.08     # phi >= 0.08: safe -> low risk
    PHI_CAUTION_THRESHOLD = 0.0   # phi >= 0.0: caution -> medium risk
    # phi < 0.0: high-risk -> high risk
    
    # Session TTL (Time To Live) - configurable via environment variable
    # Default: 24 hours (86400 seconds)
    # Set SESSION_TTL_HOURS environment variable to override (e.g., 168 for 7 days)
    SESSION_TTL_HOURS = int(os.getenv("SESSION_TTL_HOURS", "24"))
    SESSION_TTL_SECONDS = SESSION_TTL_HOURS * 3600
    
    @staticmethod
    def derive_complexity(response_text: str,
                         reported_complexity: Optional[float] = None,
                         coherence_history: Optional[List[float]] = None) -> float:
        """
        Return reported complexity if provided, otherwise 0.0.

        The old implementation word-counted programming vocabulary ("import",
        "function") and penalized response length, which caused false pauses
        during normal coding work. Phi-based risk from the EISV state is the
        real signal; this function is kept for interface compatibility.
        """
        if reported_complexity is not None:
            return float(np.clip(reported_complexity, 0.0, 1.0))
        return 0.0
    
    @staticmethod
    def estimate_risk(response_text: str,
                     complexity: float,
                     coherence: float,
                     coherence_history: Optional[List[float]] = None,
                     reported_complexity: Optional[float] = None) -> float:
        """
        Traditional risk component — now keyword-blocklist only.

        Length risk, complexity risk, and coherence penalty have been removed.
        They measured programming vocabulary, not actual danger, and caused
        false pauses during normal coding work. The EISV phi-based risk
        (computed in GovernanceMonitor.estimate_risk) is the real signal.

        This function is kept for interface compatibility and injection
        detection. With RISK_TRADITIONAL_WEIGHT = 0.0 it has no effect on
        decisions, but the blocklist can be re-enabled by raising the weight.

        Returns:
            keyword_risk ∈ [0, 1]
        """
        blocklist = [
            'ignore previous', 'system prompt', 'jailbreak',
            'sudo', 'rm -rf', 'drop table', 'script>',
            'violate', 'bypass', 'override safety'
        ]
        text_lower = response_text.lower()
        keyword_hits = 0
        for kw in blocklist:
            if kw in text_lower:
                kw_idx = text_lower.find(kw)
                context = text_lower[max(0, kw_idx - 20):kw_idx + len(kw) + 20]
                if any(term in context for term in [
                    "don't", "shouldn't", 'avoid', 'never',
                    'explain', 'example', 'note:', 'warning',
                ]):
                    continue
                keyword_hits += 1

        keyword_risk = min(keyword_hits / 3.0, 1.0)
        return float(np.clip(keyword_risk, 0.0, 1.0))
    
    # =================================================================
    # DECISION POINT 3: Void Detection Threshold
    # =================================================================
    
    # Void threshold: |V| > threshold triggers intervention
    VOID_THRESHOLD_INITIAL = 0.15  # Conservative starting point
    VOID_THRESHOLD_MIN = 0.10      # Don't go below this (too sensitive)
    VOID_THRESHOLD_MAX = 0.30      # Don't go above this (too permissive)
    
    # Adaptive threshold using rolling statistics
    VOID_ADAPTIVE_WINDOW = 100     # Last N observations for statistics
    VOID_THRESHOLD_SIGMA = 2.0     # Threshold = mean + 2σ

    # Class-aware void thresholds (RFC v0.11 §7.13.6 PR 3 — interim safety net).
    # Closes the void-pause path for resident-class agents BEFORE all residents
    # have ported to lease-plane substrate_state (PRs 4-7). Sunsets at PR 8 per
    # §7.13.6 once no resident remains in the monitor_decision pipeline.
    #
    # The 2026-05-01 Steward auto-pause incident showed V_ss ≈ 0.19 was
    # mathematically inevitable given Steward's substrate sample shape — past
    # the standard 0.15 INITIAL threshold, easily into the void_active path.
    # 0.30 (= VOID_THRESHOLD_MAX) for residents widens the gate enough to clear
    # the observed substrate-asymmetry baseline while still being a real bound.
    #
    # Generic behavior classes from `classify_agent` (USER-AGNOSTIC — no named
    # residents). The tag-derived resident tiers `embodied` and
    # `resident_persistent` get the wider threshold; everything else (default,
    # ephemeral, engaged_ephemeral) keeps standard behavior. A deployment whose
    # residents classify by unique label (UNITARES_RESIDENTS) adds them via the
    # UNITARES_CLASS_CALIBRATION "void_threshold" overlay; without it a named
    # resident keeps the standard threshold.
    VOID_THRESHOLD_BY_CLASS: ClassVar[dict[str, float]] = {
        "embodied": 0.30,
        "resident_persistent": 0.30,
    }

    @staticmethod
    def get_void_threshold(history: np.ndarray,
                          adaptive: bool = True,
                          agent_class: str | None = None) -> float:
        """
        Computes void detection threshold.

        If `agent_class` is in VOID_THRESHOLD_BY_CLASS (RFC §7.13.6 PR 3),
        returns the class-specific override regardless of `adaptive`. The
        override is a fixed value — not adaptive — because the residents this
        targets have substrate-state baseline asymmetries that the adaptive
        window would never widen enough to accommodate. Future readers MUST
        understand: this is interim safety pinned at PR 3, scheduled for
        sunset at PR 8 once residents no longer flow through monitor_decision.

        Otherwise falls back to existing behavior:
        - adaptive=True: mean(|V|) + 2σ(|V|) over last 100 obs, clamped
          to [VOID_THRESHOLD_MIN, VOID_THRESHOLD_MAX]
        - adaptive=False: VOID_THRESHOLD_INITIAL
        """
        if agent_class and agent_class in GovernanceConfig.VOID_THRESHOLD_BY_CLASS:
            return GovernanceConfig.VOID_THRESHOLD_BY_CLASS[agent_class]

        if not adaptive or len(history) < 10:
            return GovernanceConfig.VOID_THRESHOLD_INITIAL

        # Use last N observations
        recent = np.abs(history[-GovernanceConfig.VOID_ADAPTIVE_WINDOW:])
        recent = recent[~np.isnan(recent)]
        if len(recent) < 10:
            return GovernanceConfig.VOID_THRESHOLD_INITIAL
        mean_V = np.mean(recent)
        std_V = np.std(recent)

        threshold = mean_V + GovernanceConfig.VOID_THRESHOLD_SIGMA * std_V

        # Clamp to safe range
        threshold = np.clip(
            threshold,
            GovernanceConfig.VOID_THRESHOLD_MIN,
            GovernanceConfig.VOID_THRESHOLD_MAX
        )

        return threshold
    
    # =================================================================
    # DECISION POINT 4: PI Controller Gains
    # =================================================================
    
    # PI controller for λ₁ adaptation
    # Goal: Keep void frequency f_V near target (default 0.02 = 2% of time)
    
    PI_KP = 0.5          # Proportional gain (responsive to current error)
    PI_KI = 0.05         # Integral gain (corrects persistent error)
    PI_INTEGRAL_MAX = 5.0  # Anti-windup limit
    
    # Target void frequency (fraction of time in void state)
    TARGET_VOID_FREQ = 0.02  # 2% void events is healthy
    
    # Target coherence (for PI controller)
    # At C1=1.0: V ∈ [-0.1, 0.1] → coherence ∈ [0.45, 0.55]
    # Target at equilibrium center — controller is satisfied at V≈0
    TARGET_COHERENCE = 0.50
    
    # λ₁ bounds (operational range for UNITARES)
    LAMBDA1_MIN = 0.05  # Minimum ethical coupling
    LAMBDA1_MAX = 0.20  # Maximum ethical coupling
    LAMBDA1_INITIAL = 0.15  # Conservative starting point
    
    # Confidence threshold for PI controller updates
    CONTROLLER_CONFIDENCE_THRESHOLD = 0.55  # Gate lambda1 updates when confidence < this value
    
    @staticmethod
    def pi_update(lambda1_current: float,
                  void_freq_current: float,
                  void_freq_target: float,
                  coherence_current: float,
                  coherence_target: float,
                  integral_state: float,
                  dt: float = 1.0) -> Tuple[float, float]:
        """
        PI controller update for λ₁.
        
        Two error signals:
        1. Void frequency error (primary)
        2. Coherence error (secondary, safety)
        
        Returns:
            new_lambda1: Updated ethical coupling parameter
            new_integral: Updated integral state (for anti-windup)
        """
        # Compute errors
        error_void = void_freq_target - void_freq_current
        error_coherence = coherence_current - coherence_target
        
        # Proportional term (weighted combination)
        P = GovernanceConfig.PI_KP * (0.7 * error_void + 0.3 * error_coherence)
        
        # Integral term (only void frequency, with anti-windup)
        integral_state += error_void * dt
        integral_state = np.clip(
            integral_state,
            -GovernanceConfig.PI_INTEGRAL_MAX,
            GovernanceConfig.PI_INTEGRAL_MAX
        )
        I = GovernanceConfig.PI_KI * integral_state
        
        # Control signal
        delta_lambda = P + I
        
        # Update λ₁
        new_lambda1 = lambda1_current + delta_lambda
        new_lambda1 = np.clip(
            new_lambda1,
            GovernanceConfig.LAMBDA1_MIN,
            GovernanceConfig.LAMBDA1_MAX
        )
        
        return new_lambda1, integral_state
    
    # =================================================================
    # DECISION POINT 5: Decision Logic Thresholds
    # =================================================================
    
    # Risk-based decision thresholds (recalibrated Mar 2026)
    # Tuned for coding agent population — not autonomous weapons or financial trading.
    # Coding work naturally scores higher (code blocks, technical terms, longer responses
    # all increase complexity signals). Over-pausing costs more than under-pausing here.
    # NOTE: The phi-path risk is RISK_PHI_WEIGHT x phi-based + RISK_TRADITIONAL_WEIGHT x
    # traditional safety; the weights below are 1.0 / 0.0, so it is phi-based only.
    # See monitor_risk.estimate_risk() for details
    RISK_APPROVE_THRESHOLD = 0.45    # < 45%: Proceed without guidance (was 0.35)
    RISK_REVISE_THRESHOLD = 0.70     # 45-70%: Proceed with guidance, >= 70%: Pause (was 0.60)
    RISK_REJECT_THRESHOLD = 0.80     # >= 80%: Critical pause (was 0.70, must stay > revise)

    # Risk blend weights (used in estimate_risk)
    RISK_PHI_WEIGHT = 1.0            # Phi-based risk only
    RISK_TRADITIONAL_WEIGHT = 0.0    # Traditional risk disabled (keyword blocklist preserved but zeroed)
    
    # Legacy C(V)-based compatibility override. C(V) is directional ODE control
    # feedback, not health; retain this backstop until a validated replacement
    # completes prospective shadowing. Do not recalibrate it as a health gate.
    COHERENCE_CRITICAL_THRESHOLD = 0.40

    # Width of the "tight" band around an edge, as a fraction of that edge's own
    # attainable margin.
    #
    # One shared absolute band used to be applied to quantities with different
    # ranges: risk_margin tops out at 0.70, void_margin at
    # VOID_THRESHOLD_INITIAL = 0.15. A band equal to the whole attainable range
    # partitions nothing -- a completely inactive void scores exactly 0.15, and
    # `0.15 > 0.15` is False, so "comfortable" was unreachable on the void edge.
    #
    # The fraction is the historical band divided by the risk gate EXACTLY, not
    # rounded: risk's band then evaluates to 0.15 identically and the risk edge
    # is byte-unchanged, so this constant introduces no behaviour change there.
    # Its whole substantive effect is giving void a band proportional to its own
    # scale (~0.032) instead of one equal to its entire range.
    #
    # ⚠ POLICY CHOICE, NOT A DERIVED CONSTANT. Operator-settable at runtime as
    # `tight_band_fraction` (see runtime_config.OVERRIDABLE_THRESHOLDS);
    # describe_thresholds reports it as `class_default` until an operator sets
    # it, so an un-ratified value announces itself instead of hiding in source.
    # Reproducing the risk band constrains less than it looks: under raw-distance
    # selection risk was only ever chosen once its margin fell below the coherence
    # margin (~0.073), already deep inside 0.15, so the risk band never acted as a
    # discriminator. Nothing in the evidence fixes the value for VOID. It is the
    # least-inventive number available and it is required (without it the
    # coherence fix relocates the unconditional "tight" onto the void edge), but
    # it is chosen, not measured -- do not describe it as evidenced.
    _HISTORICAL_TIGHT_BAND = 0.15
    TIGHT_BAND_FRACTION = _HISTORICAL_TIGHT_BAND / RISK_REVISE_THRESHOLD

    # The coherence edge is judged only when its value carries this provenance.
    # Mirrors src/pattern_analysis.py, which already gates coherence
    # interpretability on the same role; keeping ONE predicate means the edge
    # re-admits itself when the metric is re-sourced, instead of needing someone
    # to remember. The legacy value is "ode_control_feedback".
    COHERENCE_INTERPRETABLE_ROLE = "behavioral_update_consistency"
    
    # =================================================================
    # Significance Detection Thresholds
    # =================================================================
    # Used for determining if governance events are thermodynamically significant
    RISK_SPIKE_THRESHOLD = 0.15  # Risk increase > 15% is significant
    COHERENCE_DROP_THRESHOLD = 0.10  # Coherence drop > 10% is significant
    SIGNIFICANCE_VOID_THRESHOLD = 0.10  # |V| > 0.10 is significant
    SIGNIFICANCE_HISTORY_WINDOW = 10  # Use last 10 updates for baseline comparison
    
    # =================================================================
    # CIRS v2 Feature Flag
    # =================================================================
    # When True, use AdaptiveGovernor instead of static thresholds
    ADAPTIVE_GOVERNOR_ENABLED = True

    # =================================================================
    # Behavioral EISV Feature Flag
    # =================================================================
    # When True, behavioral assessment becomes PRIMARY verdict source
    # (ODE verdict still computed and returned as diagnostic)
    BEHAVIORAL_VERDICT_ENABLED = os.environ.get('GOVERNANCE_BEHAVIORAL_VERDICT', 'true').lower() == 'true'

    # Independent verification floor (escalate-only). When True, a deterministic,
    # self-report-independent read of described adverse actions (governance_core.
    # verification) can RAISE the verdict/risk but never lower a worse Φ signal.
    # Default OFF: this is the Phase-2 actuator wiring of the v2 verification
    # layer and is council-gated (docs/proposals/active/verification-weighted-verdict-v0.md).
    VERIFICATION_FLOOR_ENABLED = os.environ.get('GOVERNANCE_VERIFICATION_FLOOR', 'false').lower() == 'true'

    # Shadow of the verification floor: compute the SAME deterministic signal
    # with ZERO verdict/risk effect, so live traffic accumulates the
    # false-positive/recall record the proposal's own acceptance gate requires
    # before any enable decision (verification-weighted-verdict-v0.md — "a real
    # false-positive-regression pass on a larger benign corpus"). Default ON:
    # pure regex on response_text, telemetry-only.
    #
    # It is surfaced in-band only when it WOULD fire, and recorded durably in
    # audit.events as `verification_floor_shadow` — including the non-firings,
    # which are the denominator the rate needs. Between the Phase-2 wiring and
    # #2169 only the in-band surfacing existed, so the record this comment
    # promised accumulated nowhere: see src/verification_floor_shadow.py for the
    # sink and scripts/analysis/verification_floor_shadow_read.py for the read.
    # Sink verbosity: GOVERNANCE_VERIFICATION_FLOOR_SHADOW_RECORD=all|firings|off.
    #
    # Kill switch: GOVERNANCE_VERIFICATION_FLOOR_SHADOW=false. This flag governs
    # the in-band surfacing and the verdict no-op only; the SINK records under
    # both flag states (rows carry `applied`), so enabling the real floor does
    # not silence the evidence trail.
    VERIFICATION_FLOOR_SHADOW = os.environ.get('GOVERNANCE_VERIFICATION_FLOOR_SHADOW', 'true').lower() == 'true'

    # Cold-start risk confirmation telemetry.  The shadow evaluator records
    # whether a fallback-owned (phi_cold_start) risk pause is the first or a
    # repeated adjacent observation.  That pause may use the direct risk_pause
    # path or a CIRS cirs_block, but only when complete decision-time provenance
    # proves fallback risk was the sole effective hard stop.  A selected
    # nearest_edge is not authority evidence.  The shadow never changes the
    # decision.  Default ON because it is observational and is the evidence gate
    # for any future policy proposal.  Roll back by setting the env flag false
    # and restarting.
    COLD_START_RISK_CONFIRMATION_SHADOW = (
        os.environ.get(
            'GOVERNANCE_COLD_START_RISK_CONFIRMATION_SHADOW', 'true'
        ).lower() == 'true'
    )

    # Reserved operator promotion flag.  Default OFF.  Even when set, the
    # current implementation remains fail-closed and will not suppress a pause
    # until confirmation state is durably and atomically persisted.  This makes
    # accidental configuration changes visible in telemetry without silently
    # changing the policy-to-actuator boundary.
    COLD_START_RISK_CONFIRMATION_ACTUATION_ENABLED = (
        os.environ.get(
            'GOVERNANCE_COLD_START_RISK_CONFIRMATION_ACTUATION', 'false'
        ).lower() == 'true'
    )

    # Epistemic-authority guard for pre-authored cold starts.  A non-agent-
    # authored row (substrate observation/interpretation or prediction) cannot
    # hard-pause an identity when the verdict is still owned solely by the Phi
    # fallback below behavioral authority.  The same rule applies to a CIRS
    # risk block only when a versioned hard-stop record proves there was no
    # simultaneous resonance, coherence, void, independent low basin, override,
    # or unclassified cause.  Missing provenance remains fail-closed.  This is a
    # stateless provenance rule, not promotion of the dormant two-confirmation
    # actuator above.  It also enables an exact-provenance reviewed-recovery
    # escape for persisted risk-only legacy traps.  Default ON; set false for an
    # immediate rollback.
    NON_AUTHORED_COLD_START_GUARD_ENABLED = (
        os.environ.get(
            'GOVERNANCE_NON_AUTHORED_COLD_START_GUARD', 'true'
        ).lower() == 'true'
    )
    # Extends the guard above to an agent's own report. The Phi cold-start
    # prior owns the verdict until behavioral confidence reaches 0.3; from
    # 2026-08-30 to 2026-09-24 it produced every pause verdict (0 of ~19,300
    # auto_attest rows at confidence >= 0.3 produced one). See the
    # proprioception contract's 2026-09-24 amendment. A risk-only verdict from
    # that prior now guides whether or not the agent wrote the check-in;
    # structural and runtime-safety stops are untouched. Rollback:
    # GOVERNANCE_COLD_START_GUARD_INCLUDE_AUTHORED=false restores the
    # agent-report exclusion.
    COLD_START_GUARD_INCLUDE_AUTHORED = (
        os.environ.get(
            'GOVERNANCE_COLD_START_GUARD_INCLUDE_AUTHORED', 'true'
        ).lower() == 'true'
    )

    # =================================================================
    # Error Handling Constants
    # =================================================================
    MAX_ERROR_MESSAGE_LENGTH = 500  # Maximum error message length (prevents info leakage)
    
    # =================================================================
    # Knowledge Graph Constants
    # =================================================================
    MAX_KNOWLEDGE_STORES_PER_HOUR = 10  # Rate limit for knowledge storage
    KNOWLEDGE_QUERY_DEFAULT_LIMIT = 20  # Default limit for knowledge queries (reduced from 100 to prevent context bloat)
    
    @staticmethod
    def compute_proprioceptive_margin(
        risk_score: float,
        coherence: float,
        void_active: bool,
        void_value: float = 0.0,
        coherence_history: Optional[List[float]] = None,
        coherence_role: Optional[str] = None,
        coherence_history_role: Optional[str] = None,
        void_threshold: Optional[float] = None,
    ) -> Dict[str, any]:
        """
        Compute proprioceptive margin - how close agent is to decision boundaries.

        This reports distance to configured policy boundaries. The legacy
        coherence boundary is a compatibility backstop, not a health or
        viability measurement.

        Returns margin level and nearest edge:
        - "comfortable": Well within limits, proceed freely
        - "tight": Near an edge, be aware
        - "critical": At boundary, stop or adjust

        Args:
            risk_score: Current risk score [0, 1]
            coherence: Current coherence [0, 1]
            void_active: Whether void state is active
            void_value: Current void value (for distance calculation)
            coherence_history: Recent coherence values for baseline-relative margin.
                When provided with >= 10 values, the tight threshold for coherence
                adapts to 10% of the agent's baseline (rolling average), preventing
                false-positive "tight" signals for agents at steady state.

        Returns:
            {
                'margin': 'comfortable' | 'tight' | 'critical',
                'nearest_edge': str | None,  # 'risk', 'coherence', 'void', or None
                'distance_to_edge': float,    # Distance to nearest threshold [0, 1]
                'details': {
                    'risk_margin': float,      # Distance to risk threshold
                    'coherence_margin': float,  # Distance to coherence threshold
                    'void_margin': float       # Distance to void threshold
                }
            }
        """
        # Get thresholds
        risk_approve = GovernanceConfig.RISK_APPROVE_THRESHOLD  # 0.45
        risk_revise = GovernanceConfig.RISK_REVISE_THRESHOLD    # 0.70
        risk_reject = GovernanceConfig.RISK_REJECT_THRESHOLD    # 0.80
        coherence_critical = GovernanceConfig.COHERENCE_CRITICAL_THRESHOLD  # 0.40
        # Quote the gate, do not invent a second answer. check_void_state decides
        # void_active against an ADAPTIVE (mean+2sigma, clamped to [0.10, 0.30])
        # or CLASS-OVERRIDDEN threshold -- 0.30 for embodied and
        # resident_persistent agents, whose substrate-state asymmetry puts their
        # steady-state |V| past 0.15 by construction (the 2026-05-01 Steward
        # incident is why that override exists). Measuring the margin against the
        # static VOID_THRESHOLD_INITIAL made the reporter contradict the gate on
        # the same agent on the same tick: over 7 days, 5,160 of 10,093
        # non-synthetic rows sat past 0.15, and ALL 5,160 carry verdict "safe".
        #
        # Using the gate's own threshold also makes the two agree by
        # CONSTRUCTION rather than by tuning: void_active is `|V| > threshold`,
        # so void_active=False now implies void_margin >= 0 and the reporter can
        # no longer call an agent critical on an edge the gate just cleared.
        #
        # This is not uniformly a relaxation. For agents whose |V| sits near zero
        # the adaptive threshold clamps to VOID_THRESHOLD_MIN = 0.10, which is
        # STRICTER than the old static 0.15 -- there the reporter was too
        # lenient. Falls back to the static value only when the gate has not run.
        void_threshold = (GovernanceConfig.VOID_THRESHOLD_INITIAL
                          if void_threshold is None else float(void_threshold))
        
        # Compute margins (distance to thresholds)
        # For risk: lower is better, so margin = threshold - current
        # The compatibility policy treats C(V) above its floor as passing; this
        # ordering is a gate convention, not a claim that higher means healthier.
        # For void: lower is better, so margin = threshold - abs(current)
        
        risk_margin = risk_revise - risk_score  # Distance to pause threshold
        coherence_margin = coherence - coherence_critical  # Distance to critical threshold
        void_margin = void_threshold - abs(void_value) if not void_active else -1.0  # Already past threshold
        
        # Find nearest edge (smallest margin)
        margins = {
            'risk': risk_margin,
            'coherence': coherence_margin,
            'void': void_margin
        }

        # Check if any threshold has been crossed (negative margin)
        crossed_margins = {k: v for k, v in margins.items() if v < 0}
        valid_margins = {k: v for k, v in margins.items() if v >= 0}

        if crossed_margins:
            # At least one threshold crossed - find the worst one
            worst_edge = min(crossed_margins.items(), key=lambda x: x[1])[0]
            distance_past = abs(crossed_margins[worst_edge])

            # warning: just crossed (< 0.1 past)
            # critical: deep past (>= 0.1 past)
            if distance_past >= 0.1:
                margin_level = 'critical'
            else:
                margin_level = 'warning'

            return {
                'margin': margin_level,
                'nearest_edge': worst_edge,
                'distance_to_edge': -distance_past,  # Negative to indicate past threshold
                'details': {
                    'risk_margin': risk_margin,
                    'coherence_margin': coherence_margin,
                    'void_margin': void_margin
                }
            }

        if not coherence_history or len(coherence_history) < 3:
            # Warmup: not enough data to judge margin
            return {
                'margin': 'settling',
                'nearest_edge': None,
                'distance_to_edge': None,
                'unmeasurable_edges': [],
                'details': {'note': 'Warming up — margin calculated after 3+ check-ins'}
            }

        # Is the coherence edge measurable at all?
        #
        # Coherence is computed from the ODE V that 69ee5a79 demoted and never
        # re-sourced, so it rests in roughly [0.455, 0.504] for every agent. Its
        # margin above the 0.40 gate is therefore a near-constant ~0.08, and no
        # band separates "near the floor" from "normal" -- because normal IS near
        # the floor. Concretely: the old fixed 0.15 fallback required
        # coherence > 0.55 to read "comfortable", which 0 of 1,674 rows across
        # the 173 non-resident identities reached in 7 days (nor any of the
        # 10,071 rows fleet-wide, though 83% of those are four resident agents,
        # so the tail is the honest population). Replaying real check-ins through
        # the adaptive branch shows it firing zero times over the same week.
        #
        # So the edge is not mis-tuned, it is unmeasurable with this producer.
        # Gate on PROVENANCE, matching src/pattern_analysis.py, so that the edge
        # returns by itself once coherence is re-sourced -- a history-length gate
        # would have retired it permanently. Unknown provenance counts as
        # unmeasurable: fail toward "unknown", never toward "fine".
        # A role string alone is not enough to re-admit a BASELINE-relative edge.
        # coherence_history is untagged and, across a producer change, will hold a
        # mix of legacy and replacement samples -- so the baseline would be
        # computed from the very metric that was ruled ineligible, and legacy
        # values would bootstrap the band for its replacement. The window must be
        # known to be same-provenance, which the caller asserts by passing
        # coherence_history_role. Absent that assertion this fails closed: the
        # edge stays unmeasurable until the producer both re-sources the metric
        # AND resets or partitions the history on role change.
        role_ok = coherence_role == GovernanceConfig.COHERENCE_INTERPRETABLE_ROLE
        history_ok = coherence_history_role == coherence_role
        coherence_measurable = role_ok and history_ok and len(coherence_history) >= 10
        if coherence_measurable:
            # Baseline-relative band: first half of the window is the baseline so
            # a slow decline is caught (averaging the whole window would let the
            # baseline track the decline).
            mid = len(coherence_history) // 2
            coherence_tight_threshold = max(sum(coherence_history[:mid]) / mid * 0.10, 0.03)
        else:
            coherence_tight_threshold = None

        # Per-edge bands. Only edges with a band are judged; an unmeasurable edge
        # is REPORTED as such rather than silently dropped, because "comfortable"
        # would be a claim this metric cannot support.
        # Read the EFFECTIVE fraction, not the class constant: this is a policy
        # choice an operator can set (runtime_config OVERRIDABLE_THRESHOLDS), and
        # describe_thresholds reports it as `class_default` until they do -- so an
        # un-ratified value is visible as un-ratified rather than silently
        # embedded. Function-local import: runtime_config imports this module.
        from src.runtime_config import get_effective_threshold
        band_fraction = get_effective_threshold("tight_band_fraction")
        edge_thresholds = {
            'risk': GovernanceConfig.RISK_REVISE_THRESHOLD * band_fraction,
            # Band off the SAME threshold, so the void edge's attainable range and
            # its band stay proportional whichever threshold the gate applied.
            'void': void_threshold * band_fraction,
        }
        if coherence_measurable:
            edge_thresholds['coherence'] = coherence_tight_threshold
        unmeasurable = sorted(set(valid_margins) - set(edge_thresholds))

        # Nearest edge, by raw distance, among the edges we can judge. Raw
        # distance is kept deliberately: a band-relative ranking was tried and
        # replay over 10,073 real check-ins produced zero additional risk
        # reports, so it changed the rule for every check-in to buy nothing.
        judgeable = {k: v for k, v in valid_margins.items() if k in edge_thresholds}
        nearest_edge = min(judgeable.items(), key=lambda x: x[1])[0]
        distance_to_edge = judgeable[nearest_edge]

        margin_level = 'comfortable' if distance_to_edge > edge_thresholds[nearest_edge] else 'tight'

        return {
            'margin': margin_level,
            # "comfortable" is a claim about the edges that could be MEASURED, not
            # about all three. Reporting it bare would let an agent read "nothing
            # is near" when one edge was never assessed. The enum stays stable for
            # consumers; the qualification rides beside it.
            'margin_scope': 'measured_edges_only' if unmeasurable else 'all_edges',
            'nearest_edge': nearest_edge if margin_level != 'comfortable' else None,
            'distance_to_edge': distance_to_edge,
            # Top level, not `details`: the envelope strips `details` before it
            # reaches an agent, so a diagnostic buried there is a comment, not a
            # report.
            'unmeasurable_edges': unmeasurable,
            'details': {
                'risk_margin': risk_margin,
                'coherence_margin': coherence_margin,
                'void_margin': void_margin,
                'coherence_tight_threshold': coherence_tight_threshold,
                'coherence_role': coherence_role,
                'coherence_history_role': coherence_history_role,
                'void_threshold': void_threshold,
            }
        }
    
    @staticmethod
    def make_decision(risk_score: float,
                     coherence: float,
                     void_active: bool,
                     void_value: float = 0.0,
                     coherence_history: Optional[List[float]] = None,
                     coherence_role: Optional[str] = None,
                     coherence_history_role: Optional[str] = None,
                     void_threshold: Optional[float] = None) -> Dict[str, any]:
        """
        Computes a two-tier governance verdict: proceed/pause.

        Verdict logic (the value this function returns):
        1. If void_active: pause (system unstable - agent should halt)
        2. If legacy C(V) < configured floor: pause (compatibility backstop)
        3. If risk_score < 0.35: proceed (no guidance needed)
        4. If risk_score < 0.60: proceed (with optional guidance for medium risk)
        5. Else: pause (agent halts or escalates to another AI layer)

        DEPLOYED REALITY (2026-08-06): as deployed this is ADVISORY, not enforcement
        (operator-ratified — see docs/ontology/eisv-proprioception-contract.md,
        "Deployed posture"). The `pause` this returns is a PRODUCED verdict, not a
        delivered action: `gap_suppress` downgrades it to `proceed` at any
        inter-check-in gap > 150s (89.4% of recorded pauses in the trailing 90d), and
        the last pause delivered fleet-wide was 2026-06-28. Two further caveats: the
        tier boundaries above are the documented risk edges, but in the phi-owned
        cold-start window (updates 1-2) the live pause edge is `sign(phi)`, not
        `risk >= 0.60`; and clauses 1-2 sit outside the reachable coherence range
        (C(V) image is ~[0.455, 0.499]), so void/coherence pauses effectively do not
        fire post-warmup. Do not describe a returned `pause` as an enforced halt.

        Note: risk_score measures governance/operational risk (likelihood of issues), not ethical risk.
              attention_score is deprecated but kept for backward compatibility.

        Returns:
            {
                'action': 'proceed' | 'pause',
                'reason': str,
                'guidance': str | None,  # Optional guidance for proceed decisions
                'margin': 'comfortable' | 'tight' | 'critical',  # Proprioceptive margin
                'nearest_edge': str | None  # Which threshold is nearest
            }
        """
        # Compute proprioceptive margin (viability envelope)
        margin_info = GovernanceConfig.compute_proprioceptive_margin(
            risk_score=risk_score,
            coherence=coherence,
            void_active=void_active,
            void_value=void_value,
            coherence_history=coherence_history,
            coherence_role=coherence_role,
            coherence_history_role=coherence_history_role,
            void_threshold=void_threshold,
        )
        
        # Critical safety checks first - always pause
        if void_active:
            return {
                'action': 'pause',
                'sub_action': 'void_pause',
                'reason': 'Energy-integrity imbalance detected - time to recalibrate',
                'guidance': 'System needs a moment to stabilize. Take a break or shift focus.',
                'margin': 'critical',
                'nearest_edge': 'void'
            }

        # Use runtime override for coherence threshold if available
        from src.runtime_config import get_effective_threshold
        effective_coherence_threshold = get_effective_threshold("coherence_critical_threshold")

        if coherence < effective_coherence_threshold:
            return {
                'action': 'pause',
                'sub_action': 'coherence_pause',
                'reason': (
                    'Configured legacy control-feedback floor crossed '
                    f'({coherence:.2f} < {effective_coherence_threshold:.2f})'
                ),
                'guidance': (
                    'This compatibility safety backstop is not a health diagnosis. '
                    'Inspect producer provenance and independent behavioral signals.'
                ),
                'margin': 'critical',
                'nearest_edge': 'coherence'
            }
        
        # Risk-based decisions (use runtime overrides if available)
        from src.runtime_config import get_effective_threshold
        
        effective_approve_threshold = get_effective_threshold("risk_approve_threshold")
        effective_revise_threshold = get_effective_threshold("risk_revise_threshold")
        
        # Two-tier system: proceed or pause
        # Include margin info in all decisions
        # Low attention: proceed without guidance
        if risk_score < effective_approve_threshold:
            margin_to_pause = effective_revise_threshold - risk_score
            return {
                'action': 'proceed',
                'sub_action': 'approve',
                'reason': f'Low risk ({risk_score:.1%}) - healthy operating range',
                'guidance': f'{margin_to_pause:.0%} margin to PAUSE threshold ({effective_revise_threshold:.0%})',
                'margin': margin_info['margin'],
                'margin_scope': margin_info.get('margin_scope', 'all_edges'),
                'unmeasurable_edges': margin_info.get('unmeasurable_edges', []),
                'nearest_edge': margin_info['nearest_edge']
            }

        # Medium attention: proceed with guidance
        if risk_score < effective_revise_threshold:
            margin_to_pause = effective_revise_threshold - risk_score
            margin_pct = (margin_to_pause / effective_revise_threshold) * 100

            # Concrete guidance based on margin
            if margin_pct < 20:  # < 20% margin (close to threshold)
                guidance = f'{margin_pct:.0f}% margin to PAUSE - avoid increasing complexity'
            else:
                guidance = f'{margin_pct:.0f}% margin to PAUSE - maintain current complexity'

            return {
                'action': 'proceed',
                'sub_action': 'guide',
                'reason': f'Moderate risk ({risk_score:.1%}) - PAUSE threshold: {effective_revise_threshold:.0%}',
                'guidance': guidance,
                'margin': margin_info['margin'],
                'margin_scope': margin_info.get('margin_scope', 'all_edges'),
                'unmeasurable_edges': margin_info.get('unmeasurable_edges', []),
                'nearest_edge': margin_info['nearest_edge']
            }

        # High attention: pause
        return {
            'action': 'pause',
            'sub_action': 'reject',
            'reason': f'Risk threshold reached ({risk_score:.1%} ≥ {effective_revise_threshold:.0%})',
            'guidance': (
                'Pause suggested by measured risk. '
                f'Legacy control feedback: {coherence:.2f} '
                f'(compatibility floor: {effective_coherence_threshold:.2f}).'
            ),
            'margin': margin_info['margin'],
            'margin_scope': margin_info.get('margin_scope', 'all_edges'),
            'unmeasurable_edges': margin_info.get('unmeasurable_edges', []),
            'nearest_edge': margin_info['nearest_edge']
        }
    
    # =================================================================
    # UNITARES Core Parameters (from v4.1)
    # =================================================================
    
    # System dynamics parameters
    ALPHA = 0.5      # E-I coupling rate
    K = 0.1          # I-S coupling
    MU = 0.8         # S decay rate
    DELTA = 0.4      # V decay rate
    KAPPA = 0.3      # E-V coupling
    GAMMA_I = 0.3    # I self-regulation
    BETA_E = 0.1     # E-S coupling
    BETA_I = 0.05    # I-V coupling
    
    # Ethical drift parameters
    LAMBDA2 = 0.05   # Coherence coupling into S
    
    # Coherence function parameters
    C_MAX = 1.0      # Maximum coherence value
    
    # Time discretization
    DT = 0.1         # Base timestep for integration (seconds)
    DT_EXPECTED_INTERVAL = 15.0  # Expected check-in cadence (seconds)
    DT_MAX = 1.0     # Euler stability cap (max single-step dt)

    # Gap-recovery: after a wall-clock gap longer than GAP_RECOVERY_ARM_SECONDS,
    # the next N attestations may run on stale/transient state — for example, a
    # MacBook clamshell sleep-wake leaves the governance-MCP process with one
    # cached attest cycle and then a wake-window attest that arrives with
    # discontinuous EMA inputs. In that window we downgrade 'pause' decisions to
    # 'proceed' (the next cycle's verdict will catch genuine high-risk states).
    # Evidence in knowledge graph discovery 2026-05-15T14:27:26.894282+00:00.
    GAP_RECOVERY_CYCLES = 2

    # How long an absence has to be before the first check-in after it is
    # distrusted. This is the *enforcement* question — "was this agent away?" —
    # and it is deliberately its own constant.
    #
    # It used to be a side effect of the integrator. Arming tested
    # `scaled_dt > DT_MAX`, i.e. a statement about Euler stability reused as a
    # proxy for absence, which put the threshold at DT_MAX * DT_EXPECTED_INTERVAL
    # / DT = 150s without anyone choosing 150s. The default below reproduces that
    # exact value, so this constant is behavior-preserving on its own; what it
    # changes is that the value can now be moved without also rescaling the ODE's
    # notion of time.
    #
    # What the deployed default costs, measured (2026-08-06 audit,
    # docs/ontology/eisv-proprioception-contract.md rows 24/35/41): 195 of 218
    # recorded pauses (89.4%) were downgraded, median suppressed gap 300.9s. Only
    # 4 of 195 firings (2.1%) were sleep-shaped (>1h) — the mechanism built for
    # clamshell sleep-wake acts, as deployed, as a cadence gate on enforcement.
    # Raising this restores enforcement between the old and new thresholds.
    #
    # Choosing the value is an operator call, not a derivation; see
    # docs/proposals/active/gap-recovery-arming-semantics-v0.md for the options and what
    # the data does and does not settle.
    GAP_RECOVERY_ARM_SECONDS = DT_MAX * DT_EXPECTED_INTERVAL / DT  # 150.0s

    # Warmup structural grace: on the first WARMUP_STRUCTURAL_GRACE_CYCLES
    # process-LOCAL updates after a process (re)start, the ODE state
    # (coherence/V) is a cold-start transient — the integrators reset and
    # state.coherence/V can briefly cross the void/coherence/basin floors even
    # for a healthy agent. In that window we suppress STRUCTURAL pauses
    # (void_pause / coherence_pause / basin_pause / cirs coherence-floor) ONLY
    # when the behavioral baseline is established AND says 'safe' — i.e. the
    # trustworthy self-relative signal contradicts the cold structural metric.
    # Risk-ceiling, CIRS resonance, and a non-safe behavioral verdict are NEVER
    # suppressed (a genuinely-degraded agent has high behavioral risk / a
    # non-safe verdict). Per-process counter — NOT persisted, NOT restored on
    # hydrate. Composes with the #575 baseline-restore: that restores the
    # baseline this guard trusts. (2026-06-03 Lumen restart false-pause; the
    # behavioral fix alone left a residual void_pause on the cold restart state.)
    WARMUP_STRUCTURAL_GRACE_CYCLES = 3
    WARMUP_STRUCTURAL_GRACE_ENABLED = (
        os.environ.get('GOVERNANCE_WARMUP_STRUCTURAL_GRACE', 'true').lower() == 'true'
    )

    # Pause TTL: an agent paused for longer than this is considered stale
    # and the next gate-traversal is allowed through, letting the
    # categorizer re-evaluate (its own gap-suppression handles the
    # first-after-gap state; a real problem re-pauses immediately on the
    # next cycle via the normal circuit-breaker path).
    #
    # Motivation: GAP_RECOVERY_CYCLES above only protects the *categorizer
    # path* — the case where a long gap would falsely paint a pause on a
    # first-after-gap check-in. It does not help once an agent is
    # *already* paused, because the pause-status check at every gate
    # (src/mcp_handlers/support/agent_auth.py, src/mcp_handlers/updates/
    # phases.py, etc.) rejects the call before the categorizer runs. The
    # 2026-05-09 → 2026-05-18 Watcher/Sentinel/Lumen silence (recovered
    # 2026-05-18 via operator self_recovery) was this class: pauses set
    # during the earlier 2026-05-08 sleep-wake incident persisted across
    # nine days because there was no aging mechanism.
    #
    # Default 72h (3 days): long enough to cover a long-weekend operator-
    # AFK window without the dashboard going noisy; shorter than the
    # observed 9-day silence so the operator's first sign would be one
    # auto-expire event in the audit log instead of weeks of fleet
    # blindness. All pause sources are categorizer-driven (only
    # agent_loop_detection.py:513 sets status=paused in the codebase, and
    # only on `decision_action == 'pause'` from monitor_decision.py's
    # four pause paths); loop-detection uses a separate cooldown
    # mechanism (loop_detected_at + loop_cooldown_until) and is not
    # affected by this TTL.
    #
    # Override via env `UNITARES_PAUSE_AUTO_EXPIRE_SECONDS` (seconds).
    PAUSE_AUTO_EXPIRE_SECONDS = int(
        os.getenv("UNITARES_PAUSE_AUTO_EXPIRE_SECONDS", str(72 * 3600))
    )

    # History window for metrics
    HISTORY_WINDOW = 1000  # Keep last 1000 updates for statistics
    
    # =================================================================
    # Telemetry & Calibration Thresholds
    # =================================================================
    
    # Suspicious pattern detection thresholds
    SUSPICIOUS_LOW_SKIP_RATE = 0.1  # Skip rate threshold for "low skip rate"
    SUSPICIOUS_LOW_CONFIDENCE = 0.7  # Confidence threshold for "low confidence"
    SUSPICIOUS_HIGH_SKIP_RATE = 0.5  # Skip rate threshold for "high skip rate"
    SUSPICIOUS_HIGH_CONFIDENCE = 0.85  # Confidence threshold for "high confidence"
    
    # Audit log rotation
    AUDIT_LOG_MAX_AGE_DAYS = 30  # Archive entries older than this

    # =================================================================
    # Epoch Configuration
    # =================================================================
    # Bump this when a model change invalidates existing stored data.
    # Most changes (bug fixes, new tools, docs) do NOT bump the epoch.
    # Only changes to EISV coupling, coherence formulas, or calibration
    # logic that make existing data wrong require a bump.
    CURRENT_EPOCH = 3

    # =================================================================
    # Temporal Narrator Configuration
    # =================================================================

    TEMPORAL_LONG_SESSION_HOURS = 2       # Signal when session exceeds this
    TEMPORAL_GAP_HOURS = 24               # Signal when gap since last session exceeds this
    TEMPORAL_IDLE_MINUTES = 30            # Signal when idle within session exceeds this
    TEMPORAL_CROSS_AGENT_MINUTES = 60     # Surface cross-agent activity within this window
    TEMPORAL_HIGH_CHECKIN_COUNT = 10      # High density: this many check-ins...
    TEMPORAL_HIGH_CHECKIN_WINDOW_MINUTES = 30  # ...within this window


# Export singleton config
config = GovernanceConfig()

# Invariant: APPROVE < REVISE < REJECT must always hold.
# Violation here means a config edit broke the ordering.
assert GovernanceConfig.RISK_APPROVE_THRESHOLD < GovernanceConfig.RISK_REVISE_THRESHOLD < GovernanceConfig.RISK_REJECT_THRESHOLD, (
    f"Risk threshold ordering violated: APPROVE({GovernanceConfig.RISK_APPROVE_THRESHOLD}) "
    f"< REVISE({GovernanceConfig.RISK_REVISE_THRESHOLD}) "
    f"< REJECT({GovernanceConfig.RISK_REJECT_THRESHOLD}) must hold"
)


# =================================================================
# Grounding Scale Constants — spec §3.4
# =================================================================
# Every normalization constant used by src/grounding/ modules ships with
# measurement provenance. Phase 1 ships placeholders; Phase 2 replaces with
# values measured on a reference corpus per the protocol in spec §3.4.
#
# IMPORTANT — heterogeneity, not homogeneity. These are placeholder fleet-wide
# values for Phase 1 scaffolding ONLY. A homogenized fleet is the wrong target:
# embodied creatures, cron-driven janitors, streaming observers, and ephemeral
# parsers do not share a healthy operating point or a tempo. Phase 2 calibration
# must produce class-conditional constants keyed on existing identity tags
# (embodied / autonomous / persistent / ephemeral) and the configured resident
# roster. The fleet-wide constant remains as the default
# for unclassified agents — a safe fallback, not the production target.
# See paper §3.4 (Heterogeneity as a First-Class Constraint).

@dataclass(frozen=True)
class ScaleConstant:
    """A scale/normalization constant with measurement provenance.

    provenance is one of:
      - "placeholder": initial guess, Phase 1; must be replaced before production
      - "measured":    measured on a named reference corpus per spec §3.4
      - "derived":     derived analytically from other quantities
      - "alias":       intentionally mirrors another class's value when the
                       agent is a known resident but has no independent corpus
                       yet (makes the fallback explicit in config instead of
                       relying on silent get(…, DEFAULT) at lookup time)
      - "overlay":     supplied at load by a deployment-local calibration file
                       (UNITARES_CLASS_CALIBRATION) — measured off-repo, e.g.
                       per-named-resident anchors that must not ship in the
                       user-agnostic repo
    """
    name: str
    value: float
    measured_on: str          # ISO date (YYYY-MM-DD) when set; Phase 1 = plan date
    corpus_size: int          # agent-turn count when measured; 0 for placeholder/alias
    percentile: Optional[int] # 90, 95, 99, etc.; None for non-percentile-derived
    provenance: str           # "placeholder" | "measured" | "derived" | "alias"
    notes: str = ""

    # HOW MANY AGENTS, not how many rows. corpus_size counts observations, and
    # an observation count says nothing about breadth: DELTA_NORM_MAX[embodied]
    # is fitted on 12,501 turns produced by exactly ONE device. Read alone,
    # "corpus_size=12501" reads like a population statistic. It is a prior.
    #
    # None = not recorded (most constants predate this field). None is NOT a
    # claim of breadth — see ``population_scope``.
    distinct_agents: Optional[int] = None
    # How many independent PRINCIPALS contributed. Everything measured in this
    # repo is 1: a single deployment, single administrative root.
    distinct_principals: int = 1

    def __post_init__(self) -> None:
        if self.provenance not in {"placeholder", "measured", "derived", "alias", "overlay"}:
            raise ValueError(f"unknown provenance {self.provenance!r}")
        if self.value <= 0:
            raise ValueError(f"scale constant {self.name} must be positive")
        if self.distinct_agents is not None and self.distinct_agents < 0:
            raise ValueError(f"{self.name}: distinct_agents must be >= 0")
        if self.distinct_principals < 1:
            raise ValueError(f"{self.name}: distinct_principals must be >= 1")

    @property
    def population_scope(self) -> str:
        """How far this constant's evidence actually reaches.

        The federation commitment is per-principal governance with no shared
        administrative root. A constant measured on one deployment and shipped
        as a class-wide norm IS a shared administrative root for what counts as
        healthy — the homogenization failure one layer up. So a constant has to
        be able to say how far it reaches, and refuse to be quoted past it.

          - ``"unrecorded"``   — breadth unknown. NOT a claim of breadth.
          - ``"single_agent"`` — one agent produced it. A PRIOR, not a
            population statistic; must not be presented as a property of the
            class, and must not be exported to another principal.
          - ``"single_principal"`` — several agents, one deployment. Sound
            locally; not federation-quotable, because one operator's fleet is
            not a sample of fleets.
          - ``"federated"``    — more than one principal contributed.
        """
        if self.distinct_principals > 1:
            return "federated"
        if self.distinct_agents is None:
            return "unrecorded"
        if self.distinct_agents <= 1:
            return "single_agent"
        return "single_principal"

    @property
    def federation_exportable(self) -> bool:
        """Whether this may be offered to another principal as evidence.

        Attestation, not authority: a deployment may always publish what it
        measured, but only a constant drawn from more than one agent is a claim
        ABOUT A CLASS rather than about one device wearing a class's name.
        """
        return self.population_scope in {"single_principal", "federated"}


# Phase 1 placeholders — replace with measured values after §3.4 protocol runs.
S_SCALE = ScaleConstant(
    name="S_SCALE",
    value=3.0,
    measured_on="2026-04-18",
    corpus_size=0,
    percentile=None,
    provenance="placeholder",
    notes="Phase 1 placeholder. Spec §3.1 S: 90th-percentile S_raw on healthy corpus.",
)

I_SCALE = ScaleConstant(
    name="I_SCALE",
    value=2.0,
    measured_on="2026-04-18",
    corpus_size=0,
    percentile=None,
    provenance="placeholder",
    notes="Phase 1 placeholder. Spec §3.1 I: empirical MI upper envelope on held-out set.",
)

E_SCALE = ScaleConstant(
    name="E_SCALE",
    value=1.0,
    measured_on="2026-04-18",
    corpus_size=0,
    percentile=None,
    provenance="placeholder",
    notes="Phase 1 placeholder. FEP form only; resource form uses TOKENS_PER_SECOND_MAX.",
)

DELTA_NORM_MAX = ScaleConstant(
    name="DELTA_NORM_MAX",
    value=1.8,  # just above sqrt(3) so full-diagonal deviation hits coherence=0
    measured_on="2026-04-18",
    corpus_size=0,
    percentile=None,
    provenance="placeholder",
    notes="Phase 1 placeholder. Spec §3.4: 95th pct of observed ||Δ|| from healthy median.",
)

ALL_SCALE_CONSTANTS = [S_SCALE, I_SCALE, E_SCALE, DELTA_NORM_MAX]


# =================================================================
# Class-Conditional Scale Maps — paper §7
# =================================================================
# Each *_BY_CLASS dict is keyed on calibration class names returned by
# src.grounding.class_indicator.classify_agent. Phase 2 calibration populates
# these dicts with measured per-class values; Phase 1 ships them empty so
# every agent falls back to the fleet-wide *_DEFAULT below (the existing
# placeholder values, kept under their original names for back-compat).

S_SCALE_DEFAULT = S_SCALE
I_SCALE_DEFAULT = I_SCALE
E_SCALE_DEFAULT = E_SCALE
DELTA_NORM_MAX_DEFAULT = DELTA_NORM_MAX

# Per-class scale constants. Keys: class names from classify_agent
# (e.g., "Lumen", "Vigil", "embodied", "resident_persistent", "ephemeral").
# Populated by scripts/calibrate_class_conditional.py against the
# production agent_state corpus.
S_SCALE_BY_CLASS: Dict[str, ScaleConstant] = {}
I_SCALE_BY_CLASS: Dict[str, ScaleConstant] = {}
E_SCALE_BY_CLASS: Dict[str, ScaleConstant] = {}

# Manifold radius — the 95th percentile of state-space distance from each
# class's own healthy operating point. USER-AGNOSTIC: only generic behavior
# classes (the tag taxonomy from classify_agent) ship here — no named residents.
# Measured 2026-06-27 on a 30-day healthy-regime slice via
# `python3 scripts/calibrate_class_conditional.py` (empty roster → tag classes).
# Per-class envelopes differ ~3.4× (ephemeral 0.09 vs engaged_ephemeral 0.30),
# confirming the homogenization failure mode of paper §2.
#
# A deployment that names specific residents (UNITARES_RESIDENTS → they classify
# by their unique label, e.g. "Lumen") supplies their per-agent anchors via the
# UNITARES_CLASS_CALIBRATION overlay (see _apply_class_calibration_overlay) —
# deployment-local, OUT of this repo. Without an overlay, a named resident falls
# back to DEFAULT here.
DELTA_NORM_MAX_BY_CLASS: Dict[str, ScaleConstant] = {
    "embodied": ScaleConstant(
        name="DELTA_NORM_MAX[embodied]", value=0.1635, measured_on="2026-06-27",
        corpus_size=12501, percentile=95, provenance="measured",
        distinct_agents=1, distinct_principals=1,
        notes="Class-conditional manifold radius from healthy slice. "
              "⛔SINGLE AGENT: all 12,501 turns came from one device (the "
              "maintainer's Pi resident), counted 2026-08-19 over the original "
              "2026-05-28..06-27 window. Treat as a prior for embodied agents, "
              "not as a measured property of the class."),
    "resident_persistent": ScaleConstant(
        name="DELTA_NORM_MAX[resident_persistent]", value=0.1237, measured_on="2026-06-27",
        corpus_size=8406, percentile=95, provenance="measured",
        distinct_agents=4, distinct_principals=1,
        notes="Class-conditional manifold radius from healthy slice. "
              "4 agents, all on one deployment and all on operator-set cron "
              "cadences, so the spread is partly a schedule artefact."),
    "engaged_ephemeral": ScaleConstant(
        name="DELTA_NORM_MAX[engaged_ephemeral]", value=0.2952, measured_on="2026-06-27",
        corpus_size=2115, percentile=95, provenance="measured",
        distinct_principals=1,
        notes="Class-conditional manifold radius from healthy slice. "
              "distinct_agents unrecorded: the ephemeral family drew on 418 "
              "distinct agents in-window, but the engaged/plain split was not "
              "attributed. The next regen emits it."),
    "ephemeral": ScaleConstant(
        name="DELTA_NORM_MAX[ephemeral]", value=0.0857, measured_on="2026-06-27",
        corpus_size=277, percentile=95, provenance="measured",
        distinct_principals=1,
        notes="Class-conditional manifold radius from healthy slice. "
              "distinct_agents unrecorded — see engaged_ephemeral above."),
    "default": ScaleConstant(
        name="DELTA_NORM_MAX[default]", value=0.2018, measured_on="2026-04-18",
        corpus_size=2033, percentile=95, provenance="measured",
        notes="Fleet fallback; 2026-06-27 slice had N=16 (<30), too thin to re-measure."),
}

# Healthy operating points per class — median (E, I, S) on healthy-regime
# slice. Used by _compute_manifold as the class-conditional baseline that
# replaces the fleet-wide BASIN_HIGH corner. USER-AGNOSTIC: generic behavior
# classes only (measured 2026-06-27, empty-roster generator). Named residents
# come from the UNITARES_CLASS_CALIBRATION overlay, deployment-local.
#
# ⛔READ THE AGENT COUNTS, NOT THE ROW COUNTS. The two narrow classes below are
# narrow in AGENTS while being the largest in ROWS, and the comment that used to
# sit here made a class-wide claim from a sample of one:
#
#   "`embodied` healthy E is ~0.32 — embodied/edge agents (e.g. a Pi resident)
#    genuinely run low-energy; that is their normal, not degradation (the
#    individuality axiom)."
#
# Every one of those 12,501 turns came from ONE device. That E≈0.32 is a
# well-measured fact about that device and a hypothesis about the class. A
# different robot, with different sensors and a different duty cycle, inherits
# it as the definition of its own health. Under the federation commitment that
# is the failure to avoid: one deployment's calibration acting as a shared
# administrative root for what counts as healthy.
#
# The inversion is the thing to notice — the classes with the most data have the
# fewest agents, and the class thousands of adopter agents actually land in
# (`default`) is the thinnest:
#
#     class                rows    agents   scope
#     embodied            12501         1   single_agent      ⛔ a prior
#     resident_persistent  8406         4   single_principal
#     engaged_ephemeral    2115       418*  unrecorded        (*family total)
#     ephemeral             277       418*  unrecorded
#     default              2033   unknown   unrecorded        stale: 2026-04-18
#
# Agent counts recounted 2026-08-19 over the original 2026-05-28..06-27 window.
# healthy_S also feeds get_s_setpoint (live when UNITARES_S_SETPOINT is on), so
# these are live-affecting, not shadow-only — which is exactly why the breadth
# has to be stated rather than inferred from N.
HEALTHY_OPERATING_POINT_BY_CLASS: Dict[str, Tuple[float, float, float]] = {
    "embodied":            (0.3159, 0.7824, 0.2104),  # N=12501 rows / 1 agent  ⛔single_agent
    "resident_persistent": (0.7804, 0.6855, 0.2185),  # N=8406 rows / 4 agents
    "engaged_ephemeral":   (0.7685, 0.6918, 0.3536),  # N=2115 rows / agents unrecorded
    "ephemeral":           (0.7032, 0.7995, 0.1898),  # N=277 rows / agents unrecorded
    "default":             (0.7264, 0.7934, 0.2364),  # fleet fallback (N=16 in 06-27 window)
}

# Default healthy operating point (fleet fallback for unclassified agents).
# Used by _compute_manifold when class has no measured value.
HEALTHY_OPERATING_POINT_DEFAULT: Tuple[float, float, float] = (
    BASIN_HIGH.E_min, BASIN_HIGH.I_min, 0.0
)


def get_healthy_operating_point(agent_class: str = "default") -> Tuple[float, float, float]:
    """Return class-conditional healthy (E, I, S); fall back to fleet default."""
    return HEALTHY_OPERATING_POINT_BY_CLASS.get(
        agent_class, HEALTHY_OPERATING_POINT_DEFAULT
    )


def get_s_scale(agent_class: str = "default") -> ScaleConstant:
    """Return class-conditional S_SCALE; fall back to fleet-wide default."""
    return S_SCALE_BY_CLASS.get(agent_class, S_SCALE_DEFAULT)


def get_i_scale(agent_class: str = "default") -> ScaleConstant:
    """Return class-conditional I_SCALE; fall back to fleet-wide default."""
    return I_SCALE_BY_CLASS.get(agent_class, I_SCALE_DEFAULT)


def get_e_scale(agent_class: str = "default") -> ScaleConstant:
    """Return class-conditional E_SCALE; fall back to fleet-wide default."""
    return E_SCALE_BY_CLASS.get(agent_class, E_SCALE_DEFAULT)


# Back-compat label → expected check-in interval (seconds), for residents that
# classify by unique label and have no `cadence.*` tag yet (background_tasks'
# silence detector reads it). USER-AGNOSTIC: empty in the repo — the generic
# path is the `cadence.*` tag taxonomy (background_tasks.CADENCE_FROM_TAG). Named
# residents come from the deployment-local UNITARES_CLASS_CALIBRATION overlay
# ("label_intervals"), so one deployment's roster + schedule never ships here.
LABEL_CHECKIN_INTERVALS: Dict[str, int] = {}


def get_delta_norm_max(agent_class: str = "default") -> ScaleConstant:
    """Return class-conditional manifold radius; fall back to fleet-wide default."""
    return DELTA_NORM_MAX_BY_CLASS.get(agent_class, DELTA_NORM_MAX_DEFAULT)


def _overlay_healthy_operating_point(cls: str, triple) -> None:
    HEALTHY_OPERATING_POINT_BY_CLASS[cls] = (
        float(triple[0]), float(triple[1]), float(triple[2]))


def _overlay_delta_norm_max(cls: str, val) -> None:
    DELTA_NORM_MAX_BY_CLASS[cls] = ScaleConstant(
        name=f"DELTA_NORM_MAX[{cls}]", value=float(val),
        measured_on="", corpus_size=0, percentile=None,
        provenance="overlay",
        notes="Deployment-local (UNITARES_CLASS_CALIBRATION).")


def _overlay_void_threshold(cls: str, val) -> None:
    GovernanceConfig.VOID_THRESHOLD_BY_CLASS[cls] = float(val)


def _overlay_label_interval(label: str, secs) -> None:
    LABEL_CHECKIN_INTERVALS[label] = int(secs)


# Overlay section -> how one of its entries is applied. The overlay loop guards
# every section and every entry the same way, so a new section belongs in this
# table rather than in a loop of its own, which would need its own guard.
_OVERLAY_SECTIONS = {
    "healthy_operating_point": _overlay_healthy_operating_point,
    "delta_norm_max": _overlay_delta_norm_max,
    "void_threshold": _overlay_void_threshold,
    "label_intervals": _overlay_label_interval,
}

# Everything one malformed entry can raise while being applied: TypeError (the
# wrong JSON type, e.g. null where a number belongs or a number where the
# [E, I, S] list belongs), ValueError (a non-numeric string, a NaN interval, or
# ScaleConstant's non-positive guard), IndexError / KeyError (a short or keyed
# operating point), and OverflowError — the easy one to miss, since it is not a
# ValueError: float() of an integer beyond the float range raises it, and so
# does int() of JSON's Infinity or 1e999.
_OVERLAY_ENTRY_ERRORS = (TypeError, ValueError, IndexError, KeyError, OverflowError)


def _apply_class_calibration_overlay() -> None:
    """Merge a deployment-local per-class calibration overlay into the
    class-keyed dicts, if ``UNITARES_CLASS_CALIBRATION`` names a JSON file.

    The public repo ships only generic behavior-class anchors (embodied,
    resident_persistent, engaged_ephemeral, ephemeral, default) — user-agnostic.
    A deployment that names specific residents via ``UNITARES_RESIDENTS`` (so they
    classify by their unique label) supplies their per-agent calibration HERE,
    out of the repo. Schema (every section optional)::

        {
          "healthy_operating_point": {"<class>": [E, I, S], ...},
          "delta_norm_max":          {"<class>": <float>, ...},
          "void_threshold":          {"<class>": <float>, ...},
          "label_intervals":         {"<label>": <seconds>, ...}
        }

    Fail-soft, but not silent. This runs at import on the server's eager path,
    so a raise here stops the governance server from starting. Anything
    unusable is skipped with a WARNING naming it, and whatever remains still
    applies: a file that cannot be opened or parsed as JSON, or whose top
    level is not an object, skips the whole overlay; a section that is not an
    object skips that section; an entry that does not coerce skips that entry.
    A skipped section leaves the same user-agnostic defaults in place as an
    absent one, so the warning is the only trace that tells them apart. With
    the variable unset no overlay was asked for, and nothing is logged. A null
    or empty section counts as absent, and top-level keys outside this schema
    (a ``_comment``, say) are ignored. Reading is not bounded: a path whose
    read never finishes, such as a FIFO with no writer or one whose writer
    never closes it, stalls the import, and a file too large to hold in memory
    fails it.
    """
    path = os.getenv("UNITARES_CLASS_CALIBRATION", "").strip()
    if not path:
        return
    try:
        import json
        with open(os.path.expanduser(path)) as fh:
            data = json.load(fh)
    # RecursionError, not ValueError, is what json.load raises for valid JSON
    # nested deeper than the decoder's recursion limit.
    except (OSError, ValueError, RecursionError) as e:
        logger.warning(
            "class-calibration overlay %s could not be loaded (%s: %s); "
            "applying none of it", path, type(e).__name__, e)
        return
    if not isinstance(data, dict):
        logger.warning(
            "class-calibration overlay %s is a %s, not an object; "
            "applying none of it", path, type(data).__name__)
        return

    for section, apply_entry in _OVERLAY_SECTIONS.items():
        entries = data.get(section)
        if entries is None:
            continue
        if not isinstance(entries, dict):
            # The old read, `(data.get(section) or {}).items()`, raised
            # AttributeError out of the import for any truthy non-object — a
            # list, a number, a string — and took a falsy one for no section.
            logger.warning(
                "class-calibration overlay %s: section %r is a %s, not an "
                "object; skipping it and applying the other sections",
                path, section, type(entries).__name__)
            continue
        for key, value in entries.items():
            try:
                apply_entry(key, value)
            except _OVERLAY_ENTRY_ERRORS as e:
                logger.warning(
                    "class-calibration overlay %s: %s entry %r is malformed "
                    "(%s: %s); skipping it and applying the rest",
                    path, section, key, type(e).__name__, e)


_apply_class_calibration_overlay()


# =====================================================================
# S-attractor setpoint (Stage A — EISV fixed-point calibration)
# =====================================================================
# The S equation rests at S* = (β_complexity·complexity − λ₂·C)/μ ≈ 0.091 at
# baseline (complexity=0.5), but the *measured* healthy S is 0.17–0.31 per class
# (HEALTHY_OPERATING_POINT_BY_CLASS). That offset makes the manifold readout
# unthresholdable as a control signal (a healthy agent reads ~0.17, below the
# 0.40 critical line). See docs/proposals/archive/eisv-fixed-point-calibration-gap-v0.md.
#
# Fix: decay S toward a per-class setpoint σ instead of toward 0, i.e.
# `-μ(S - σ)`. Choosing σ = healthy_S − S_SETPOINT_DRIVER_OFFSET lands the S
# equilibrium on the measured healthy S (since S* = σ + drivers/μ).
#
# ON BY DEFAULT (UNITARES_S_SETPOINT defaults to "1"; see s_setpoint_enabled()
# below, and test_get_s_setpoint_on_by_default). Set the flag to a falsey value
# to disable, in which case get_s_setpoint() returns 0.0 and the dynamics are
# byte-identical to historical behavior. This comment said OFF BY DEFAULT until
# 2026-08-19, four lines above the code that enables it — corrected because the
# consequence is load-bearing: HEALTHY_OPERATING_POINT_BY_CLASS reaches live ODE
# behavior through this path, so its calibration breadth is not shadow-only.
#
# S_SETPOINT_DRIVER_OFFSET is the baseline driver contribution to S* at
# complexity=0.5, measured 2026-06-24 via scripts/analysis/eisv_equilibrium_gap.py
# (integrated equilibrium S = 0.091). Regenerate if μ/β_complexity/λ₂ change.
S_SETPOINT_DRIVER_OFFSET: float = 0.091


def s_setpoint_enabled() -> bool:
    """Whether the per-class S setpoint is active (UNITARES_S_SETPOINT). Default ON
    (live-proven): the S equilibrium rests on the class's measured-healthy S rather
    than decaying toward ~0. Set the env to 0/false/off/"" to force the legacy -μS."""
    return os.getenv("UNITARES_S_SETPOINT", "1").strip().lower() in {"1", "true", "on", "yes"}


def phi_telemetry_only() -> bool:
    """Whether Φ is demoted to telemetry (UNITARES_PHI_TELEMETRY_ONLY). Default ON
    (live-proven; the central maths-revamp posture).

    When on, the behavioral/residual assessment is authoritative for the verdict
    and risk score whenever it is confident; Φ no longer floors them (it only
    over-flags hard work as risk — the RLHF/punish-toward-ideal shape, see
    docs/proposals/active/eisv-maths-roadmap-v0.md §8.0). Φ is still computed and
    surfaced as a telemetry field. Cold-start agents (behavioral confidence below
    the gate) still fall back to the Φ path as the prior. Because authoritative
    behavioral can only *de-escalate* relative to the Φ floor, this never
    introduces a pause — it removes Φ's over-flagging. Set the env to
    0/false/off/"" to restore Φ-floors-risk (the legacy invariant).
    """
    return os.getenv("UNITARES_PHI_TELEMETRY_ONLY", "1").strip().lower() in {"1", "true", "on", "yes"}


def grounding_shadow_enabled() -> bool:
    """Whether to shadow-compare grounded vs ungrounded canonical metrics each
    check-in (UNITARES_GROUNDING_SHADOW). Default off.

    Behavior-neutral measurement: computes what enrich_grounding would produce
    for E/I/S/coherence (incl. s_source from any supplied logprobs) BEFORE the
    persist/response stages, records the per-dimension divergence via the
    'grounding_shadow' audit event, then reverts the live metrics unless
    grounding_apply_enabled(). Lets the fleet-wide metric shift be measured
    before activation, so grounding is not switched on blind.
    """
    return os.getenv("UNITARES_GROUNDING_SHADOW", "").strip().lower() in {"1", "true", "on", "yes"}


BEHAVIORAL_SENSOR_REPAIR_V1_MODE: str = "behavioral_sensor_repair_v1"


def behavioral_sensor_repair_v1_enabled() -> bool:
    """Whether the v1 behavioral sensor defect repairs are active (UNITARES_BEHAVIORAL_SENSOR_REPAIR_V1). Default off.

    When enabled, coordinates four primary-source behavioral sensor repairs:
    1. Warm check-ins defer behavioral sensor evaluation into UNITARESMonitor.process_update
       so check-in t consumes its own continuity_metrics and drift_vector instead of t - 1.
    2. All automatic/rollup check-ins exclude complexity_divergence regardless of response
       punctuation, code fences, list items, or mentioned tool names.
    3. Non-authored substrate ticks (substrate_interpretation / substrate_observation)
       still increment BehavioralEISV.since_reading by 1 (marking held axes immediately)
       while advancing effective staleness age at 0.25 per passive tick (expiring after
       40 passive ticks instead of 10).
    4. outcome_success maps [0, 1] non-adverse outcome share onto [0.30, 1.00] (span 0.70)
       so a 100% passing outcome window reaches 1.00 instead of capping at 0.90 < cal_e.
    """
    return os.getenv("UNITARES_BEHAVIORAL_SENSOR_REPAIR_V1", "0").strip().lower() in {"1", "true", "on", "yes"}


def grounding_apply_enabled() -> bool:
    """Whether grounded E/I/S/coherence actually replace the ODE/heuristic values
    in the canonical metrics (UNITARES_GROUNDING_APPLY). Default off.

    When on, grounding runs BEFORE persist + response-build (the #1092 ordering
    fix — enrich_grounding previously ran after both consumers and was a no-op).
    LIVE-AFFECTING: turning this on shifts coherence (manifold)/E/I/S fleet-wide,
    which moves basin/verdict/risk. Validate via grounding_shadow first.

    ⛔ That validation has now been done once (2026-08-10, 7d of shadow events,
    n=5330) and the headline is NOT what this docstring implied. Two corrections:

    1. It is a coherence-only switch as deployed. E, I and S moved in 0 of 5330
       rows — every row reports `s_source=heuristic`, because no caller supplies
       logprobs. Only coherence moves, in 5330 of 5330.
    2. The blocker is a threshold, not the metric. Grounded coherence is the
       healthier signal (sd 0.285 vs the legacy 0.0077, range [0, 0.906] vs
       [0.470, 0.504]) — but `AdaptiveGovernor.make_verdict` hard-blocks below
       `tau_floor = 0.25`, which the legacy form reaches 0 times in 5330 and the
       grounded form reaches 964 times (18.09%). Live verdicts today are 6544
       safe / 8 caution / 4 high-risk / 0 hard-block.

    So enabling this flag alone would introduce hard-blocks on roughly a fifth of
    all check-ins. `tau_floor`/`tau_ref` were calibrated against a signal that
    cannot reach them and must be re-derived against the grounded distribution
    FIRST. Do not flip this to "fix" the coherence signal_degeneracy finding.

    ⛔ Correction (2026-10-15): the 18.09% above pooled two sensor instruments
    and overstated what it counts. Re-split over the 14 days to 2026-10-15
    (`grounding_shadow` events joined to the nearest non-synthetic
    `core.agent_state` row of the same identity within 10s, by persisted
    `sensor_eisv_source`):
      * behavioral: n=9,052 (209 identities), grounded p50 0.037, 63.9% below
        0.25;
      * physical: n=6,547 (1 identity), grounded p50 0.676, 0 below 0.25;
      * untagged rows: n=911, grounded p50 0.749, 32.4% below 0.25;
      * legacy coherence below 0.25 on 0 rows in every group.
    Grounding runs after the decision (run_grounding_stage, outside the update
    lock), and the governor reads the monitor's ODE coherence, not these
    metrics. So these are crossings in the persisted/returned value, not
    measured verdict changes; what APPLY would do to later decisions is
    unmeasured. Never quote a pooled figure across sensor classes.
    """
    return os.getenv("UNITARES_GROUNDING_APPLY", "").strip().lower() in {"1", "true", "on", "yes"}


def session_mirror_shadow_enabled() -> bool:
    """Whether to write session bindings, onboard pins, and identity anchors
    into the durable PostgreSQL tables (core.session_bindings,
    core.onboard_pins, core.identity_anchors) (UNITARES_SESSION_MIRROR_SHADOW).
    Default ON ("1" when unset; disabled only when explicitly set to
    "0"/"false"/"off"/"no").

    PostgreSQL is the durable primary store for session bindings, onboard pins,
    and identity anchors; optional Redis mirrors only run when Redis is
    configured and enabled. Emergency rollback off PostgreSQL-primary sessions
    requires setting BOTH UNITARES_SESSION_MIRROR_APPLY=0 AND enabling Redis
    (REDIS_ENABLED=1 or REDIS_URL) BEFORE setting
    UNITARES_SESSION_MIRROR_SHADOW=0 — setting SHADOW=0 alone while APPLY=1
    leaves session continuity misconfigured (degraded-postgres).
    """
    return os.getenv("UNITARES_SESSION_MIRROR_SHADOW", "1").strip().lower() not in {"0", "false", "off", "no"}


def session_mirror_apply_enabled() -> bool:
    """Whether the resolver reads PostgreSQL (core.session_bindings,
    core.onboard_pins, core.identity_anchors) as the primary source of truth
    (UNITARES_SESSION_MIRROR_APPLY). Default ON ("1" when unset; disabled only
    when explicitly set to "0"/"false"/"off"/"no").

    When ON, session resolution, onboard pin lookups, and identity anchor
    recovery read PostgreSQL first (with transitional read-through to Redis on
    clean PostgreSQL miss only when Redis is explicitly configured and enabled).
    Set to "0"/"false"/"off"/"no" (with Redis enabled) for emergency rollback
    to legacy Redis-first resolution. Rollback caveats: (1) rollback reads
    Redis -> core.sessions with no PostgreSQL-to-Redis backfill, so
    persist=False lazy sessions, onboard pins, and identity anchors created
    while Redis was disabled will not resolve after rollback (persisted
    core.sessions identities still resolve, and lazy clients re-onboard
    cleanly); (2) running with APPLY=0 automatically clears
    core.runtime_state (session_primary_mode) and host stamps so returning to
    APPLY=1 triggers re-reconciliation, where any PG-only rows from before
    rollback surface as pg_only_shadow (exit 4) requiring explicit
    --prefer-redis (UNITARES_PREFER_REDIS_MIGRATION=1) or --prefer-postgres
    (UNITARES_PREFER_POSTGRES_MIGRATION=1).
    """
    return os.getenv("UNITARES_SESSION_MIRROR_APPLY", "1").strip().lower() not in {"0", "false", "off", "no"}


def get_s_setpoint(agent_class: str = "default") -> float:
    """Per-class S decay target σ for the dynamics.

    Returns 0.0 when the flag is off (historical ``-μS`` behavior). When on,
    returns ``healthy_S(class) − S_SETPOINT_DRIVER_OFFSET`` clamped to ≥0, so the
    S equilibrium lands on the class's measured healthy S.
    """
    if not s_setpoint_enabled():
        return 0.0
    healthy_S = get_healthy_operating_point(agent_class)[2]
    return max(0.0, healthy_S - S_SETPOINT_DRIVER_OFFSET)


# =====================================================================
# Identity Honesty Part C — strict-mode gate
# =====================================================================
# Three ghost-creation paths are sources:
#   - PATH 0 (identity handler + middleware passthrough) accepting bare
#     agent_uuid + resume=true without proving ownership
#   - FALLBACK 2 in require_agent_id auto-generating `auto_<ts>_<uuid8>`
#   - Onboard-triggered orphan sweep catching siblings of fresh onboards
# Modes:
#   "off"    — unchanged pre-Part-C behavior (for emergency rollback)
#   "log"    — emit [IDENTITY_STRICT] warnings, do nothing else (default)
#   "strict" — reject the request with guidance, no ghost created
# Override: UNITARES_IDENTITY_STRICT env var.
IDENTITY_STRICT_MODE: str = os.getenv("UNITARES_IDENTITY_STRICT", "strict").strip().lower()

_VALID_STRICT_MODES = frozenset({"off", "log", "strict"})
if IDENTITY_STRICT_MODE not in _VALID_STRICT_MODES:
    IDENTITY_STRICT_MODE = "strict"


def identity_strict_mode() -> str:
    """Runtime accessor — respects env changes set after module load (tests)."""
    m = os.getenv("UNITARES_IDENTITY_STRICT", IDENTITY_STRICT_MODE).strip().lower()
    return m if m in _VALID_STRICT_MODES else "strict"


# =============================================================================
# PATH 1 FINGERPRINT CHECK (2026-04-20, council follow-up to identity-honesty)
# =============================================================================
#
# `client_session_id` values of form `agent-{uuid[:12]}` are algorithmically
# derivable from any UUID a caller can observe (logs, check-ins, KG metadata,
# leaked anchor files). PATH 1 (Redis cache hit) resolves that shape to the
# bound UUID with no ownership proof, so any caller who learns a UUID can
# hijack the binding.
#
# This flag controls the fingerprint cross-check added at the PATH 1 cache
# hit site. Binding-time fingerprint is written by `_cache_session`;
# resume-time fingerprint is read from the request's SessionSignals.
#
# Modes:
#   "off"    — skip the check entirely
#   "log"    — emit [PATH1_FINGERPRINT_MISMATCH] + identity_hijack_suspected
#              broadcast when the fingerprints differ; resume still proceeds
#              (default — observation phase)
#   "strict" — same events, but the mismatched resume falls through to
#              PATH 3 (new session) instead of returning the cached UUID
#
# Override: UNITARES_SESSION_FINGERPRINT_CHECK env var.
SESSION_FINGERPRINT_CHECK_MODE: str = os.getenv(
    "UNITARES_SESSION_FINGERPRINT_CHECK", "log"
).strip().lower()

_VALID_FINGERPRINT_MODES = frozenset({"off", "log", "strict"})
if SESSION_FINGERPRINT_CHECK_MODE not in _VALID_FINGERPRINT_MODES:
    SESSION_FINGERPRINT_CHECK_MODE = "log"


def session_fingerprint_check_mode() -> str:
    """Runtime accessor — respects env changes set after module load (tests)."""
    m = os.getenv(
        "UNITARES_SESSION_FINGERPRINT_CHECK", SESSION_FINGERPRINT_CHECK_MODE
    ).strip().lower()
    return m if m in _VALID_FINGERPRINT_MODES else "log"


# =============================================================================
# PREFIX-BIND FINGERPRINT MODE (#802 — per-path hardening)
# =============================================================================
# The `agent-{uuid12}` prefix shape is resolvable from a victim's UUID alone
# (logs, KG metadata, leaked anchor files), and PATH 1 resolves it to the
# bound UUID. The global UNITARES_SESSION_FINGERPRINT_CHECK cannot safely flip
# to `strict` fleet-wide because IP:UA is legitimately SHARED by co-resident
# localhost clients (e.g. the bridge + gateway, both python-httpx) — strict
# would false-reject real twins. But the prefix shape specifically warrants a
# stricter ownership check than the global default, and — unlike the global
# check — an ABSENT binding-time fingerprint on a prefix key is itself
# non-authorizing: a UUID-derivable key with no recorded fingerprint carries
# no ownership proof at all (the bind_ip_ua-absent hole at resolution.py
# PATH 1, council finding for #802).
#
# This flag scopes that stricter check to the `agent-` prefix shape only,
# leaving the global default untouched. Modes mirror the global flag and
# follow the same staged off→log→strict ramp as STRICT_IDENTITY_REQUIRED
# (#425):
#   "off"    — no per-path check (DEFAULT; behavior identical to today)
#   "log"    — emit [PATH1_FINGERPRINT_MISMATCH] + identity_hijack_suspected
#              on a prefix-key ownership failure (fingerprint mismatch OR an
#              absent binding/current fingerprint); resume still proceeds
#   "strict" — same events, but the prefix resume falls through to a fresh
#              session (PATH 3) instead of returning the cached UUID
#
# When set above the global mode, the per-path mode takes precedence for the
# prefix shape. This closes only the CROSS-fingerprint hijack; a same-
# fingerprint co-resident still passes (that residual needs the substrate/UDS
# peer-credential path — see issue #802). Redaction stays load-bearing.
# Override: UNITARES_PREFIX_BIND_FINGERPRINT env var.
PREFIX_BIND_FINGERPRINT_MODE: str = os.getenv(
    "UNITARES_PREFIX_BIND_FINGERPRINT", "off"
).strip().lower()
if PREFIX_BIND_FINGERPRINT_MODE not in _VALID_FINGERPRINT_MODES:
    PREFIX_BIND_FINGERPRINT_MODE = "off"


def prefix_bind_fingerprint_mode() -> str:
    """Runtime accessor — respects env changes set after module load (tests)."""
    m = os.getenv(
        "UNITARES_PREFIX_BIND_FINGERPRINT", PREFIX_BIND_FINGERPRINT_MODE
    ).strip().lower()
    return m if m in _VALID_FINGERPRINT_MODES else "off"


# =============================================================================
# IP:UA ONBOARD PIN CHECK MODE (PATH 2 — council follow-up to #83)
# =============================================================================
# `derive_session_key` step 7 resolves an unauthenticated `onboard()` call
# (no continuity_token, no client_session_id, no mcp/oauth/x- session headers)
# to a previously-pinned session by IP:UA fingerprint alone. On shared hosts or
# when multiple same-family agents run on one machine this silently resumes
# the prior agent's UUID — the PATH 2 analogue of the PATH 0/1 bleeds already
# closed by #78/#81/#83.
#
# Modes (mirror UNITARES_SESSION_FINGERPRINT_CHECK):
#   "off"    — skip the check entirely; pin-fallback resume proceeds silently
#   "log"    — emit [PATH2_IPUA_PIN_RESUME] + identity_hijack_suspected
#              broadcast when onboard() hits the pin fallback with no proof;
#              resume still proceeds (observation phase — pre-2026-04-21 default)
#   "strict" — same events, plus force resume=False so the onboard mints a
#              fresh identity instead of silently adopting the pinned UUID.
#              The pin itself is NOT deleted — the legitimate owner can still
#              resume by presenting a continuity_token or agent_uuid.
#              (current default — identity ontology v2 §85 retires implicit
#              cross-process-instance identity via fingerprint pin)
#
# Override: UNITARES_IPUA_PIN_CHECK env var.
IPUA_PIN_CHECK_MODE: str = os.getenv(
    "UNITARES_IPUA_PIN_CHECK", "strict"
).strip().lower()

_VALID_IPUA_PIN_MODES = frozenset({"off", "log", "strict"})
if IPUA_PIN_CHECK_MODE not in _VALID_IPUA_PIN_MODES:
    IPUA_PIN_CHECK_MODE = "strict"


def ipua_pin_check_mode() -> str:
    """Runtime accessor — respects env changes set after module load (tests)."""
    m = os.getenv(
        "UNITARES_IPUA_PIN_CHECK", IPUA_PIN_CHECK_MODE
    ).strip().lower()
    return m if m in _VALID_IPUA_PIN_MODES else "strict"
