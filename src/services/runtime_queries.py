"""Transport-neutral read/query services for core governance state."""

from __future__ import annotations

from datetime import datetime, timezone
import math
from pathlib import Path
from numbers import Real
from typing import Any, Dict, Optional

from config.governance_config import GovernanceConfig
from src.governance_glossary import describe_eisv_value, get_eisv_glossary
from src.logging_utils import get_logger
from src.mcp_handlers.shared import lazy_mcp_server as mcp_server
from src.mcp_handlers.support.naming_helpers import disambiguate_public_handle
from src.services.identity_continuity import get_identity_continuity_status

logger = get_logger(__name__)


def _resolve_agent_identity_view(
    agent_uuid: str, meta: Any
) -> tuple[str, str, str | None]:
    """Resolve the canonical handle, unique handle, and display name for an agent.

    Two handle values, deliberately kept apart:

    * ``canonical_handle`` — the ``{Model}_{date}`` bucket form exactly as
      ``identity()``/``onboard()`` and the ``agent_signature`` envelope report
      it. Anything this module emits under ``agent_id`` /
      ``structured_agent_id`` must be this value, so a single response never
      carries two values for one field name.
    * ``unique_handle`` — the same handle disambiguated with the agent's uuid8
      so same-model/same-day mints don't render as identical "duplicate"
      handles in registry/dashboard views. Emitted under its own
      ``public_handle`` key (the name ``lifecycle/query.py`` already uses),
      never under ``structured_agent_id``.

    Conflating the two is what produced the 2026-06-29 read-state report of
    "same field name, disagreeing values" (KG 2026-06-29T10:49:21.855202+00:00).
    """
    canonical_handle = (
        getattr(meta, "public_agent_id", None)
        or getattr(meta, "structured_id", None)
        or agent_uuid
    ) if meta else agent_uuid
    unique_handle = (
        disambiguate_public_handle(
            getattr(meta, "public_agent_id", None),
            getattr(meta, "structured_id", None),
            agent_uuid,
        )
        or agent_uuid
    ) if meta else agent_uuid
    display_name = (
        getattr(meta, "label", None)
        or getattr(meta, "display_name", None)
    ) if meta else None
    return canonical_handle, unique_handle, display_name


def build_eisv_semantics(metrics: Dict[str, Any], monitor: Any) -> Dict[str, Any]:
    """Build the shared EISV view for read and outcome acknowledgements."""
    return _build_eisv_semantics(metrics, monitor)


def _build_eisv_semantics(metrics: Dict[str, Any], monitor: Any) -> Dict[str, Any]:
    """Attach explicit primary/behavioral/ODE EISV views for read APIs."""
    primary_eisv = {
        "E": metrics.get("E"),
        "I": metrics.get("I"),
        "S": metrics.get("S"),
        "V": metrics.get("V"),
    }

    ode_eisv = dict(metrics.get("ode") or {})
    if not ode_eisv:
        ode_eisv = {
            "E": metrics.get("E"),
            "I": metrics.get("I"),
            "S": metrics.get("S"),
            "V": metrics.get("V"),
        }

    behavioral_eisv = None
    behavioral_confidence = 0.0
    behavioral_state_dict = None
    try:
        beh = getattr(monitor, "_behavioral_state", None)
        confidence_value = getattr(beh, "confidence", 0.0) if beh is not None else 0.0
        if beh is not None and isinstance(confidence_value, Real):
            behavioral_confidence = float(confidence_value or 0.0)
            warmup = None
            try:
                beh_dict = beh.to_dict()
                warmup = beh_dict.get("warmup")
                if isinstance(beh_dict, dict):
                    behavioral_state_dict = beh_dict
            except Exception:
                pass
            behavioral_eisv = {
                "E": float(getattr(beh, "E")),
                "I": float(getattr(beh, "I")),
                "S": float(getattr(beh, "S")),
                "V": float(getattr(beh, "V")),
                "confidence": behavioral_confidence,
                "warmup": warmup,
                # Axes with no reading on record (placeholders), and axes the
                # assessment does not score (never read, or stale).
                "unread": (behavioral_state_dict or {}).get("unread"),
                "unscored": (behavioral_state_dict or {}).get("unscored"),
                "observation_source": getattr(
                    monitor, "_behavioral_obs_source", None
                ),
                "raw_observation": (
                    {
                        # None where the sensor had no reading this check-in.
                        key: (None if value is None else float(value))
                        for key, value in zip("EIS", beh.obs_history[-1])
                    }
                    if getattr(beh, "obs_history", None)
                    else None
                ),
                "innovation": (
                    {
                        axis: (
                            round(float(val), 4)
                            if isinstance(val, Real)
                            and not isinstance(val, bool)
                            and math.isfinite(float(val))
                            else None
                        )
                        for axis in ("E", "I", "S", "V")
                        for val in (beh.last_innovation.get(axis),)
                    }
                    if getattr(beh, "obs_history", None)
                    and isinstance(getattr(beh, "last_innovation", None), dict)
                    else None
                ),
            }
    except Exception:
        behavioral_eisv = None
        behavioral_confidence = 0.0

    # Model<->body divergence (compare, don't couple). Present only for agents
    # that submit a sensor EISV (embodied like Lumen, or behavioral). The recent
    # trend is the evidence of whether the EISV mapping holds without the spring
    # forcing agreement — read per-axis (dV is expected to drift for Lumen).
    sensor_divergence = getattr(monitor, "_last_sensor_divergence", None)
    sensor_divergence_recent = None
    try:
        hist = getattr(monitor, "_sensor_divergence_history", None)
        if hist:
            sensor_divergence_recent = list(hist)[-20:]
    except Exception:
        sensor_divergence_recent = None

    primary_source = "behavioral" if behavioral_confidence >= 0.3 else "ode_fallback"
    from src.governance_glossary import explain_eisv_source
    primary_source_meta = explain_eisv_source(primary_source)
    # Per-axis provenance of the primary vector; display only.
    try:
        from src.reading_coverage import axis_readings as _axis_readings
        axis_readings_view = _axis_readings(behavioral_state_dict, primary_source)
    except Exception:
        axis_readings_view = None
    ode_diagnostics = {
        "phi": metrics.get("phi"),
        "verdict": metrics.get("verdict"),
        "coherence": metrics.get("coherence"),
        "regime": metrics.get("regime"),
        "lambda1": metrics.get("lambda1"),
        "status": metrics.get("status"),
    }

    return {
        "eisv": primary_eisv,
        "primary_eisv": primary_eisv,
        "eisv_labels": get_eisv_glossary(),
        "primary_eisv_source": primary_source,
        "primary_eisv_source_meta": primary_source_meta,
        "axis_readings": axis_readings_view,
        "behavioral_eisv": behavioral_eisv,
        "ode_eisv": ode_eisv,
        "ode_diagnostics": ode_diagnostics,
        "sensor_divergence": sensor_divergence,
        "sensor_divergence_recent": sensor_divergence_recent,
        "state_semantics": {
            "dimensions": get_eisv_glossary(),
            "flat_fields_mean": "primary_eisv",
            "primary_eisv_role": (
                "Live state to read first. Source is behavioral when confidence >= 0.3, "
                "ODE otherwise. Check primary_eisv_source for which is active."
            ),
            "behavioral_eisv_role": (
                "Primary EISV measurement when confidence >= 0.3. "
                "Observation-first EMA of agent behavior; feeds governance policy "
                "while structural ODE checks still apply."
            ),
            "ode_eisv_role": (
                "ODE controller state. Supplies the primary EISV fallback and the "
                "cold-start prior while behavioral confidence is below 0.3; also "
                "supplies structural basin, void and coherence checks. Its dynamics "
                "are used for convergence tracking and phi calculation."
            ),
            "ode_diagnostics_role": "Thermostat dynamics diagnostics (phi, regime, lambda1)",
            "sensor_divergence_role": (
                "Per-axis sensor - ODE gap (and recent trend). Evidence of whether the "
                "EISV mapping holds without coupling forcing it; read per-axis in native "
                "units (axes are not cross-comparable). Null when no sensor EISV is submitted."
            ),
            "measurement_policy_contract": (
                "EISV measurements feed governance policy; policy evaluation chooses guidance/action; "
                "enforcement is a separate runtime boundary."
            ),
            "verdict_source": primary_source,
            "verdict_source_meta": primary_source_meta,
            "verdict_source_scope": (
                "Names the primary EISV source used in the assessment, not every "
                "input to the final policy action; structural ODE checks still apply."
            ),
            "hierarchy": [
                "1. behavioral_eisv (primary when confidence >= 0.3)",
                "2. ode_eisv (fallback when behavioral data insufficient)",
            ],
        },
    }


