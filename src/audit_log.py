"""
Audit Log for Governance System
Records all skipped lambda1 updates and auto-attestations for analysis.

JSONL is the raw truth log. PostgreSQL provides queryable indexing.
"""

import json
import math
from pathlib import Path
from datetime import datetime
from typing import Dict, Iterator, List, Optional
from dataclasses import dataclass, asdict
import fcntl
import os

# Import structured logging
from src.logging_utils import get_logger
logger = get_logger(__name__)


# Module-local strong-ref set for in-flight fire-and-forget PG audit-write
# tasks. Without this, `loop.create_task(coro)` returns a Task that CPython
# GC can collect mid-await — `_write_to_postgres` awaits asyncpg, so a
# collection between yields drops the write. Mirrors the canonical pattern
# at `src/coordination_failure_emit.py:_inflight_dedicated_writes` and
# `src/mcp_handlers/support/pause_ttl.py:_inflight_persistence_tasks`.
_inflight_pg_audit_tasks: "set" = set()


def _spawn_pg_audit_task(loop, coro) -> None:
    """Spawn coro on `loop` and pin a strong ref until it completes."""
    task = loop.create_task(coro, name="pg_audit_write")
    _inflight_pg_audit_tasks.add(task)
    task.add_done_callback(_inflight_pg_audit_tasks.discard)


def _parse_ts_naive(ts: str) -> datetime:
    """Parse an ISO timestamp and strip tzinfo for naive-naive comparison.

    Audit entries written across the lifetime of the system mix tz-naive and
    tz-aware timestamps; comparing one against ``datetime.now()`` (naive) raises
    ``TypeError``. Normalising both sides to naive lets rotation / window
    queries work uniformly. The wall-clock semantic is preserved: callers that
    care about UTC vs local already established that convention upstream when
    they wrote the entry.
    """
    parsed = datetime.fromisoformat(ts)
    if parsed.tzinfo is not None:
        parsed = parsed.replace(tzinfo=None)
    return parsed


def _iter_jsonl_reverse(path: Path, chunk_size: int = 65536) -> Iterator[str]:
    """Yield non-empty lines from a JSONL file in reverse order, lazily.

    Append-only JSONL files have monotonic-ish timestamps: callers that want a
    recent time window can read from the tail and `break` when they cross the
    cutoff, turning O(file) scans into O(window). Empty lines are skipped so a
    trailing newline is harmless.
    """
    with open(path, "rb") as f:
        f.seek(0, 2)
        pos = f.tell()
        if pos == 0:
            return
        leftover = b""
        while pos > 0:
            read_size = min(chunk_size, pos)
            pos -= read_size
            f.seek(pos)
            chunk = f.read(read_size)
            data = chunk + leftover
            lines = data.split(b"\n")
            if pos > 0:
                leftover = lines[0]
                lines = lines[1:]
            else:
                leftover = b""
            for line in reversed(lines):
                if line:
                    yield line.decode("utf-8", errors="replace")
        if leftover:
            yield leftover.decode("utf-8", errors="replace")


@dataclass
class AuditEntry:
    """Single audit log entry"""
    timestamp: str
    agent_id: Optional[str]
    event_type: str  # "lambda1_skip", "auto_attest", "calibration_check", "complexity_derivation"
    confidence: float
    details: Dict
    metadata: Optional[Dict] = None
    session_id: Optional[str] = None


# Pause sub_actions that get their own bucket in the attest_gap_suppressed
# audit event. risk_pause is the high-risk verdict pause; cirs_block is the
# CIRS oscillation block. Everything else (structural void/coherence/basin
# pauses, phase-aware pauses without a sub_action) is "other"; the raw value
# is kept alongside in original_sub_action.
_GAP_SUPPRESSED_SUB_ACTION_CLASSES = frozenset({"risk_pause", "cirs_block"})


def gap_suppressed_sub_action_class(sub_action: Optional[str]) -> str:
    """Bucket a suppressed pause's sub_action: risk_pause, cirs_block or other."""
    if sub_action in _GAP_SUPPRESSED_SUB_ACTION_CLASSES:
        return sub_action
    return "other"


# Module-level so the test suite can redirect it (tests/conftest.py); the
# env var does the same for subprocess-spawned servers.
DEFAULT_LOG_FILE = Path(os.environ.get("UNITARES_AUDIT_LOG") or Path(__file__).parent.parent / "data" / "audit_log.jsonl")