def _generate_contextual_reflection(metrics: dict, interpreted: dict) -> str | None:
    """Generate a reflection prompt only when state warrants attention."""
    is_uninit = metrics.get('initialized') is False or metrics.get('status') == 'uninitialized'
    if is_uninit:
        return "First check-in — submit a process_agent_update to activate governance."

    verdict = metrics.get('verdict', 'proceed')
    if verdict in ('guide', 'pause', 'reject'):
        return f"Your state triggered a {verdict} verdict. What changed?"

    state = interpreted.get('state', {})
    borderline = state.get('borderline')
    if borderline:
        edges = []
        for dimension, detail in borderline.items():
            if isinstance(detail, dict) and detail.get("threshold") is not None:
                edges.append(f"{dimension} near the {detail['threshold']} mode threshold")
            else:
                edges.append(str(dimension))
        return "Near a mode-label threshold (not a risk threshold or verdict): " + ", ".join(edges) + "."

    S = metrics.get('S')
    if S is not None and S > 0.3:
        return f"Entropy is elevated ({S:.2f}). What's contributing to disorder?"

    return None


def _last_decision_action(meta: Any) -> Optional[str]:
    """The decision this agent's verdict last rode on, for explain_verdict.

    The lifecycle status decides whether a stop is in force. Paused wins over
    the check-in history. When the agent is active, a recorded stop is stale:
    pause expiry (support/pause_ttl.py) and dialectic resolution set the status
    back to active without touching `recent_decisions`, while every
    _resume_with_persistence path (quick and reviewed self_recovery, operator
    resume, agent(action='resume'), the automatic resumes) clears it. Either
    way a resumed agent proceeds until its next check-in decides. That is
    reported as "resumed" (not "proceed": no check-in decided proceed), which
    explain_verdict words as nothing blocking now; reporting nothing would
    fall back to the glossary's "Pause, reflect" and tell a resumed agent to
    pause. An agent that never checked in reports None, keeping its
    "uninitialized" wording.
    An EMPTY history on an agent that has checked in is "not_paused", not
    "resumed". `recent_decisions` is persisted with `total_updates` on every
    check-in (agent_loop_detection -> increment_update_count) and reloaded at
    startup, so a restart does not empty it. It is emptied in memory by
    clear_loop_detector_state on a recovery or resume, and it is also empty
    for an identity record that carries no persisted history. Neither case
    proves a resume, so this says only what the status establishes: nothing
    blocks the agent now.
    Any status other than paused or active (archived, deleted, waiting_input)
    refuses or holds writes for its own reasons, so no decision is reported
    there.
    """
    if meta is None:
        return None
    status = getattr(meta, "status", None)
    if status == "paused":
        return "pause"
    if status != "active":
        return None
    recent_decisions = getattr(meta, "recent_decisions", None) or []
    if not recent_decisions:
        # Never checked in: no decision exists, keep "uninitialized" wording.
        # Checked in before but no history: a recovery/resume cleared it, or
        # the identity record carries none. Claim only "not paused".
        return "not_paused" if (getattr(meta, "total_updates", 0) or 0) > 0 else None
    last = str(recent_decisions[-1]).lower()
    return "resumed" if last in {"pause", "reject"} else last


async def _read_observation_summary(agent_id: str, monitor: Any) -> dict:
    """Expose coverage of the latest durable assessment, separate from read time.

    The live monitor and latest persisted row can differ after a failed write
    or another writer's update. Keep the persisted snapshot explicitly scoped;
    do not attach its per-axis coverage to the live vector as if they were one.
    """
    beh = getattr(monitor, "_behavioral_state", None)
    updates = getattr(beh, "update_count", None)
    result = {
        "behavioral_updates": updates if isinstance(updates, int) else None,
        "latest_persisted": None,
    }
    try:
        from src import agent_storage
        from src.reading_coverage import build_reading_coverage

        row = await agent_storage.get_latest_agent_state(agent_id)
        if row is None:
            result["persistence_status"] = "no_observation"
            return result
        state = getattr(row, "state_json", None)
        state = state if isinstance(state, dict) else {}
        telemetry = state.get("eisv_telemetry")
        telemetry = telemetry if isinstance(telemetry, dict) else {}
        recorded = getattr(row, "recorded_at", None)
        if isinstance(recorded, str):
            try:
                recorded = datetime.fromisoformat(recorded.replace("Z", "+00:00"))
            except ValueError:
                recorded = None
        if isinstance(recorded, datetime):
            if recorded.tzinfo is None:
                recorded = recorded.replace(tzinfo=timezone.utc)
            age = max(0.0, (datetime.now(timezone.utc) - recorded).total_seconds())
        else:
            recorded, age = None, None
        try:
            coverage = build_reading_coverage(telemetry.get("derivation"))
        except (ValueError, TypeError, OverflowError):
            coverage = None
        result["latest_persisted"] = {
            "recorded_at": recorded.isoformat() if recorded else None,
            "age_seconds": round(age, 1) if age is not None else None,
            "epistemic_class": getattr(row, "epistemic_class", None),
            "reading_coverage": coverage,
            "coverage_status": "available" if coverage is not None else "unavailable",
        }
        result["persistence_status"] = "recorded"
    except Exception as exc:
        # A telemetry lookup cannot turn a state read into a failed read, or
        # make missing evidence look like a fresh observation.
        result["persistence_status"] = "unavailable"
        logger.debug("Observation summary unavailable: %s", type(exc).__name__)
    return result


async def _latest_checkpoint(agent_id: str) -> tuple[Optional[Dict[str, Any]], Optional[str]]:
    """The agent's newest neutral checkpoint, read from the record, or an error name."""
    from src.db import get_db

    try:
        db = get_db()
        identity = await db.get_identity(agent_id)
        if identity is None:
            return None, None
        rows = await db.list_identity_checkpoints(identity.identity_id, limit=1)
    except Exception as exc:  # noqa: BLE001 - reported in the read
        return None, type(exc).__name__
    if not rows:
        return None, None
    row = rows[0]
    recorded_at = row.get("recorded_at")
    if isinstance(recorded_at, datetime):
        recorded_at = recorded_at.astimezone(timezone.utc).isoformat()
    return {
        "checkpoint_id": row.get("checkpoint_id"),
        # seq is the per-identity order: the count of accepted checkpoints.
        "seq": row.get("seq"),
        "recorded_at": recorded_at,
    }, None


async def _no_assessor_metrics_data(agent_id: str, server) -> Dict[str, Any]:
    """check_working_state on a server with no assessor (UNITARES_CHECKIN_ASSESSOR=none).

    Identity, lifecycle and the latest checkpoint, read from the record. No
    monitor is created or hydrated, and no E/I/S/V, coherence, risk, verdict
    or margin is reported, because none is computed here.
    """
    meta = server.agent_metadata.get(agent_id)
    public_agent_id, unique_handle, display_name = _resolve_agent_identity_view(
        agent_id, meta
    )
    from src.mcp_handlers.support.pause_ttl import describe_write_gate

    data: Dict[str, Any] = {
        "agent_id": public_agent_id,
        "agent_uuid": agent_id,
        "structured_agent_id": public_agent_id,
        "assessor": "none",
    }
    if unique_handle != public_agent_id:
        data["public_handle"] = unique_handle
    if display_name:
        data["display_name"] = display_name
    if meta is not None:
        if getattr(meta, "status", None):
            data["status"] = meta.status
        if getattr(meta, "purpose", None):
            data["purpose"] = meta.purpose
    data["write_gate"] = describe_write_gate(meta)
    last_checkpoint, read_error = await _latest_checkpoint(agent_id)
    data["last_checkpoint"] = last_checkpoint
    if read_error:
        data["last_checkpoint_error"] = read_error
    try:
        from src.mcp_handlers.context import get_session_resolution_source
        data["session_continuity"] = {
            "resolution_source": get_session_resolution_source(),
        }
    except Exception:
        pass
    # A failed read leaves the history unknown; only a read that succeeded
    # and found nothing may say no checkpoint was recorded.
    if last_checkpoint:
        checkpoint_line = (
            f"Latest checkpoint: seq {last_checkpoint['seq']} at {last_checkpoint['recorded_at']}."
        )
    elif read_error:
        checkpoint_line = (
            f"The latest checkpoint could not be read ({read_error}); "
            "this does not mean none was recorded."
        )
    else:
        checkpoint_line = "No checkpoint has been recorded yet."
    data["summary"] = (
        "This server runs without a check-in assessor, so there is no state "
        "estimate, risk or verdict to report. " + checkpoint_line
    )
    # The raw payload carries the gate as write_gate; check_working_state's
    # envelope lifts it into action_summary, as on the default server. Both
    # carry writes_held.
    data["next_action"] = data["write_gate"]["note"] if data.get("status") == "waiting_input" else (
        "Record work with sync_state and outcomes with record_result; "
        "writes_held says whether a lifecycle hold applies."
    )
    if read_error:
        data["next_action"] += " The checkpoint read failed; retry this read to see the latest checkpoint."
    return data