def _sanitize_strict_json(value):
    """Replace non-finite floats and float-overflowing ints so JSONL stays RFC 8259 strict JSON and Postgres jsonb succeeds."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        try:
            float(value)
            return value
        except OverflowError:
            return "<oversized int>"
    if isinstance(value, float) and not math.isfinite(value):
        return repr(value)
    if isinstance(value, dict):
        return {str(k): _sanitize_strict_json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize_strict_json(v) for v in value]
    return value


class AuditLogger:
    """Manages audit logging for governance system"""
    _event_loop = None  # Set by server at startup for executor-thread writes

    def __init__(self, log_file: Optional[Path] = None):
        if log_file is None:
            log_file = DEFAULT_LOG_FILE

        self.log_file = log_file
        self.log_file.parent.mkdir(parents=True, exist_ok=True)

        self._jsonl_enabled = os.getenv("UNITARES_AUDIT_WRITE_JSONL", "1").strip().lower() not in ("0", "false", "no")
    
    def log_lambda1_skip(self, agent_id: str, confidence: float, threshold: float, 
                         update_count: int, reason: str = None):
        """Log a skipped lambda1 update"""
        entry = AuditEntry(
            timestamp=datetime.now().isoformat(),
            agent_id=agent_id,
            event_type="lambda1_skip",
            confidence=confidence,
            details={
                "threshold": threshold,
                "update_count": update_count,
                "reason": reason or f"confidence {confidence:.3f} < threshold {threshold:.3f}"
            }
        )
        self._write_entry(entry)

    def log_grounding_shadow(self, agent_id: str, ungrounded: dict, grounded: dict,
                             sources: dict, applied: bool):
        """Shadow-compare grounded vs ungrounded canonical metrics (E/I/S/coherence).

        Records what enrich_grounding would change each dimension to, and which
        tier produced it (s_source/coherence_source/...), before the persist and
        response stages. `applied` says whether the grounded values were actually
        kept this check-in (grounding_apply_enabled) or reverted (shadow only).
        Lets the fleet-wide metric shift from activating grounding be measured.
        """
        dims = ("E", "I", "S", "coherence")
        details = {"applied": bool(applied), "sources": sources or {}}
        for d in dims:
            u, g = ungrounded.get(d), grounded.get(d)
            details[d] = {"ungrounded": u, "grounded": g,
                          "delta": (g - u) if isinstance(u, (int, float)) and isinstance(g, (int, float)) else None}
        entry = AuditEntry(
            timestamp=datetime.now().isoformat(),
            agent_id=agent_id,
            event_type="grounding_shadow",
            confidence=0.0,
            details=details,
        )
        self._write_entry(entry)

    def log_coherence_gate_shadow(self, agent_id: str, eligible: bool,
                                  v_zscore: Optional[float], would_action: Optional[str],
                                  fleet_action: Optional[str], coherence_seen: Optional[float],
                                  agrees: Optional[bool], k: dict,
                                  eligibility_reason: Optional[str] = None,
                                  statistic_version: Optional[str] = None,
                                  comparison_version: Optional[str] = None,
                                  tail: Optional[str] = None,
                                  v_standardized_residual: Optional[float] = None,
                                  v_deviation_magnitude: Optional[float] = None,
                                  deviation_direction: Optional[str] = None,
                                  current_v: Optional[float] = None,
                                  sample_count: Optional[int] = None,
                                  sample_mean: Optional[float] = None,
                                  sample_std: Optional[float] = None,
                                  effective_scale: Optional[float] = None,
                                  scale_source: Optional[str] = None,
                                  window: Optional[dict] = None,
                                  fleet_sub_action: Optional[str] = None,
                                  fleet_nearest_edge: Optional[str] = None,
                                  fleet_coherence_gated: Optional[bool] = None,
                                  fleet_gate_family: Optional[str] = None,
                                  coherence_seen_source: Optional[str] = None,
                                  coherence_seen_role: Optional[str] = None):
        """Compare a behavioral-V shadow gate against legacy coherence gates.

        Measurement only — nothing acts on this. Records what a proprioceptive
        gate WOULD have decided (`would_action`, from recent V deviation)
        next to what the fleet-constant gates actually decided (`fleet_action`),
        so the two can be compared on real traffic before either changes.

        `eligible` is False until the agent's behavioral baseline is mature
        enough to estimate its own dispersion; those rows carry agrees=None so
        they cannot be silently counted as agreement.
        See docs/proposals/active/coherence-proprioceptive-thresholds-v0.md.
        """
        entry = AuditEntry(
            timestamp=datetime.now().isoformat(),
            agent_id=agent_id,
            event_type="coherence_gate_shadow",
            confidence=0.0,
            details={
                "eligible": bool(eligible),
                "eligibility_reason": eligibility_reason,
                "statistic_version": statistic_version,
                "comparison_version": comparison_version,
                "tail": tail,
                "v_standardized_residual": v_standardized_residual,
                # Compatibility alias retained for v1-era queries. Read
                # scale_source before interpreting it as empirical sigma.
                "v_zscore": v_zscore,
                "v_deviation_magnitude": v_deviation_magnitude,
                "deviation_direction": deviation_direction,
                "current_v": current_v,
                "sample_count": sample_count,
                "sample_mean": sample_mean,
                "sample_std": sample_std,
                "effective_scale": effective_scale,
                "scale_source": scale_source,
                "window": window,
                "would_action": would_action,
                "fleet_action": fleet_action,
                "fleet_sub_action": fleet_sub_action,
                "fleet_nearest_edge": fleet_nearest_edge,
                "fleet_coherence_gated": fleet_coherence_gated,
                "fleet_gate_family": fleet_gate_family,
                "coherence_seen": coherence_seen,
                "coherence_seen_source": coherence_seen_source,
                "coherence_seen_role": coherence_seen_role,
                "agrees": agrees,
                "k": k,
            },
        )
        self._write_entry(entry)

    def log_verification_floor_shadow(self, agent_id: str, payload: Dict):
        """Record one verification-floor shadow evaluation.

        The floor runs in shadow by default (``GOVERNANCE_VERIFICATION_FLOOR_SHADOW``)
        while the floor itself is off, so that the false-positive/recall record
        its enable decision requires accumulates on live traffic. Before #2169
        that record accumulated nowhere: a firing was written onto the returned
        result dict and discarded with the process.

        Measurement only — ``applied`` is always False and nothing reads this to
        make a decision. The payload's shape is owned by
        :func:`src.verification_floor_shadow.evaluate`, which is also where the
        denominator contract is documented: the default record mode emits a row
        for every evaluation, not only for firings, because the question is a
        rate and a numerator alone cannot answer it.

        Passed through as a whole dict rather than expanded into keyword
        arguments: the instrument owns its schema (it is versioned in-band as
        ``schema``), and a 20-parameter signature would have to be edited in
        lockstep with it for no gain.
        """
        entry = AuditEntry(
            timestamp=datetime.now().isoformat(),
            agent_id=agent_id,
            event_type="verification_floor_shadow",
            confidence=0.0,
            details=dict(payload or {}),
        )
        self._write_entry(entry)

    def log_pause_auto_expired(self, agent_id: str,
                                original_paused_at: Optional[str],
                                elapsed_seconds: float):
        """Log a stale-pause auto-expiration.

        Emitted when a paused agent's status is auto-cleared at a gate
        because the pause is older than `PAUSE_AUTO_EXPIRE_SECONDS`.
        The categorizer is allowed to re-evaluate on the same call;
        if the agent is genuinely degraded, the normal circuit-breaker
        path re-pauses on the next cycle. See
        `src/mcp_handlers/support/pause_ttl.py` and
 ``.
        """
        entry = AuditEntry(
            timestamp=datetime.now().isoformat(),
            agent_id=agent_id,
            event_type="pause_auto_expired",
            confidence=0.0,
            details={
                "original_paused_at": original_paused_at,
                "elapsed_seconds": round(elapsed_seconds, 1),
            }
        )
        self._write_entry(entry)

    def log_paused_write_refused(self, agent_id: str, surface: str,
                                 paused_at: Optional[str]):
        """Log a write refused because the agent is paused.

        Before this row existed the refusal returned ``AGENT_PAUSED`` to the
        caller and left nothing in the audit trail, so the record went blank
        for exactly the agent under a pause and no reader could count how
        often a pause actually gated a write. ``surface`` names the gate:
        ``check_in`` (process_agent_update) or ``shared_memory_write``
        (knowledge store, note and mutation gates). Observation only;
        nothing reads this row to make a decision.
        """
        entry = AuditEntry(
            timestamp=datetime.now().isoformat(),
            agent_id=agent_id,
            event_type="paused_write_refused",
            confidence=0.0,
            details={
                "surface": surface,
                "paused_at": paused_at,
            },
        )
        self._write_entry(entry)

    def log_attest_gap_suppressed(self, agent_id: str, elapsed_seconds: float,
                                   risk_score: float, original_reason: str,
                                   cycles_remaining: int,
                                   confidence: float = None,
                                   original_action: Optional[str] = None,
                                   original_sub_action: Optional[str] = None):
        """Log a 'pause' decision suppressed by the gap-recovery window.

        Emitted when an attestation runs in the N cycles immediately after
        a DT_MAX-saturating wall-clock gap. The original 'pause' decision is
        downgraded to 'proceed' on the assumption that the inputs reflect a
        sleep-wake transient rather than real drift. Cycle counter decrements
        until the recovery window closes and normal pause semantics resume.

        ``original_action`` / ``original_sub_action`` record what was
        suppressed as structured fields, and ``sub_action_class`` buckets it
        (``risk_pause`` / ``cirs_block`` / ``other``), so the rate at which
        gap suppression downgrades each kind of pause can be read from the
        audit trail without parsing ``original_reason`` text. Telemetry only:
        nothing reads these fields to make a decision.
        """
        entry = AuditEntry(
            timestamp=datetime.now().isoformat(),
            agent_id=agent_id,
            event_type="attest_gap_suppressed",
            confidence=float(confidence) if confidence is not None else 0.0,
            details={
                "elapsed_seconds": round(elapsed_seconds, 1),
                "risk_score": risk_score,
                "original_reason": original_reason,
                "cycles_remaining": cycles_remaining,
                "original_action": original_action,
                "original_sub_action": original_sub_action,
                "sub_action_class": gap_suppressed_sub_action_class(original_sub_action),
            }
        )
        self._write_entry(entry)

    def log_warmup_structural_suppressed(self, agent_id: str, sub_action: str,
                                         original_reason: str, process_cycle: int,
                                         coherence: float = None, void: float = None):
        """Log a STRUCTURAL pause suppressed by the warmup grace window.

        Emitted when a void/coherence/basin (cold-ODE-transient) pause fires in
        the first few process-LOCAL cycles after a restart, but the restored
        behavioral baseline is established and judges the agent 'safe'. The pause
        is downgraded to 'proceed' on the assumption the structural metric is a
        cold-start artifact, not real degradation. Every suppression is recorded
        so an operator can audit that no genuine safety signal was masked.
        """
        entry = AuditEntry(
            timestamp=datetime.now().isoformat(),
            agent_id=agent_id,
            event_type="warmup_structural_suppressed",
            confidence=0.0,
            details={
                "sub_action": sub_action,
                "original_reason": original_reason,
                "process_cycle": process_cycle,
                "coherence": round(coherence, 4) if coherence is not None else None,
                "void": round(void, 4) if void is not None else None,
            }
        )
        self._write_entry(entry)

    def log_cold_start_risk_confirmation_evaluated(
        self,
        agent_id: str,
        risk_score: float,
        evaluation: Dict,
    ):
        """Log a shadow maturity evaluation for a cold-start risk pause.

        This event is observational.  ``actuation_applied`` is scoped to the
        dormant confirmation-deferral policy and is expected to be false until
        a separately reviewed durable confirmation transaction is implemented;
        the original policy decision continues to the existing enforcement
        boundary unchanged.
        """
        entry = AuditEntry(
            timestamp=datetime.now().isoformat(),
            agent_id=agent_id,
            event_type="cold_start_risk_confirmation_evaluated",
            confidence=float(evaluation.get("behavioral_confidence") or 0.0),
            details={
                "schema": evaluation.get("schema"),
                "risk_score": risk_score,
                "primary_driver": evaluation.get("primary_driver"),
                "measurement_phase": evaluation.get("measurement_phase"),
                "measurement_ready": evaluation.get("measurement_ready"),
                "eligible": evaluation.get("eligible"),
                "ineligibility_reason": evaluation.get("ineligibility_reason"),
                "reset_reason": evaluation.get("reset_reason"),
                "confirmation_count": evaluation.get("confirmation_count"),
                "confirmations_required": evaluation.get("confirmations_required"),
                "would_defer": evaluation.get("would_defer"),
                "confirmed": evaluation.get("confirmed"),
                "outcome": evaluation.get("outcome"),
                "independent_override": evaluation.get("independent_override"),
                "actuation_scope": evaluation.get("actuation_scope"),
                "actuation_enabled": evaluation.get("actuation_enabled"),
                "actuation_ready": evaluation.get("actuation_ready"),
                "actuation_applied": evaluation.get("actuation_applied"),
                "actuation_blocker": evaluation.get("actuation_blocker"),
                "enforcement_basis": evaluation.get("enforcement_basis"),
                "monitor_lineage": evaluation.get("monitor_lineage"),
                "lineage_status": evaluation.get("lineage_status"),
                "process_cycle": evaluation.get("process_cycle"),
                "original_decision": evaluation.get("original_decision"),
            },
        )
        self._write_entry(entry)

    def log_cold_start_epistemic_deferred(
        self,
        agent_id: str,
        risk_score: float,
        evaluation: Dict,
    ):
        """Log an enforced-boundary downgrade based on epistemic authority.

        The raw policy pause is logged separately by ``auto_attest``.  This event
        records why runtime enforcement received guidance instead, without
        conflating the stateless source guard with confirmation-shadow actuation.
        """
        entry = AuditEntry(
            timestamp=datetime.now().isoformat(),
            agent_id=agent_id,
            event_type="cold_start_epistemic_deferred",
            confidence=float(evaluation.get("behavioral_confidence") or 0.0),
            details={
                "schema": evaluation.get("schema"),
                "risk_score": risk_score,
                "applied": evaluation.get("applied"),
                "epistemic_class": evaluation.get("epistemic_class"),
                "agent_authored": evaluation.get("agent_authored"),
                "non_authoring": evaluation.get("non_authoring"),
                "primary_driver": evaluation.get("primary_driver"),
                "measurement_ready": evaluation.get("measurement_ready"),
                "independent_override": evaluation.get("independent_override"),
                "enforcement_basis": evaluation.get("enforcement_basis"),
                "original_decision": evaluation.get("original_decision"),
            },
        )
        self._write_entry(entry)

    def log_auto_attest(self, agent_id: str, confidence: float, ci_passed: bool,
                       risk_score: float, decision: str, details: Dict = None):
        """Log an auto-attestation event"""
        entry = AuditEntry(
            timestamp=datetime.now().isoformat(),
            agent_id=agent_id,
            event_type="auto_attest",
            confidence=confidence,
            details={
                "ci_passed": ci_passed,
                "risk_score": risk_score,
                "decision": decision,
                **(details or {})
            }
        )
        self._write_entry(entry)
    
    # NOTE: log_knowledge_visibility_warning removed (knowledge layer archived November 28, 2025)

    def log_concurrent_session_binding_observed(
        self,
        *,
        session_key_prefix: str,
        candidate_fingerprint_prefix: str,
        client_hint: Optional[str],
        model_type: Optional[str],
    ) -> None:
        """S13 (2026-04-25) — passive observation when derive_session_key step 7
        IP:UA pin lookup matches. Distinct from the active-alert
        identity_hijack_suspected event: this fires whenever a pin match
        happens (even with proof signal), to build the dataset of
        multi-agent-on-same-machine concurrency. Hijack alerts remain the
        active-attack signal; this event is the observation channel.
 S13.
        """
        entry = AuditEntry(
            timestamp=datetime.now().isoformat(),
            agent_id=None,
            event_type="concurrent_session_binding_observed",
            confidence=1.0,
            details={
                "session_key_prefix": session_key_prefix,
                "candidate_fingerprint_prefix": candidate_fingerprint_prefix,
                "client_hint": client_hint,
                "model_type": model_type,
            },
        )
        self._write_entry(entry)

    def log_identity_resolution_observed(
        self,
        *,
        agent_uuid: Optional[str],
        resolution_source: Optional[str],
        pin_match_scope: Optional[str] = None,
        pin_entry_present: Optional[bool] = None,
        pin_fingerprint_match: Optional[bool] = None,
        pin_entry_age_seconds: Optional[int] = None,
        token_iat: Optional[int] = None,
        token_exp: Optional[int] = None,
        token_age_seconds: Optional[int] = None,
        proof_origin: Optional[str] = None,
        csid_transport_injected: Optional[bool] = None,
    ) -> None:
        """Record one observation per onboard/resume identity resolution.

        Fields answer "what won, and what would the pin path have done if
        we'd checked it?" — needed to discriminate the masking hypothesis
        for the 30-min sliding pin TTL from the alternative explanations
        (pin expired absolutely / fingerprint legitimately changed).

        ``pin_*`` fields populated when a shadow lookup ran (winning path was
        not the pin itself). ``token_*`` fields populated when a continuity
        token was presented at resume. ``agent_uuid`` may be None when the
        resolution did not bind to a known agent (e.g., onboard that minted
        a fresh identity has it set; pre-bind diagnostics may not).

        ``proof_origin`` ("caller_asserted" | "server_inferred") and
        ``csid_transport_injected`` make the #807 over-claim countable: how
        many tokenless prefix-echo resolves stamp the strong/``caller_proven``
        label (caller_proven = proof_origin == "caller_asserted") versus the
        honestly-weaker transport-injected ones. Lets a burn-in size the
        cross-process subset without changing any tier or write gate.
        """
        entry = AuditEntry(
            timestamp=datetime.now().isoformat(),
            agent_id=agent_uuid,
            event_type="identity_resolution_observed",
            confidence=1.0,
            details={
                "resolution_source": resolution_source,
                "pin_match_scope": pin_match_scope,
                "pin_entry_present": pin_entry_present,
                "pin_fingerprint_match": pin_fingerprint_match,
                "pin_entry_age_seconds": pin_entry_age_seconds,
                "token_iat": token_iat,
                "token_exp": token_exp,
                "token_age_seconds": token_age_seconds,
                "proof_origin": proof_origin,
                "csid_transport_injected": csid_transport_injected,
            },
        )
        self._write_entry(entry)

    def log_session_resolve_miss_observed(
        self,
        *,
        session_key: str,
        resolution_source: Optional[str],
        reason: str,
        resume: bool,
        force_new: bool,
        token_agent_uuid_present: bool,
        client_hint: Optional[str] = None,
        model_type: Optional[str] = None,
        suppressed_since_last: int = 0,
        suppressed_last_at: Optional[str] = None,
    ) -> None:
        """Record PATH 2 fail-closed misses as structured audit telemetry.

        S21-b/M7: the log line is useful for operators watching one process,
        but audit reconstruction needs a queryable event keyed to the rejected
        session. This event is intentionally separate from
        concurrent_session_binding_observed: a missing session row is not, by
        itself, evidence of a concurrent binding.

        ``suppressed_since_last`` is how many identical misses (same session
        key and reason) the resolver throttled since the previous row for that
        key. A row with ``resolution_source="throttle_flush"`` is not a miss:
        it only carries the pending count for a key that went quiet. The total
        is rows that are not flushes plus ``sum(suppressed_since_last)`` over
        all rows. It is a lower bound: counts still pending at process exit
        are lost (at most one window per key). ``suppressed_last_at`` is the
        wall time of the last suppressed miss; bucket a flush row's count by it
        rather than by the row timestamp. The row timestamp stays append time
        on purpose: backward-scanning readers stop at the first pre-cutoff row.
        """
        entry = AuditEntry(
            timestamp=datetime.now().isoformat(),
            agent_id=None,
            event_type="session_resolve_miss_observed",
            confidence=1.0,
            session_id=session_key,
            details={
                "session_key_prefix": session_key[:20],
                "resolution_source": resolution_source,
                "reason": reason,
                "resume": resume,
                "force_new": force_new,
                "token_agent_uuid_present": token_agent_uuid_present,
                "client_hint": client_hint,
                "model_type": model_type,
                "suppressed_since_last": suppressed_since_last,
                "suppressed_last_at": suppressed_last_at,
            },
        )
        self._write_entry(entry)

    def log_continuity_token_deprecated_accept(
        self,
        *,
        agent_id: str,
        caller_channel: Optional[str],
        caller_model_type: Optional[str],
        issued_at: int,
        accepted_at: int,
        agent_uuid: str,
    ) -> None:
        """S1-a (2026-04-24) — grace-period telemetry for cross-instance token resume.

        Fires when a caller invokes onboard() with a continuity_token and
        without force_new=true. The retired cross-process-instance resume path.
        """
        lifetime_seconds = max(0, int(accepted_at) - int(issued_at))
        entry = AuditEntry(
            timestamp=datetime.now().isoformat(),
            agent_id=agent_id,
            event_type="continuity_token_deprecated_accept",
            confidence=1.0,
            details={
                "caller_channel": caller_channel,
                "caller_model_type": caller_model_type,
                "issued_at": int(issued_at),
                "accepted_at": int(accepted_at),
                "lifetime_seconds": lifetime_seconds,
                "agent_uuid": agent_uuid,
            },
        )
        self._write_entry(entry)

    def log_path0_token_accept_observed(
        self,
        *,
        agent_uuid: str,
        resume_source: str,
        token_iat: Optional[int],
        token_exp: Optional[int],
        token_age_seconds: Optional[int],
        expired: bool,
        seconds_past_exp: Optional[int],
    ) -> None:
        """Observation: a PATH 0 resume accepted a continuity_token as proof.

        PATH 0 does not enforce token expiry (PR #42). This event counts how
        often an expired-but-signed token is what proved ownership, so a later
        decision on enforcing expiry rests on data. It changes no acceptance.
        """
        entry = AuditEntry(
            timestamp=datetime.now().isoformat(),
            agent_id=agent_uuid,
            event_type="path0_token_accept_observed",
            confidence=0.0,  # observation, not a prediction: keep it out of calibration
            details={
                "resume_source": resume_source,
                "token_iat": token_iat,
                "token_exp": token_exp,
                "token_age_seconds": token_age_seconds,
                "expired": bool(expired),
                "seconds_past_exp": seconds_past_exp,
            },
        )
        self._write_entry(entry)

    def log_mirror_signal_emit(
        self,
        *,
        agent_id: Optional[str],
        session_id: Optional[str] = None,
        update_index: Optional[int],
        response_mode: Optional[str],
        surfaced: bool,
        signals: List[Dict],
    ) -> None:
        """Phase 0 mirror-effectiveness instrumentation (mirror-effectiveness-measurement-v0).

        Records, per check-in that fired at least one structured mirror signal,
        what fired and whether the agent actually saw it. ``surfaced`` is the
        lever: it is True only when the resolved ``response_mode`` was ``mirror``.
        Agents on minimal/compact/standard/full compute the same signals (the
        enrichment runs before mode filtering) but never see them — they are the
        natural shadow control the Phase 1 analysis joins against.

        Each entry in ``signals`` is a structured trigger record:
        ``{"signal_type", "metric", "value", "threshold", ...}``.
        """
        entry = AuditEntry(
            timestamp=datetime.now().isoformat(),
            agent_id=agent_id,
            session_id=session_id,
            event_type="mirror_signal.emit",
            confidence=1.0,
            details={
                "update_index": update_index,
                "response_mode": response_mode,
                "surfaced": bool(surfaced),
                "signals": signals,
            },
        )
        self._write_entry(entry)

    def log_consultation(
        self,
        *,
        agent_id: Optional[str],
        record: Dict,
    ) -> None:
        """Record that an advisory consultation happened, never what was said.

        ``record`` is the envelope built by
        ``consultation._consultation_record``: route, policy, outcome, and
        keyed hashes of the brief, the constructed prompt and the returned
        advice. The key goes only to the caller, so a reader of this row
        cannot test a guessed brief against its hashes, while the caller (or
        anyone holding its transcript) can prove which exchange the row
        describes.

        Postgres only, deliberately not JSONL. Several JSONL readers take the
        agent's recent entries without an event_type filter (the dialectic
        calibration lookup of confidence-at-pause, the learning-context
        ``recent_decisions`` window), and the rotated JSONL archive is never
        pruned. The cost is the documented fire-and-forget loss window: with
        no running event loop the row is dropped.

        Inference calls no longer run a synthetic Energy-accounting
        ``process_update`` or write an ``auto_attest`` row (#2484); this event
        records ``consult`` calls, and ``log_inference_call`` records direct
        ``call_model`` and ``delegate_inference`` calls.
        """
        entry = AuditEntry(
            timestamp=datetime.now().isoformat(),
            agent_id=agent_id,
            event_type="consultation",
            # 0.0, not 1.0: the Postgres confidence readers
            # (get_latest_confidence_before, outcome calibration scoring)
            # take the newest row with confidence > 0 of any type, and a
            # consultation is not a confidence claim by the agent.
            confidence=0.0,
            details=record,
        )
        self._schedule_postgres_write(asdict(entry))

    async def record_agent_mail_read(
        self, *, agent_id: Optional[str], details: Dict, timeout_s: float = 5.0,
    ) -> None:
        """Record that an agent read the agent mailbox, never what it read.

        ``details`` names the action, the credential that admitted the request,
        and for a read the message id and trust tier, so the operator can see
        who opened which message. Subjects, senders and bodies are left out.

        Unlike the fire-and-forget events above, this write is awaited and
        raises when it does not land: agent_mail returns mail only after its
        record is in Postgres, so no read goes unrecorded. Postgres only, for
        the reason given on ``log_consultation``.
        """
        import asyncio

        from src.audit_db import append_audit_event_async

        entry = AuditEntry(
            timestamp=datetime.now().isoformat(),
            agent_id=agent_id,
            event_type="agent_mail_read",
            confidence=0.0,
            details=details,
        )
        written = await asyncio.wait_for(append_audit_event_async(asdict(entry)), timeout=timeout_s)
        if written is False:
            raise RuntimeError("agent_mail_read audit event was not stored")

    def log_inference_call(
        self,
        *,
        agent_id: Optional[str],
        record: Dict,
    ) -> None:
        """Record a direct ``call_model`` or ``delegate_inference`` call (#2484).

        Replaces the synthetic ``process_update`` / ``auto_attest`` write that
        the raw inference services previously ran on caller state. Carries
        route, privacy class, and outcome metadata (built by
        ``inference_outcome.build_inference_call_record``), never prompt or
        response text.

        Postgres only with ``confidence=0.0`` for the same reasons as
        :meth:`log_consultation`: JSONL and Postgres confidence readers must
        not mistake an inference tool call for an agent check-in or forecast.
        """
        entry = AuditEntry(
            timestamp=datetime.now().isoformat(),
            agent_id=agent_id,
            event_type="inference_call",
            confidence=0.0,
            details=record,
        )
        self._schedule_postgres_write(asdict(entry))

    def log_threshold_modification(
        self,
        *,
        agent_id: str,
        event_type: str,
        details: Dict,
        session_id: Optional[str] = None,
    ) -> None:
        """Record an administrative runtime threshold modification attempt or result.

        ``event_type`` is ``"threshold_modification_attempt"`` or
        ``"threshold_modification_success"``. Written to both JSONL and Postgres
        (with non-finite floats sanitized so strict JSONL parsers and Postgres
        ``jsonb`` inserts never drop a rejected ``NaN``/``Infinity`` attempt).
        ``confidence=0.0`` keeps Postgres ``confidence > 0`` readers out, and
        dialectic calibration filters JSONL entries to ``auto_attest``.
        """
        if event_type not in (
            "threshold_modification_attempt",
            "threshold_modification_success",
        ):
            raise ValueError(f"Unsupported threshold audit event_type: {event_type}")
        entry = AuditEntry(
            timestamp=datetime.now().isoformat(),
            agent_id=agent_id,
            session_id=session_id,
            event_type=event_type,
            confidence=0.0,
            details=_sanitize_strict_json(dict(details or {})),
        )
        self._write_entry(entry)

    def _write_entry(self, entry: AuditEntry):
        """Write audit entry to JSONL log file with locking.

        Postgres persistence is intentionally fire-and-forget: JSONL is the
        durable local truth, and DB write loss is accepted in exchange for
        keeping audit logging off latency-sensitive handler paths.
        """
        entry_dict = asdict(entry)
        # A keyed client_session_id authenticates as its agent; neither the
        # JSONL file nor the Postgres row may hold it (stable_session.py).
        from src.mcp_handlers.identity.stable_session import audit_reference

        entry_dict["session_id"] = audit_reference(entry_dict.get("session_id"))
        try:
            # Raw truth: JSONL append (serialize before write so a failure cannot leave a partial line)
            if self._jsonl_enabled:
                serialized = json.dumps(entry_dict)
                with open(self.log_file, 'a') as f:
                    # Acquire exclusive lock
                    fcntl.flock(f.fileno(), fcntl.LOCK_EX)
                    try:
                        f.write(serialized + '\n')
                        f.flush()
                        os.fsync(f.fileno())
                    finally:
                        fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        except Exception as e:
            # Don't crash on audit log failures
            logger.warning(f"Could not write audit log: {e}", exc_info=True)

        self._schedule_postgres_write(entry_dict)

    def _schedule_postgres_write(self, entry_dict: dict) -> None:
        """Fire-and-forget Postgres write; see ``_write_entry`` for the tradeoff.

        The task is pinned in `_inflight_pg_audit_tasks` until done so
        CPython GC can't collect it mid-await — bare create_task is a
        documented P001 hazard (Watcher #69f2ccbc, 2026-05-18).
        """
        try:
            import asyncio
            try:
                loop = asyncio.get_running_loop()
                # In event loop thread — schedule directly
                _spawn_pg_audit_task(loop, self._write_to_postgres(entry_dict))
            except RuntimeError:
                # In executor thread — schedule back to main loop
                loop = self.__class__._event_loop
                if loop is not None and loop.is_running():
                    coro = self._write_to_postgres(entry_dict)
                    loop.call_soon_threadsafe(_spawn_pg_audit_task, loop, coro)
        except Exception:
            pass  # No event loop at all (tests, CLI)

    async def _write_to_postgres(self, entry_dict: dict):
        """Fire-and-forget Postgres audit write."""
        try:
            from src.audit_db import append_audit_event_async
            await append_audit_event_async(entry_dict)
        except Exception as e:
            logger.warning(f"Postgres audit write failed (non-fatal): {e}")

    def rotate_log(self, max_age_days: int = 30):
        """
        Rotate audit log: archive old entries, keep recent ones.
        
        Args:
            max_age_days: Keep entries newer than this many days
        """
        if not self.log_file.exists():
            return
        
        from datetime import timedelta
        cutoff_time = datetime.now() - timedelta(days=max_age_days)
        
        # Create archive directory
        archive_dir = self.log_file.parent / "audit_log_archive"
        archive_dir.mkdir(exist_ok=True)
        
        # Archive old entries
        archived_file = archive_dir / f"audit_log_{datetime.now().strftime('%Y%m%d')}.jsonl"
        recent_entries = []
        
        try:
            with open(self.log_file, 'r') as f:
                for line in f:
                    try:
                        entry_dict = json.loads(line.strip())
                        entry_time = _parse_ts_naive(entry_dict['timestamp'])

                        if entry_time < cutoff_time:
                            # Archive old entry
                            with open(archived_file, 'a') as af:
                                af.write(line)
                        else:
                            # Keep recent entry
                            recent_entries.append(line)
                    except (json.JSONDecodeError, KeyError, ValueError):
                        continue
            
            # Rewrite log file with only recent entries
            with open(self.log_file, 'w') as f:
                f.writelines(recent_entries)
            
            return len(recent_entries), archived_file
        except Exception as e:
            logger.warning(f"Could not rotate log: {e}", exc_info=True)
            return None, None
    
    def query_audit_log(self, agent_id: Optional[str] = None,
                       event_type: Optional[str] = None,
                       start_time: Optional[str] = None,
                       end_time: Optional[str] = None,
                       limit: int = 1000) -> List[Dict]:
        """
        Query audit log with filters.
        
        Args:
            agent_id: Filter by agent ID
            event_type: Filter by event type ("lambda1_skip", "auto_attest", "calibration_check")
            start_time: ISO format timestamp (inclusive)
            end_time: ISO format timestamp (inclusive)
            limit: Maximum number of entries to return
        """
        if not self.log_file.exists():
            return []
        
        results = []

        try:
            start_dt = _parse_ts_naive(start_time) if start_time else None
            end_dt = _parse_ts_naive(end_time) if end_time else None

            for line in _iter_jsonl_reverse(self.log_file):
                if len(results) >= limit:
                    break
                try:
                    entry_dict = json.loads(line)
                    entry_ts = entry_dict.get('timestamp')
                    entry_time = _parse_ts_naive(entry_ts) if entry_ts else None

                    if start_dt and entry_time is not None and entry_time < start_dt:
                        break

                    if agent_id and entry_dict.get('agent_id') != agent_id:
                        continue
                    if event_type and entry_dict.get('event_type') != event_type:
                        continue
                    if end_dt and entry_time is not None and entry_time > end_dt:
                        continue

                    results.append(entry_dict)
                except (json.JSONDecodeError, KeyError):
                    continue
        except Exception as e:
            logger.warning(f"Could not query audit log: {e}", exc_info=True)
            return []

        return results
    
    def get_skip_rate_metrics(self, agent_id: Optional[str] = None, 
                             window_hours: int = 24) -> Dict:
        """Calculate skip rate metrics from audit log"""
        from datetime import timedelta
        cutoff_time = datetime.now() - timedelta(hours=window_hours)

        if not self.log_file.exists():
            return {
                "total_skips": 0,
                "total_updates": 0,
                "skip_rate": 0.0,
                "avg_confidence": 0.0,
                "suspicious": False
            }
        
        total_skips = 0
        total_updates = 0
        confidence_sum = 0.0
        confidence_count = 0
        
        try:
            for line in _iter_jsonl_reverse(self.log_file):
                try:
                    entry_dict = json.loads(line)
                    entry_time = _parse_ts_naive(entry_dict['timestamp'])

                    if entry_time < cutoff_time:
                        break

                    if agent_id and entry_dict['agent_id'] != agent_id:
                        continue

                    if entry_dict['event_type'] == 'lambda1_skip':
                        total_skips += 1
                        confidence_sum += entry_dict['confidence']
                        confidence_count += 1
                    elif entry_dict['event_type'] == 'auto_attest':
                        total_updates += 1
                except (json.JSONDecodeError, KeyError):
                    continue
        except Exception as e:
            logger.warning(f"Could not read audit log: {e}", exc_info=True)
            return {"error": str(e)}
        
        avg_confidence = confidence_sum / confidence_count if confidence_count > 0 else 0.0
        skip_rate = total_skips / (total_skips + total_updates) if (total_skips + total_updates) > 0 else 0.0
        
        # Suspicious pattern: low skip rate but low average confidence (configurable thresholds)
        from config.governance_config import config
        suspicious = (skip_rate < config.SUSPICIOUS_LOW_SKIP_RATE and 
                     avg_confidence < config.SUSPICIOUS_LOW_CONFIDENCE and 
                     total_skips + total_updates > 10)
        
        return {
            "total_skips": total_skips,
            "total_updates": total_updates,
            "skip_rate": skip_rate,
            "avg_confidence": avg_confidence,
            "suspicious": suspicious,
            "window_hours": window_hours
        }


# Global audit logger instance
audit_logger = AuditLogger()


def get_audit_log() -> AuditLogger:
    """Return the process-global :class:`AuditLogger` instance."""
    return audit_logger