async def get_governance_metrics_data(agent_id: str, arguments: Dict[str, Any], server=None) -> Dict[str, Any]:
    """Build plain governance metrics data for an agent."""
    server = server or mcp_server
    from src.checkin_assessor import assessor_enabled

    if not assessor_enabled():
        return await _no_assessor_metrics_data(agent_id, server)
    from src.mcp_handlers.support.param_normalization import resolve_metrics_verbosity

    verbosity = resolve_metrics_verbosity(arguments)
    lite = verbosity == "minimal"

    monitor = server.get_or_create_monitor(agent_id)
    # Heal the DB ↔ file persistence split: if the on-disk state file was
    # dropped (anyio executor stall, crash mid-write, etc.) but core.agent_state
    # has history, the monitor would otherwise report "uninitialized" forever.
    from src.agent_monitor_state import hydrate_from_db_if_fresh
    await hydrate_from_db_if_fresh(monitor, agent_id)
    # The agent's own stated-confidence trace (src/stated_confidence.py): a
    # display readout beside E/I/S/V. Absent when it has never stated one.
    stated_confidence_view = None
    try:
        from src.agent_monitor_state import hydrate_stated_confidence_if_missing
        from src.stated_confidence import trace_for_monitor

        await hydrate_stated_confidence_if_missing(monitor, agent_id)
        stated_confidence_view = trace_for_monitor(monitor)
    except Exception:
        stated_confidence_view = None
    # include_state is retained for compatibility only and has no effect. The
    # monitor's raw state dict is never requested: on success interpret_state
    # replaced it before any tier was built, but when interpretation raised it
    # survived, leaking into full and making standard emit basin/mode as
    # {"value": null}.
    metrics = monitor.get_metrics(include_state=False)

    # Zero-observation honesty (dogfood 2026-06-10, cold-caller probe):
    # everything below that ASSESSES the agent (summary, health/mode/
    # basin/trajectory/guidance, stability, regime, phi, fleet
    # calibration) is gated on this flag. On zero observations those
    # values are functions of the default seed vector — identical for
    # every fresh agent, zero information about THIS one — and
    # presenting them unlabeled beside the honest "uninitialized"
    # status fabricates a measurement that never happened. Same flag
    # the lite status/coherence/risk treatment already uses.
    is_uninitialized = (
        metrics.get("initialized") is False
        or metrics.get("status") == "uninitialized"
    )

    from src.governance_monitor import UNITARESMonitor
    from src.mcp_handlers.utils import format_metrics_report, get_calibration_feedback

    metrics["eisv_labels"] = UNITARESMonitor.get_eisv_labels()
    standardized_metrics = format_metrics_report(
        metrics=metrics,
        agent_id=agent_id,
        include_timestamp=True,
        include_context=True,
    )
    try:
        from src.mcp_handlers.context import get_session_resolution_source
        standardized_metrics["session_continuity"] = {
            "resolution_source": get_session_resolution_source(),
        }
    except Exception:
        pass

    meta = server.agent_metadata.get(agent_id)
    public_agent_id, unique_handle, display_name = _resolve_agent_identity_view(
        agent_id, meta
    )
    # An uninitialized monitor (no state, or a lost state file the DB could
    # not hydrate) has no decision to report, whatever meta's history says.
    last_decision_action = None if is_uninitialized else _last_decision_action(meta)
    # "Am I paused, and would my writes be refused?" answered from the lifecycle
    # state the write gates read, on every tier and for a fresh identity too: a
    # read-only call should not need a write to find out (AX dogfood 2026-10-16,
    # item 4). It describes the gate; it never expires a pause.
    from src.mcp_handlers.support.pause_ttl import describe_write_gate
    write_gate = describe_write_gate(meta)
    standardized_metrics["write_gate"] = write_gate
    waiting = getattr(meta, "status", None) == "waiting_input"
    # `agent_id` carries the public structured handle, never the claimed label.
    # A label is caller-asserted and has no uniqueness constraint, so feeding it
    # back as a target selector resolves through find_agent_by_label(), which
    # returns the most recently updated of any agents sharing it. The cosmetic
    # label is still reported, under `display_name`.
    standardized_metrics["agent_id"] = public_agent_id
    if public_agent_id != agent_id:
        standardized_metrics["agent_uuid"] = agent_id
    # Compatibility alias for pre-S22 clients; mirrors `agent_id` exactly, the
    # same contract identity_payloads.py states for the agent_signature block.
    standardized_metrics["structured_agent_id"] = public_agent_id
    if unique_handle != public_agent_id:
        standardized_metrics["public_handle"] = unique_handle
    if display_name:
        standardized_metrics["display_name"] = display_name
    standardized_metrics.update(_build_eisv_semantics(metrics, monitor))
    observation_summary = await _read_observation_summary(agent_id, monitor)
    standardized_metrics["observation_summary"] = observation_summary

    if meta and getattr(meta, "purpose", None):
        standardized_metrics["purpose"] = meta.purpose

    calibration_feedback = {}
    if not is_uninitialized:
        try:
            if meta:
                derived_complexity = metrics.get("complexity", None)
                if derived_complexity is not None:
                    calibration_feedback["complexity"] = {
                        "derived": derived_complexity,
                        "message": f"System-derived complexity: {derived_complexity:.2f} (based on current state)",
                    }
        except Exception as e:
            logger.debug(f"Could not add complexity calibration feedback: {e}")

        confidence_feedback = get_calibration_feedback(include_complexity=False)
        if confidence_feedback:
            calibration_feedback.update(confidence_feedback)
    if calibration_feedback:
        standardized_metrics["calibration_feedback"] = calibration_feedback

    if is_uninitialized:
        # No interpret_state call: health/mode/basin/trajectory/guidance
        # would describe the seed vector, and its borderline branch emits
        # "Pattern may be shifting" on an agent with no pattern.
        standardized_metrics["summary"] = "uninitialized | no observations yet"
        standardized_metrics["state"] = {
            "status": "pending (first check-in required)",
            "note": (
                "health/mode/basin/trajectory are withheld until the first "
                "check-in — on zero observations they would describe the "
                "default seed vector, identically for every fresh agent."
            ),
        }
        # Same treatment for the analysis blocks get_metrics() derives
        # from the seed state: real math, no agent-specific signal.
        if "stability" in standardized_metrics:
            standardized_metrics["stability"] = {
                "status": "pending (first check-in required)",
                "note": (
                    "Lyapunov analysis runs on the default seed vector until "
                    "observations accumulate; reporting it would imply a "
                    "measurement of this agent."
                ),
            }
        if "regime" in standardized_metrics:
            standardized_metrics["regime"] = None
        if "phi" in standardized_metrics:
            standardized_metrics["phi"] = None
        # _build_eisv_semantics merged seed phi/regime into the nested
        # ode_diagnostics block before this branch ran — null them there
        # too, or the full response contradicts its own top-level nulls
        # (review fold, PR #605).
        ode_diag = standardized_metrics.get("ode_diagnostics")
        if isinstance(ode_diag, dict):
            for seed_key in ("phi", "regime"):
                if seed_key in ode_diag:
                    ode_diag[seed_key] = None
        v41 = standardized_metrics.get("unitares_v41")
        if isinstance(v41, dict) and "basin" in v41:
            v41["basin"] = None
            v41["basin_note"] = "pending (first check-in required)"
    else:
        try:
            risk_score = metrics.get("risk_score")
            if risk_score is None:
                risk_score = metrics.get("latest_risk_score")
            interpreted_state = monitor.state.interpret_state(risk_score=risk_score)
            standardized_metrics["state"] = interpreted_state
            health = interpreted_state.get("health", "unknown")
            mode = interpreted_state.get("mode", "unknown")
            basin = interpreted_state.get("basin", "unknown")
            standardized_metrics["summary"] = f"{health} | {mode} | {basin} basin"
        except Exception as e:
            logger.debug(f"Could not generate state interpretation: {e}")

    try:
        from governance_core import compute_saturation_diagnostics
        from governance_core.parameters import DEFAULT_THETA

        unitares_state = monitor.state.unitaires_state
        theta = getattr(monitor.state, "unitaires_theta", None) or DEFAULT_THETA

        if unitares_state:
            from src.monitor_setpoint import setpoint_for_monitor
            sat_diag = compute_saturation_diagnostics(
                unitares_state, theta, s_setpoint=setpoint_for_monitor(monitor))
            standardized_metrics["saturation_diagnostics"] = {
                # Provenance (trust-contract §2): these are properties of
                # the ODE CONFIGURATION evaluated at the current state
                # vector — legitimate model diagnostics even pre-check-in,
                # but at zero observations the state input is the seed, so
                # the values describe the config, not this agent. Labeled,
                # not suppressed (external re-probe finding, 2026-06-11).
                "source": (
                    "config_derived (parameters + seed state — no observations yet)"
                    if is_uninitialized
                    else "derived (parameters + current state)"
                ),
                "sat_margin": sat_diag["sat_margin"],
                "dynamics_mode": sat_diag["dynamics_mode"],
                "will_saturate": sat_diag["will_saturate"],
                "at_boundary": sat_diag["at_boundary"],
                "I_equilibrium": sat_diag["I_equilibrium_linear"],
                # Disambiguate from unitares_v41.equilibrium.I_target: this is
                # the instantaneous linear fixed-point for current params/state,
                # NOT the prescribed design attractor the controller converges
                # toward (dogfood 2026-06-13: 0.52 here vs 1.0 there, side by
                # side with no label).
                "I_equilibrium_kind": "instantaneous_linear_fixed_point",
                "forcing_term_A": sat_diag["A"],
                "_interpretation": (
                    "⚠️ Positive sat_margin means push-to-boundary (logistic mode will saturate I→1)"
                    if sat_diag["sat_margin"] > 0
                    else "✓ Negative sat_margin - stable interior equilibrium exists"
                ),
                "_equilibrium_note": (
                    "I_equilibrium is the instantaneous linear fixed-point for current "
                    "params/state; it is NOT unitares_v41.equilibrium.I_target (the "
                    "prescribed design attractor the controller converges toward)."
                ),
            }
    except Exception as e:
        logger.debug(f"Could not compute saturation diagnostics: {e}")

    reflection = _generate_contextual_reflection(metrics, standardized_metrics)
    if reflection:
        standardized_metrics["reflection"] = reflection

    if verbosity == "standard":
        from src.governance_glossary import (
            explain_basin,
            explain_eisv_source,
            explain_mode,
            explain_verdict,
        )
        # Gate basin/mode on state presence — symmetric to lite path (lines
        # 346-348). When interpret_state raises, standardized_metrics["state"]
        # is absent; emitting explain_*(None) leaks {"value": null} without
        # the meaning key, which is worse than just omitting the field.
        state_present = "state" in standardized_metrics
        state = standardized_metrics.get("state", {})
        standard_metrics = {
            "agent_id": public_agent_id,
            "display_name": display_name,
        }
        standard_metrics["structured_agent_id"] = public_agent_id
        if unique_handle != public_agent_id:
            standard_metrics["public_handle"] = unique_handle
        standard_metrics.update({
            "E": metrics.get("E"),
            "I": metrics.get("I"),
            "S": metrics.get("S"),
            "V": metrics.get("V"),
            "coherence": metrics.get("coherence"),
            "verdict": explain_verdict(
                metrics.get("verdict", "uninitialized"),
                evidence_source=standardized_metrics.get("primary_eisv_source"),
                decision_action=last_decision_action,
            ),
            "risk_score": metrics.get("risk_score"),
            "primary_eisv_source": standardized_metrics.get("primary_eisv_source"),
            "primary_eisv_source_meta": explain_eisv_source(
                standardized_metrics.get("primary_eisv_source")
            ),
            "axis_readings": standardized_metrics.get("axis_readings"),
            "summary": standardized_metrics.get("summary"),
            "guidance": (
                "Submit one check-in to activate governance."
                if is_uninitialized
                else state.get("guidance")
            ),
            "write_gate": write_gate,
            "observation_summary": observation_summary,
        })
        # basin/mode are assessments — withheld for uninitialized agents
        # (the pending state dict has no basin/mode keys; explain_*(None)
        # would leak {"value": null} without a meaning).
        if state_present and not is_uninitialized:
            standard_metrics["basin"] = explain_basin(state.get("basin"))
            standard_metrics["mode"] = explain_mode(state.get("mode"))
        if public_agent_id != agent_id:
            standard_metrics["agent_uuid"] = agent_id
        if reflection:
            standard_metrics["reflection"] = reflection
        if stated_confidence_view:
            standard_metrics["stated_confidence"] = stated_confidence_view
        # Not "minimal for a quick check": on this canonical tool minimal is the
        # annotated default (per-field EISV notes, thresholds, eisv_contract)
        # and is larger than this tier, while check_working_state's minimal
        # envelope is smaller. This payload reaches both, so it names no size.
        standard_metrics["_note"] = (
            "Use verbosity='full' for diagnostics; verbosity='minimal' is the default"
        )
        if waiting:
            standard_metrics["guidance"] = standard_metrics["next_action"] = write_gate["note"]
        return standard_metrics

    standardized_metrics["_debug_lite_received"] = lite

    if lite:
        coherence = metrics.get("coherence")
        coherence_source = metrics.get("coherence_source")
        coherence_role = metrics.get("coherence_role")
        risk_score = metrics.get("risk_score")
        health = standardized_metrics.get("state", {}).get("health", "unknown")
        status_indicator = {
            "healthy": "🟢",
            "moderate": "🟡",
            "critical": "🔴",
            "unknown": "⚪",
        }.get(health, "⚪")
        # is_uninitialized computed once, function-scope, right after
        # get_metrics() — the same flag gates summary/state/stability up top.

        if is_uninitialized:
            status_display = "⚪ uninitialized"
            coherence_status = "⚪ pending (first check-in required)"
            risk_status = "⚪ pending (first check-in required)"
        else:
            status_display = f"{status_indicator} {health}"
            if coherence is None:
                coherence_status = "⚪ unknown"
            elif coherence_role == "ode_control_feedback":
                coherence_status = "⚪ legacy control feedback (not health-rated)"
            elif coherence_role == "eis_structural_measurement":
                coherence_status = "⚪ structural measurement (thresholds uncalibrated)"
            elif coherence_role == "behavioral_update_consistency":
                if coherence >= 0.50:
                    coherence_status = "🟢 good"
                elif coherence >= 0.45:
                    coherence_status = "🟡 moderate"
                else:
                    coherence_status = "🔴 low"
            else:
                coherence_status = "⚪ unknown producer (not health-rated)"
            risk_status = (
                "🟢 low" if risk_score is not None and risk_score < GovernanceConfig.RISK_APPROVE_THRESHOLD else
                "🟡 medium" if risk_score is not None and risk_score < GovernanceConfig.RISK_REVISE_THRESHOLD else
                "🔴 high" if risk_score is not None else
                "⚪ unknown"
            )

        valence_raw = metrics.get("V")
        if valence_raw is not None and valence_raw != 0:
            valence_display = round(valence_raw, 6)
        else:
            valence_display = 0.0 if valence_raw == 0 else valence_raw

        def _lite_eisv_value(dimension: str, value: Any) -> Dict[str, Any]:
            wrapped = describe_eisv_value(dimension, value)
            if "label" not in wrapped:
                return wrapped
            # Lite is numbers plus one-liners (dogfood 2026-08-20): the full
            # per-field ontology (description + user_friendly + a note that
            # duplicated the description) repeated the same contract four
            # times per response. Keep value/label/range and ONE prose line;
            # the complete per-dimension contract rides once per response in
            # `eisv_contract`, and lite=false keeps the full glossary.
            return {
                "value": wrapped.get("value"),
                "label": wrapped.get("label"),
                "range": wrapped.get("range"),
                "note": wrapped.get("user_friendly") or wrapped.get("description"),
            }

        lite_metrics = {
            "agent_id": public_agent_id,
            "display_name": display_name,
        }
        lite_metrics["structured_agent_id"] = public_agent_id
        if unique_handle != public_agent_id:
            lite_metrics["public_handle"] = unique_handle
        lite_metrics.update({
            "observation_summary": observation_summary,
            "status": status_display,
            "purpose": getattr(meta, "purpose", None),
            "summary": standardized_metrics.get("summary", "unknown"),
            "primary_eisv_source": standardized_metrics.get("primary_eisv_source"),
            "axis_readings": standardized_metrics.get("axis_readings"),
            "E": _lite_eisv_value("E", metrics.get("E")),
            "I": _lite_eisv_value("I", metrics.get("I")),
            "S": _lite_eisv_value("S", metrics.get("S")),
            "V": _lite_eisv_value("V", valence_display),
            "coherence": {
                "value": coherence,
                "range": "[0, 1]",
                "status": coherence_status,
                "source": coherence_source or "unknown",
                "role": coherence_role or "unknown",
            },
            "risk_score": {
                "value": risk_score,
                "threshold": GovernanceConfig.RISK_APPROVE_THRESHOLD,
                "status": risk_status,
            },
            "write_gate": write_gate,
        })
        if public_agent_id != agent_id:
            lite_metrics["agent_uuid"] = agent_id
        if stated_confidence_view:
            lite_metrics["stated_confidence"] = stated_confidence_view
        # Wrap mode / basin with glossary entries (#428). Bare values are
        # opaque to a cold agent; the explain_* helpers attach `meaning`
        # at point-of-use.
        from src.governance_glossary import (
            explain_basin,
            explain_eisv_source,
            explain_mode,
            explain_verdict,
        )
        lite_metrics["primary_eisv_source_meta"] = explain_eisv_source(
            standardized_metrics.get("primary_eisv_source")
        )
        # The default read must keep the resolved verdict; dropping it here
        # leaves the friendly action_summary with risk but no action/verdict.
        lite_metrics["verdict"] = explain_verdict(
            metrics.get("verdict"),
            evidence_source=standardized_metrics.get("primary_eisv_source"),
            decision_action=last_decision_action,
        )
        # mode/basin are assessments — withheld for uninitialized agents
        # (the pending state dict carries no mode/basin keys).
        if "state" in standardized_metrics and not is_uninitialized:
            lite_metrics["mode"] = explain_mode(standardized_metrics["state"].get("mode"))
            lite_metrics["basin"] = explain_basin(standardized_metrics["state"].get("basin"))
        if is_uninitialized:
            lite_metrics["verdict"] = explain_verdict("uninitialized")
            lite_metrics["guidance"] = "Submit one check-in to activate governance."
            lite_metrics["next_action"] = {
                "tool": "process_agent_update",
                "example": "process_agent_update(response_text='Completed a meaningful step', complexity=0.3)",
                "note": "get_governance_metrics is read-only; it does not initialize state.",
            }
            lite_metrics["related_tools"] = ["process_agent_update", "onboard", "identity"]
        # Agent-facing reference points — sourced from the canonical decision
        # constants so they never disagree with what governance actually does.
        # Previously hardcoded 0.5/0.75, which did NOT match the real lines
        # (RISK_APPROVE=0.45 = low/medium edge; RISK_REVISE=0.70 = the pause
        # line, not 0.75). An agent reading these as its thresholds was misled.
        lite_metrics["thresholds"] = {
            "coherence_critical": GovernanceConfig.COHERENCE_CRITICAL_THRESHOLD,
            "coherence_good": GovernanceConfig.TARGET_COHERENCE,
            "risk_medium": GovernanceConfig.RISK_APPROVE_THRESHOLD,
            "risk_high": GovernanceConfig.RISK_REVISE_THRESHOLD,
            "target_coherence": GovernanceConfig.TARGET_COHERENCE,
        }
        # One in-band contract line covers what the per-field prose used to
        # repeat — same pattern as the filtered check-in responses.
        from src.governance_glossary import EISV_INLINE_SUMMARY
        lite_metrics["eisv_contract"] = EISV_INLINE_SUMMARY
        lite_metrics["_note"] = "Use verbosity='standard' for interpreted state, or verbosity='full' for diagnostics"
        if waiting:
            lite_metrics["next_action"] = write_gate["note"]
            if is_uninitialized:
                lite_metrics["guidance"] = write_gate["note"]
        return lite_metrics

    # The full read keeps the raw verdict string (its contract), so the decision
    # that verdict rode on travels beside it; the envelope reads it before the
    # verdict value, which a guided "high-risk" would otherwise alias to pause.
    if last_decision_action is not None:
        standardized_metrics["last_decision_action"] = last_decision_action
    if stated_confidence_view:
        standardized_metrics["stated_confidence"] = stated_confidence_view

    # Circuit breaker telemetry (full verbosity only)
    try:
        from src.agent_loop_detection import get_circuit_breaker_telemetry
        from src.cache.redis_client import get_circuit_breaker as get_redis_cb
        gov_telemetry = get_circuit_breaker_telemetry()
        redis_telemetry = get_redis_cb().get_telemetry()
        standardized_metrics["circuit_breakers"] = {
            "governance": gov_telemetry,
            "redis": redis_telemetry,
        }
    except Exception as e:
        logger.debug(f"Could not gather circuit breaker telemetry: {e}")

    if waiting:
        standardized_metrics["next_action"] = write_gate["note"]
    return standardized_metrics


# Per-prefix scan ceiling for the `redis_cache.keys` health-check section.
# At 10000 keys per prefix and a typical SCAN cost of <0.1s the probe stays
# well inside the 15s budget; values past the cap are reported as "{cap}+".
_HEALTH_KEYS_CAP = 10000
_HEALTH_KEYS_SCAN_PAGE = 500


async def _bounded_scan_count(redis, pattern: str, *, cap: int = _HEALTH_KEYS_CAP, page: int = _HEALTH_KEYS_SCAN_PAGE):
    """Count keys matching `pattern` without materializing the cursor.

    Returns the integer count, or `f"{cap}+"` once the ceiling is hit.
    Caller should run multiple invocations under `asyncio.gather` for parallel fan-out.
    """
    n = 0
    async for _ in redis.scan_iter(match=pattern, count=page):
        n += 1
        if n >= cap:
            return f"{cap}+"
    return n


_LEASE_PLANE_PROBE_TIMEOUT_S = 2.0


async def _probe_lease_plane_boundary(loop) -> Dict[str, Any]:
    """Wave 2 Phase C.5: probe BEAM lease-plane /v1/health for the deep-health
    snapshot. Returns a `checks["lease_plane"]`-shaped dict.

    Failure-safe by composition: LeasePlaneClient.health_check() (Phase C,
    PR #417) never raises — it returns a typed HealthOk | HealthUnavailable.
    Wrapped here in a final try/except so even an import failure or config
    misread surfaces as `status: "error"` rather than crashing the snapshot.

    Uses `loop.run_in_executor` because the client is sync stdlib urllib —
    keeps the probe off the anyio task group entirely. Tight 2s timeout
    matches the snapshot's "fast liveness" purpose; full lease ops use the
    config-default 5s.
    """
    import os

    try:
        base_url = os.getenv("LEASE_PLANE_BASE_URL", "http://127.0.0.1:8788")
        bearer = os.getenv("LEASE_PLANE_BEARER_TOKEN", "") or ""

        # No bearer configured → this deploy doesn't have the lease-plane
        # boundary in scope. Return "unavailable" (mirrors the redis_cache
        # pattern when Redis isn't configured) so the snapshot's overall
        # status logic can pop it via the line-705 special-case rather than
        # degrading every test/CI run that doesn't have the bearer.
        if not bearer:
            return {
                "status": "unavailable",
                "ok": False,
                "url": base_url,
                "reason": "LEASE_PLANE_BEARER_TOKEN not configured",
            }

        # After the check above: the client comes from the SDK, which a server
        # without file claims need not have installed.
        from src.lease_plane import (
            HealthOk,
            LeasePlaneClient,
            LeasePlaneClientConfig,
        )

        config = LeasePlaneClientConfig(
            base_url=base_url,
            bearer_token=bearer,
            timeout_s=_LEASE_PLANE_PROBE_TIMEOUT_S,
        )
        client = LeasePlaneClient(config)
        health = await loop.run_in_executor(
            None,
            lambda: client.health_check(timeout_s=_LEASE_PLANE_PROBE_TIMEOUT_S),
        )
        if isinstance(health, HealthOk):
            return {"status": "healthy", "ok": True, "url": base_url}
        # HealthUnavailable: boundary did not confirm. Snapshot status is
        # "warning" (not "error") because the deep-health probe shouldn't
        # fail the whole snapshot just because a downstream is unhealthy —
        # the operator wants the rest of the surface visible.
        return {
            "status": "warning",
            "ok": False,
            "url": base_url,
            "reason": health.reason,
        }
    except Exception as e:  # noqa: BLE001 — probe must not poison snapshot
        return {"status": "error", "error": str(e)}


# Health statuses that are neither healthy nor a fault. A default install runs
# without optional components, and a new one has not written everything yet;
# painting either as degraded makes a working server read as failing, and
# painting it healthy would claim a component that is not there. Both are
# counted in status_breakdown and listed in operator_summary.not_configured_checks,
# and neither moves the overall status.
NOT_CONFIGURED = "not_configured"
NO_DATA_YET = "no_data_yet"
NEUTRAL_STATUSES = frozenset({NOT_CONFIGURED, NO_DATA_YET})

# Knowledge backends get_knowledge_graph() can build (src/knowledge_graph.py).
# 'postgres' is canonical; 'age' is accepted during the 1-release deprecation alias.
_KNOWN_KG_BACKENDS = frozenset({"postgres", "age"})


def _audit_log_check(audit_logger) -> Dict[str, Any]:
    """The JSONL audit log check, without calling a missing file a fault.

    The file is created by the first audit event, so on a new install it is
    absent because nothing has happened yet. It is only a fault when it cannot
    be written: the file is read-only, or it is absent and its directory is
    missing or not writable. With JSONL writes turned
    off (UNITARES_AUDIT_WRITE_JSONL=0) there is no file to expect at all.
    """
    import os

    log_file = audit_logger.log_file
    if getattr(audit_logger, "_jsonl_enabled", True) is False:
        return {
            "status": NOT_CONFIGURED,
            "audit_log_exists": log_file.exists(),
            "note": "JSONL audit writes are off (UNITARES_AUDIT_WRITE_JSONL=0).",
        }
    if log_file.exists():
        if log_file.is_file() and os.access(log_file, os.W_OK):
            return {"status": "healthy", "audit_log_exists": True}
        # Writes append to this file and only log a warning on failure, so a
        # log that is read-only, or is not a regular file at all, is an
        # ongoing loss, not a healthy one.
        return {
            "status": "warning",
            "audit_log_exists": True,
            "warning": f"Audit log {log_file} is not an appendable file; new audit events are not recorded in it.",
        }
    parent = log_file.parent
    if parent.is_dir() and os.access(parent, os.W_OK):
        return {
            "status": NO_DATA_YET,
            "audit_log_exists": False,
            "note": "No audit events written yet; the log is created by the first one.",
        }
    return {
        "status": "warning",
        "audit_log_exists": False,
        "warning": f"Audit log directory {parent} is missing or not writable.",
    }


async def get_health_check_data(arguments: Dict[str, Any], server=None) -> Dict[str, Any]:
    """Build plain health-check data for operators and transports."""
    server = server or mcp_server
    import asyncio
    import os

    from src.audit_log import audit_logger
    from src.calibration import calibration_checker
    from src.db import get_db

    checks = {}
    loop = asyncio.get_running_loop()
    continuity_status = None

    # Detect if we're in an MCP handler context (anyio task group).
    # Expensive checks (KG, Pi) block indefinitely due to nested anyio/connection pool issues.
    _in_mcp = False
    try:
        from src.mcp_handlers.context import get_session_signals
        _signals = get_session_signals()
        _in_mcp = _signals is not None and getattr(_signals, 'transport', None) == 'mcp'
    except Exception:
        pass

    try:
        pending = await loop.run_in_executor(None, lambda: calibration_checker.get_pending_updates())
        checks["calibration"] = {"status": "healthy", "pending_updates": pending}
    except Exception as e:
        checks["calibration"] = {"status": "error", "error": str(e)}


    try:
        from src.calibration_db import calibration_health_check_async
        info = await calibration_health_check_async()
        checks["calibration_db"] = {"status": "healthy", "backend": info.get("backend", "unknown"), "info": info}
    except Exception as e:
        checks["calibration_db"] = {"status": "error", "error": str(e)}


    try:
        checks["telemetry"] = await loop.run_in_executor(
            None, lambda: _audit_log_check(audit_logger)
        )
    except Exception as e:
        checks["telemetry"] = {"status": "error", "error": str(e)}


    try:
        configured = os.getenv("DB_BACKEND", "postgres").lower()
        db = get_db()
        backend_class = type(db).__name__
        init_error = None
        try:
            await db.init()
        except Exception as e:
            init_error = str(e)

        try:
            db_info = await db.health_check()
        except Exception as e:
            db_info = {"status": "error", "error": str(e)}

        db_status = db_info.get("status") if isinstance(db_info, dict) else None
        checks["primary_db"] = {
            "status": "healthy" if db_status == "healthy" else ("error" if db_status == "error" else "warning"),
            "configured_backend": configured,
            "backend_class": backend_class,
            "init_error": init_error,
            "info": db_info,
        }
    except Exception as e:
        checks["primary_db"] = {"status": "error", "error": str(e)}


    try:
        from src.audit_db import audit_health_check_async
        info = await audit_health_check_async()
        checks["audit_db"] = {"status": "healthy", "backend": info.get("backend", "unknown"), "info": info}
    except Exception as e:
        checks["audit_db"] = {"status": "error", "error": str(e)}

    try:
        from config.governance_config import session_mirror_apply_enabled
        from src.cache import (
            get_distributed_lock,
            get_redis,
            get_session_cache,
            is_redis_available,
            is_redis_enabled,
        )

        redis_available = is_redis_available()
        redis_enabled = is_redis_enabled()
        pg_primary = session_mirror_apply_enabled()
        if redis_available:
            session_cache = get_session_cache()
            dist_lock = get_distributed_lock()
            cache_health = await session_cache.health_check()
            lock_health = await dist_lock.health_check()
            checks["redis_cache"] = {
                "status": cache_health.get("status", "unknown"),
                "present": True,
                "session_cache": cache_health,
                "distributed_lock": lock_health,
                "features": ["session_cache", "distributed_locking", "rate_limiting", "metadata_cache"],
            }
            try:
                redis = await get_redis()
                if redis:
                    info = await redis.info("stats")
                    hits = info.get("keyspace_hits", 0)
                    misses = info.get("keyspace_misses", 0)
                    total_lookups = hits + misses
                    checks["redis_cache"]["stats"] = {
                        "keyspace_hits": hits,
                        "keyspace_misses": misses,
                        "keyspace_hit_rate_percent": round((hits / total_lookups) * 100, 1) if total_lookups else None,
                        "total_commands": info.get("total_commands_processed", 0),
                        "scope": "redis_instance_wide",
                        "note": "Keyspace hit/miss counts cover the whole Redis instance, not just session_cache lookups.",
                    }
                    try:
                        # Count active key prefixes in parallel with a per-prefix ceiling.
                        # `_bounded_scan_count` streams the cursor without materializing the
                        # key list and short-circuits at `cap`, returning `f"{cap}+"`.
                        labels = ("sessions", "rate_limits", "metadata", "locks")
                        patterns = ("session:*", "rate_limit:*", "agent_meta:*", "lock:*")
                        # Read cap/page from module namespace so test patches and operator
                        # overrides take effect without per-call argument plumbing.
                        results = await asyncio.gather(
                            *(_bounded_scan_count(redis, p, cap=_HEALTH_KEYS_CAP, page=_HEALTH_KEYS_SCAN_PAGE) for p in patterns),
                            return_exceptions=True,
                        )
                        keys_info: Dict[str, Any] = {}
                        for label, value in zip(labels, results):
                            if isinstance(value, BaseException):
                                keys_info[f"{label}_error"] = str(value)
                            else:
                                keys_info[label] = value
                        checks["redis_cache"]["keys"] = keys_info
                    except Exception as e:
                        checks["redis_cache"]["keys_error"] = str(e)
            except Exception as e:
                checks["redis_cache"]["stats_error"] = str(e)
        elif not redis_enabled:
            checks["redis_cache"] = {
                "status": NOT_CONFIGURED,
                "present": False,
                "note": (
                    "Redis is optional and not configured; durable session bindings, "
                    "onboard pins, identity anchors, OAuth state, and cooldowns live in PostgreSQL."
                ),
            }
        else:
            checks["redis_cache"] = {
                "status": "unavailable",
                "present": False,
                "note": (
                    "Redis is configured but unavailable; PostgreSQL remains authoritative "
                    "for durable session and identity state."
                    if pg_primary
                    else "Redis not available - using fallback modes"
                ),
            }
    except ImportError:
        checks["redis_cache"] = {
            "status": NOT_CONFIGURED,
            "present": False,
            "note": "Redis cache module not installed; durable session and runtime state live in PostgreSQL.",
        }
    except Exception as e:
        checks["redis_cache"] = {"status": "error", "present": False, "error": str(e)}

    # Wave 2 §"Lease-integration boundary hardening" — Phase C.5 (#417 follow-on).
    # Surface the Python↔BEAM lease-plane boundary in the deep-health snapshot.
    # Uses the failure-safe LeasePlaneClient.health_check() (Phase C) so a
    # transport/auth/server failure here can't propagate. The client is sync
    # stdlib urllib, so it runs in the executor — keeps the probe off the
    # anyio task group entirely (the original reason the BEAM port exists).
    checks["lease_plane"] = await _probe_lease_plane_boundary(loop)

    redis_check_status = checks.get("redis_cache", {}).get("status")
    continuity_status = get_identity_continuity_status(
        redis_present=checks.get("redis_cache", {}).get("present"),
        redis_operational=redis_check_status not in {"error", "unavailable", NOT_CONFIGURED},
        redis_configured=redis_check_status != NOT_CONFIGURED,
    )
    if (
        continuity_status.get("mode") == "postgres"
        and checks.get("primary_db", {}).get("status") != "error"
    ):
        from src.services.identity_continuity import apply_migration_091_probe

        await apply_migration_091_probe(continuity_status)
    checks["identity_continuity"] = continuity_status

    # KG check: get_knowledge_graph() acquires a PostgreSQL connection — this
    # can deadlock in the anyio context. Skip DB interaction and report
    # capability flags via class introspection.
    #
    # Two separate signals — the embedder service can be up while the active
    # backend lacks semantic_search, in which case `knowledge action=search`
    # silently routes to FTS. Surfacing both lets callers see the gap.
    try:
        embedder_ok = False
        embedder_requested = False
        configured_embedder = ""
        try:
            from src.embeddings import (
                configured_embedding_model,
                embedding_model_requested,
                embeddings_available,
            )
            embedder_ok = embeddings_available()
            embedder_requested = embedding_model_requested()
            configured_embedder = configured_embedding_model()
        except Exception:
            pass
        hybrid_on = False
        graph_expand_on = False
        rerank_on = False
        try:
            from src.reranker import reranker_enabled
            from src.retrieval import hybrid_enabled, related_expansion_enabled

            hybrid_on = bool(hybrid_enabled())
            graph_expand_on = bool(related_expansion_enabled())
            rerank_on = bool(reranker_enabled())
        except Exception:
            pass
        try:
            from src.knowledge_graph import (
                backend_supports_semantic_search,
                selected_backend_name,
            )
            backend_name = selected_backend_name()
            semantic_backend_ok = backend_supports_semantic_search()
        except Exception:
            backend_name = "unknown"
            semantic_backend_ok = False

        semantic_search_reachable = embedder_ok and semantic_backend_ok
        # No embedder installed and none asked for is how the shipped container
        # runs (requirements/docker.txt leaves sentence-transformers out):
        # search answers from Postgres FTS, which is a setup choice, not a
        # fault. Naming a model in UNITARES_EMBEDDING_MODEL asks for semantic
        # search, so a missing embedder then IS degraded, as is an embedder
        # whose backend cannot use it.
        # The neutral state also needs a backend that can serve FTS: an
        # unrecognised UNITARES_KNOWLEDGE_BACKEND makes every search raise, so
        # it stays a fault however the embedder is set up.
        backend_known = backend_name in _KNOWN_KG_BACKENDS
        # The `unitares` command brings its own model (src/local_embedding_model.py).
        from src import local_embedding_model

        own_model = local_embedding_model.local_runtime_active()
        own_model_failed = own_model and local_embedding_model.failed()
        if local_embedding_model.on_private_database() or own_model:
            # Pure-NumPy local runtime overrides external model configuration.
            embedder_requested = False
            configured_embedder = local_embedding_model.MODEL_NAME if own_model else ""

        pgvector_missing = False
        if backend_name == "postgres" and not own_model and semantic_backend_ok:
            primary_db_info = checks.get("primary_db", {}).get("info")
            if isinstance(primary_db_info, dict):
                if "embeddings_table_available" in primary_db_info:
                    if primary_db_info.get("embeddings_table_available") is False:
                        semantic_backend_ok = False
                        pgvector_missing = True
                else:
                    missing_exts = primary_db_info.get("missing_extensions")
                    vector_ext_missing = (
                        isinstance(missing_exts, (list, tuple))
                        and "vector" in missing_exts
                    )
                    table_missing = primary_db_info.get("pgvector_table_available") is False
                    if vector_ext_missing or table_missing:
                        semantic_backend_ok = False
                        pgvector_missing = True

        semantic_search_reachable = embedder_ok and semantic_backend_ok
        if semantic_search_reachable:
            kg_status = "healthy"
        elif own_model_failed:
            kg_status = "degraded"
        elif not embedder_ok and not embedder_requested and backend_known:
            kg_status = NOT_CONFIGURED
        else:
            kg_status = "degraded"
        checks["knowledge_graph"] = {
            "status": kg_status,
            "backend": backend_name,
            "embedder_available": embedder_ok,
            "semantic_backend_available": semantic_backend_ok,
            "semantic_search_reachable": semantic_search_reachable,
            "retrieval_config": {
                "embedding_model": configured_embedder or None,
                "hybrid": hybrid_on,
                "graph_expand": graph_expand_on,
                "rerank": rerank_on,
            },
        }
        if own_model_failed:
            checks["knowledge_graph"]["warning"] = (
                f"Knowledge search uses words only: {local_embedding_model.state()}. It keeps "
                "trying; to do without, set search_by_meaning = false in settings.toml."
            )
        elif kg_status == NOT_CONFIGURED and own_model:
            checks["knowledge_graph"]["note"] = (
                "Knowledge search uses words until search by meaning is ready: "
                f"{local_embedding_model.state()}."
            )
        elif kg_status == NOT_CONFIGURED and local_embedding_model.on_private_database():
            checks["knowledge_graph"]["note"] = (
                "Knowledge search uses words: search_by_meaning is off in settings.toml."
            )
        elif kg_status == NOT_CONFIGURED:
            checks["knowledge_graph"]["note"] = (
                "No embedder active, so knowledge search uses PostgreSQL "
                "full-text search (UNITARES_EMBEDDING_RUNTIME=none or unset "
                "without sentence-transformers). Pure-NumPy local MiniLM "
                "(UNITARES_EMBEDDING_RUNTIME=numpy) is the default across all "
                "install surfaces (uvx, Homebrew, Compose, Glama); "
                "docker-compose.full.yml adds optional pgvector + bge-m3."
            )
        elif not backend_known:
            checks["knowledge_graph"]["warning"] = (
                f"Unknown knowledge backend '{backend_name}': knowledge search "
                "will fail. Set UNITARES_KNOWLEDGE_BACKEND to 'postgres' (or 'auto')."
            )
        elif not embedder_ok:
            checks["knowledge_graph"]["warning"] = (
                "Embedder service not loaded — semantic search unavailable."
            )
        elif pgvector_missing:
            checks["knowledge_graph"]["warning"] = (
                "Embedder is up but pgvector extension or embeddings table is missing; "
                "set UNITARES_EMBEDDING_RUNTIME=numpy or install pgvector."
            )
        elif not semantic_backend_ok:
            checks["knowledge_graph"]["warning"] = (
                f"Embedder is up but backend '{backend_name}' has no semantic_search; "
                f"`knowledge action=search` falls back to FTS."
            )
    except Exception as e:
        checks["knowledge_graph"] = {"status": "error", "error": str(e)}

    checks["agent_metadata"] = {
        "status": "healthy",
        "backend": "postgres",
        "note": "Agent metadata stored in core.identities table (PostgreSQL)",
    }

    try:
        data_dir = Path(server.project_root) / "data"
        data_dir_exists = await loop.run_in_executor(None, lambda: data_dir.exists())
        checks["data_directory"] = {"status": "healthy" if data_dir_exists else "warning", "exists": data_dir_exists}
    except Exception as e:
        checks["data_directory"] = {"status": "error", "error": str(e)}

    # Names only, never values. Kept off the public /health route: a list of
    # credentials still at a value anyone can read is an attacker's checklist.
    # The authenticated deep snapshot and the health_check tool carry it.
    try:
        from src.insecure_defaults import insecure_defaults_status

        checks["insecure_defaults"] = insecure_defaults_status()
    except Exception as e:
        checks["insecure_defaults"] = {"status": "error", "error": str(e)}

    # Background loops that catch their own failures (src/background_task_health.py).
    try:
        from src.background_task_health import health_check as _background_task_health

        checks["background_tasks"] = _background_task_health()
    except Exception as e:
        checks["background_tasks"] = {"status": "error", "error": str(e)}

    effective_checks = dict(checks)
    redis_check = effective_checks.get("redis_cache")
    if (
        continuity_status
        and continuity_status.get("mode") == "degraded-local"
        and isinstance(redis_check, dict)
        and redis_check.get("status") == "unavailable"
    ):
        effective_checks.pop("redis_cache", None)

    # Wave 2 Phase C.5: pop lease_plane from overall-status calculation when
    # it's "unavailable" (no LEASE_PLANE_BEARER_TOKEN configured for this
    # deploy). Mirrors the redis-cache treatment: an opt-in component that
    # isn't configured shouldn't degrade the overall snapshot. A "warning"
    # or "error" status here (i.e. bearer IS configured but the BEAM is
    # unhealthy or unreachable) DOES still degrade — that's an actionable
    # signal the operator needs to see in overall status.
    lease_plane_check = effective_checks.get("lease_plane")
    if (
        isinstance(lease_plane_check, dict)
        and lease_plane_check.get("status") == "unavailable"
    ):
        effective_checks.pop("lease_plane", None)

    statuses = [c.get("status") for c in effective_checks.values()]
    # A component that is not set up, or has had nothing to record yet, is
    # neither healthy nor failing. It is counted and named below, but it does
    # not move the overall status in either direction.
    judged = [s for s in statuses if s not in NEUTRAL_STATUSES]
    overall_status = "critical" if "error" in judged else ("healthy" if all(s == "healthy" for s in judged) else "moderate")
    status_breakdown = {
        "healthy": sum(1 for s in statuses if s == "healthy"),
        "warning": sum(1 for s in statuses if s == "warning"),
        "degraded": sum(1 for s in statuses if s == "degraded"),
        "deprecated": sum(1 for s in statuses if s == "deprecated"),
        "unavailable": sum(1 for s in statuses if s == "unavailable"),
        "error": sum(1 for s in statuses if s == "error"),
        NOT_CONFIGURED: sum(1 for s in statuses if s == NOT_CONFIGURED),
        NO_DATA_YET: sum(1 for s in statuses if s == NO_DATA_YET),
    }
    failing_checks = sorted(name for name, check in effective_checks.items() if check.get("status") == "error")
    # `degraded` belongs here: the knowledge-graph check emits it when the embedder
    # or the backend's semantic_search is missing. It was absent from this set and
    # from status_breakdown above, so a degraded component pushed overall_status to
    # "moderate" while degraded_checks stayed empty and first_action still read
    # "No action needed." — a permanently non-green health check naming no cause.
    # The shipped container excludes sentence-transformers (requirements/docker.txt),
    # so that combination was the default there, not an edge case.
    degraded_checks = sorted(
        name
        for name, check in effective_checks.items()
        if check.get("status") in {"warning", "degraded", "deprecated", "unavailable"}
    )
    neutral_checks = sorted(
        name
        for name, check in effective_checks.items()
        if check.get("status") in NEUTRAL_STATUSES
    )

    first_action = "No action needed."
    continuity_mode = continuity_status.get("mode") if isinstance(continuity_status, dict) else None
    if "primary_db" in failing_checks:
        first_action = "Check PostgreSQL availability and database initialization first."
    elif "redis_cache" in failing_checks:
        if continuity_mode == "postgres":
            first_action = (
                "Check optional Redis cache connectivity or unset REDIS_URL / set REDIS_ENABLED=0; "
                "PostgreSQL remains authoritative for durable session and identity state."
            )
        elif continuity_mode == "degraded-postgres":
            first_action = (
                "Re-enable UNITARES_SESSION_MIRROR_SHADOW=1 (or unset it) for durable PostgreSQL "
                "session writes, or restore optional Redis connectivity."
            )
        else:
            first_action = (
                "Restore Redis connectivity; degraded local-only mode is for demos, "
                "not production identity continuity."
            )
    elif "knowledge_graph" in failing_checks:
        first_action = "Check knowledge graph backend and embeddings availability."
    elif failing_checks:
        first_action = f"Inspect the first failing component: {failing_checks[0]}."
    elif continuity_mode == "degraded-postgres":
        first_action = (
            "Re-enable UNITARES_SESSION_MIRROR_SHADOW=1 (or unset it) so PostgreSQL "
            "session writes match UNITARES_SESSION_MIRROR_APPLY=1."
        )
    elif isinstance(continuity_status, dict) and continuity_status.get("migration_091_missing"):
        missing_csv = ", ".join(continuity_status["migration_091_missing"])
        first_action = (
            f"Apply db/postgres/migrations/091_identity_anchors.sql "
            f"(missing {missing_csv})."
        )
    elif isinstance(continuity_status, dict) and continuity_status.get("reason") == "pg_primary_unreconciled":
        first_action = (
            "Quiesce UNITARES writers and run scripts/migration/migrate_redis_to_postgres.py "
            "(or './scripts/unitares update' on Docker Compose) to reconcile legacy Redis "
            "state and record session_primary_mode='postgres_reconciled' in core.runtime_state."
        )
    elif "redis_cache" in degraded_checks and continuity_mode == "postgres":
        first_action = (
            "Check optional Redis cache connectivity or unset REDIS_URL / set REDIS_ENABLED=0; "
            "PostgreSQL remains authoritative for durable session and identity state."
        )
    elif degraded_checks:
        first_action = f"Review the first degraded component: {degraded_checks[0]}."

    response = {
        "status": overall_status,
        "version": getattr(server, "SERVER_VERSION", "unknown"),
        "redis_present": continuity_status.get("redis_present", False),
        "identity_continuity_mode": continuity_status.get("mode", "unknown"),
        "status_breakdown": status_breakdown,
        "operator_summary": {
            "overall_status": overall_status,
            "failing_checks": failing_checks,
            "degraded_checks": degraded_checks,
            # Not set up, or nothing recorded yet: informational, never a fault.
            "not_configured_checks": neutral_checks,
            "first_action": first_action,
            "identity_continuity_mode": continuity_status.get("mode", "unknown"),
        },
        # tz-aware UTC so the health timestamp carries an explicit offset,
        # matching server_time elsewhere (dogfood 2026-06-13 P1: bare-local
        # timestamps next to +00:00 fields made duration math 6h wrong).
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }

    # Circuit breaker telemetry — surfaced in both lite and full so dashboards
    # can read trips_1h/trips_24h without needing get_governance_metrics. The
    # payload is small (three counters per breaker) so always-on is fine.
    try:
        from src.agent_loop_detection import get_circuit_breaker_telemetry
        from src.cache.redis_client import get_circuit_breaker as get_redis_cb
        response["circuit_breakers"] = {
            "governance": get_circuit_breaker_telemetry(),
            "redis": get_redis_cb().get_telemetry(),
        }
    except Exception as e:
        logger.debug(f"Could not gather circuit breaker telemetry: {e}")

    lite = arguments.get("lite", True)
    if lite:
        lite_checks = {}
        # Keys the lite payload always carries forward when present. Includes
        # the #165 capability split so operators reading the lite response can
        # see embedder_available vs semantic_backend_available without having
        # to opt into lite=false.
        lite_keys = (
            "mode", "redis_present", "present", "source_of_truth",
            "session_binding_backend", "backend", "migration_091_missing",
            "pg_primary_reconciled", "reason",
            "embedder_available", "semantic_backend_available",
            "semantic_search_reachable", "retrieval_config",
        )
        for name, check in checks.items():
            lite_checks[name] = {"status": check.get("status", "unknown")}
            for key in lite_keys:
                if key in check:
                    lite_checks[name][key] = check[key]
            if "warning" in check:
                lite_checks[name]["warning"] = check["warning"]
            if "note" in check:
                lite_checks[name]["note"] = check["note"]
        response["checks"] = lite_checks
        response["_note"] = "Use lite=false for full diagnostic detail"
    else:
        response["checks"] = checks

    return response
