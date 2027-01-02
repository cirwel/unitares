"""
Agent monitor state management.

Monitor instances, state file I/O (save/load), per-agent state persistence.
"""

from __future__ import annotations

import os
import json
import math
import tempfile
import time
import fcntl
import asyncio
from pathlib import Path

from src.logging_utils import get_logger
from src.agent_metadata_model import project_root
from src.governance_monitor import UNITARESMonitor

logger = get_logger(__name__)

# Budget for the file-write executor await. If the anyio task group stalls
# the event loop (see docs anyio-deadlock note), we'd rather degrade than
# hang the handler. hydrate_from_db_if_fresh heals the missed save on the
# next monitor load, so dropping one write is no longer catastrophic.
STATE_SAVE_TIMEOUT_SECONDS = 2.0

# Store monitors per agent (shared mutable dict)
monitors: dict[str, UNITARESMonitor] = {}

# Process-local registry of agents whose DB state may be ahead of in-memory
# monitor state (e.g. commit cancellation or failed reconcile when no monitor
# object was cached yet), so assess_eisv still fail-closes before stepping.
_AGENTS_NEEDING_DB_RECONCILE: set[str] = set()


def mark_agent_needs_db_reconcile(agent_id: str) -> None:
    """Mark an agent as requiring PostgreSQL reconciliation before further ODE stepping."""
    if agent_id:
        _AGENTS_NEEDING_DB_RECONCILE.add(agent_id)


def agent_needs_db_reconcile(agent_id: str) -> bool:
    """Return True if this agent has a pending mandatory DB reconciliation."""
    return bool(agent_id and agent_id in _AGENTS_NEEDING_DB_RECONCILE)


def clear_agent_needs_db_reconcile(agent_id: str) -> None:
    """Clear the process-local mandatory DB reconciliation mark after confirmed sync."""
    _AGENTS_NEEDING_DB_RECONCILE.discard(agent_id)


def get_state_file(agent_id: str) -> Path:
    """
    Get path to state file for an agent.

    Uses organized structure: data/agents/{agent_id}_state.json

    Provides automatic migration: if file exists in old location (data/ root),
    it will be automatically moved to new location on first access.
    """
    new_path = Path(project_root) / "data" / "agents" / f"{agent_id}_state.json"
    old_path = Path(project_root) / "data" / f"{agent_id}_state.json"

    if not new_path.exists() and old_path.exists():
        try:
            new_path.parent.mkdir(parents=True, exist_ok=True)
            old_path.rename(new_path)
            logger.info(f"Migrated {agent_id} state file to agents/ subdirectory")
        except Exception as e:
            logger.warning(f"Could not migrate {agent_id} state file: {e}", exc_info=True)
            return old_path

    return new_path


def _write_state_file(state_file: Path, state_data: dict) -> None:
    """Atomically write the state file.

    Write to a tempfile in the same directory, fsync, then os.replace onto
    the final path. Prevents zero-byte / truncated files if the process is
    killed mid-write (which would leave loaders seeing a corrupt JSON and
    silently falling back to None).
    """
    state_file.parent.mkdir(parents=True, exist_ok=True)
    tmp_fd, tmp_path = tempfile.mkstemp(
        dir=state_file.parent,
        prefix=f".{state_file.stem}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(tmp_fd, 'w') as f:
            json.dump(state_data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, state_file)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def write_state_file(state_file: Path, state_data: dict) -> None:
    """Atomically write an agent's monitor state file."""
    _write_state_file(state_file, state_data)


def _snapshot_governor_state(monitor: UNITARESMonitor) -> None:
    """Snapshot AdaptiveGovernor state into GovernanceState for persistence."""
    gov = getattr(monitor, 'adaptive_governor', None)
    if gov is not None and hasattr(gov, 'state'):
        monitor.state._governor_state_dict = gov.state.to_dict()
    else:
        monitor.state._governor_state_dict = None


def _attach_behavioral_state(monitor: UNITARESMonitor, state_data: dict) -> None:
    """Merge the behavioral EISV EMA into the persisted snapshot.

    The load path (``GovernanceMonitor.load_persisted_state``) already restores a
    ``behavioral_eisv`` block via ``BehavioralEISV.from_dict``, but the live save
    path historically serialized only the ODE state — so behavioral confidence reset
    to ODE-fallback on every process restart (0/702 state files carried it). This
    makes save symmetric with load. ``to_dict_with_history``/``from_dict`` round-trip
    update_count, EMA values, histories, and the Welford baseline faithfully.
    Telemetry serialization must never break a state save, so it is fail-open.
    """
    beh = getattr(monitor, "_behavioral_state", None)
    if beh is None:
        return
    try:
        state_data["behavioral_eisv"] = beh.to_dict_with_history()
        # Which source fed the last behavioral observation. `load_persisted_state`
        # does not read this back into an attribute, but it is what tells an
        # operator whether a restored snapshot's vector came from a physical
        # sensor or the behavioral one.
        obs_source = getattr(monitor, "_behavioral_obs_source", None)
        if obs_source:
            state_data["behavioral_eisv"]["obs_source"] = obs_source
    except Exception:  # noqa: BLE001 — never let a snapshot serialization break the save
        logger.debug("Behavioral state serialization skipped during save", exc_info=True)


def _attach_resolved_authority(monitor: UNITARESMonitor, state_data: dict) -> None:
    """Persist the exact risk/verdict pair from the last real decision.

    ``GovernanceState.risk_history`` is Φ-derived telemetry.  Keeping the
    resolved pair at monitor level prevents a restart from promoting that
    telemetry into the headline decision risk.  Simulations restore these
    attributes before the live writer runs, so only real updates are durable.
    """
    try:
        risk = getattr(monitor, "_last_resolved_risk", None)
        if risk is not None:
            state_data["resolved_risk"] = float(risk)
        verdict = getattr(monitor, "_last_resolved_verdict", None)
        if verdict:
            state_data["resolved_verdict"] = str(verdict)
    except Exception:  # noqa: BLE001 — state persistence must remain fail-open
        logger.debug("Resolved authority serialization skipped during save", exc_info=True)


def _attach_monitor_transients(monitor: UNITARESMonitor, state_data: dict) -> None:
    """Merge the monitor-level fields ``load_persisted_state`` already restores.

    Same asymmetry `_attach_behavioral_state` fixed for the EMA, one layer up.
    `GovernanceMonitor.load_persisted_state` pops four keys off the state file —
    ``sensor_divergence``, ``sensor_divergence_history``, ``created_at_iso`` and
    ``last_update_iso`` — but the live save path never wrote any of them, so all
    four restored as absent on every process start. (`save_persisted_state` on
    the monitor does write them; nothing calls it. This is the live writer.)

    The divergence history is the one that matters. Per-source coupling
    (`UNITARES_SENSOR_COUPLING`) cuts an embodied agent's sensor out of the ODE
    spring on the stated grounds that "sustained disagreement is itself the
    signal" — but with the trend resetting on every restart, the evidence window
    was bounded by process uptime rather than by `SENSOR_DIVERGENCE_HISTORY_MAX`.

    Fail-open: this is telemetry on the mandatory check-in path, same posture as
    `_record_sensor_divergence` itself.
    """
    try:
        last_div = getattr(monitor, "_last_sensor_divergence", None)
        if last_div is not None:
            state_data["sensor_divergence"] = last_div

        div_hist = getattr(monitor, "_sensor_divergence_history", None)
        if div_hist:
            state_data["sensor_divergence_history"] = list(div_hist)

        created_at = getattr(monitor, "created_at", None)
        if created_at is not None:
            state_data["created_at_iso"] = created_at.isoformat()

        last_update = getattr(monitor, "last_update", None)
        if last_update is not None:
            state_data["last_update_iso"] = last_update.isoformat()

        # Check-ins counted under the current EISV instrument (src/eisv_instrument.py).
        from src.eisv_instrument import TRACK_ATTR, TRACK_STATE_KEY

        instrument_track = getattr(monitor, TRACK_ATTR, None)
        if isinstance(instrument_track, dict):
            state_data[TRACK_STATE_KEY] = dict(instrument_track)

        committed_sid = getattr(monitor, "_last_committed_state_id", None)
        if isinstance(committed_sid, int) and not isinstance(committed_sid, bool) and committed_sid > 0:
            state_data["last_committed_state_id"] = committed_sid
        committed_cpid = getattr(monitor, "_last_committed_checkpoint_id", None)
        if isinstance(committed_cpid, str) and committed_cpid.strip():
            state_data["last_committed_checkpoint_id"] = committed_cpid.strip()

        # Open check-in forecasts, so a restart between a check-in and its
        # outcome does not orphan the prediction_id the agent was given.
        open_predictions = getattr(monitor, "_open_predictions", None)
        if open_predictions:
            from src.monitor_prediction import serialize_open_predictions

            rows = serialize_open_predictions(
                open_predictions,
                float(getattr(monitor, "_prediction_ttl_seconds", 3600.0)),
            )
            if rows:
                state_data["open_predictions"] = rows
    except Exception:  # noqa: BLE001 — never let a snapshot serialization break the save
        logger.debug("Monitor transient serialization skipped during save", exc_info=True)


async def save_monitor_state_async(agent_id: str, monitor: UNITARESMonitor) -> None:
    """
    Async version of save_monitor_state - uses file-based storage.

    Uses async file locking to avoid blocking the event loop.
    """
    _snapshot_governor_state(monitor)
    state_data = monitor.state.to_dict_with_history()
    _attach_behavioral_state(monitor, state_data)
    _attach_resolved_authority(monitor, state_data)
    _attach_monitor_transients(monitor, state_data)

    state_file = get_state_file(agent_id)
    state_file.parent.mkdir(parents=True, exist_ok=True)

    state_lock_file = state_file.parent / f".{agent_id}_state.lock"

    lock_fd = None
    try:
        lock_fd = os.open(str(state_lock_file), os.O_CREAT | os.O_RDWR)
        lock_acquired = False
        start_time = time.time()
        timeout = 5.0

        try:
            while time.time() - start_time < timeout:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    lock_acquired = True
                    break
                except IOError:
                    await asyncio.sleep(0.1)

            if not lock_acquired:
                logger.warning(f"State lock timeout for {agent_id} ({timeout}s)")
                raise TimeoutError("State lock timeout")

            loop = asyncio.get_running_loop()
            await asyncio.wait_for(
                loop.run_in_executor(None, _write_state_file, state_file, state_data),
                timeout=STATE_SAVE_TIMEOUT_SECONDS,
            )

        finally:
            if lock_fd is not None:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                except (IOError, OSError):
                    pass
                try:
                    os.close(lock_fd)
                except (OSError, ValueError):
                    pass
    except asyncio.TimeoutError:
        logger.warning(
            f"State file save for {agent_id} exceeded {STATE_SAVE_TIMEOUT_SECONDS}s "
            f"(likely anyio/asyncio executor stall); dropped this save, "
            f"monitor will rehydrate from DB on next load"
        )
    except Exception as e:
        logger.warning(f"Could not acquire state lock for {agent_id}: {e}", exc_info=True)
        try:
            loop = asyncio.get_running_loop()
            await asyncio.wait_for(
                loop.run_in_executor(None, _write_state_file, state_file, state_data),
                timeout=STATE_SAVE_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            logger.warning(
                f"Unlocked fallback save for {agent_id} also exceeded "
                f"{STATE_SAVE_TIMEOUT_SECONDS}s; dropped"
            )
        except Exception as fallback_error:
            logger.error(f"Failed to save state even without lock for {agent_id}: {fallback_error}", exc_info=True)


def save_monitor_state(agent_id: str, monitor: UNITARESMonitor) -> None:
    """Save monitor state to file with locking to prevent race conditions."""
    _snapshot_governor_state(monitor)
    state_data = monitor.state.to_dict_with_history()
    _attach_behavioral_state(monitor, state_data)
    _attach_resolved_authority(monitor, state_data)
    _attach_monitor_transients(monitor, state_data)

    state_file = get_state_file(agent_id)
    state_file.parent.mkdir(parents=True, exist_ok=True)

    state_lock_file = state_file.parent / f".{agent_id}_state.lock"

    lock_fd = None
    try:
        lock_fd = os.open(str(state_lock_file), os.O_CREAT | os.O_RDWR)
        lock_acquired = False
        start_time = time.time()
        timeout = 5.0

        try:
            while time.time() - start_time < timeout:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    lock_acquired = True
                    break
                except IOError:
                    time.sleep(0.1)

            if not lock_acquired:
                logger.warning(f"State lock timeout for {agent_id} ({timeout}s)")
                raise TimeoutError("State lock timeout")

            _write_state_file(state_file, state_data)

        finally:
            if lock_fd is not None:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                except (IOError, OSError):
                    pass
                try:
                    os.close(lock_fd)
                except (OSError, ValueError):
                    pass
    except Exception as e:
        logger.warning(f"Could not acquire state lock for {agent_id}: {e}", exc_info=True)
        try:
            _write_state_file(state_file, state_data)
        except Exception as e2:
            logger.error(f"Could not save state for {agent_id}: {e2}", exc_info=True)


def load_monitor_state(agent_id: str) -> 'GovernanceState | None':
    """Load monitor state from file if it exists."""
    from src.governance_state import GovernanceState

    state_file = get_state_file(agent_id)

    if not state_file.exists():
        return None

    try:
        with open(state_file, 'r') as f:
            data = json.load(f)
            state = GovernanceState.from_dict(data)
            return state
    except Exception as e:
        logger.warning(f"Could not load state for {agent_id}: {e}", exc_info=True)
        return None


def _restore_resolved_authority(monitor: UNITARESMonitor, state_json: object) -> bool:
    """Restore a validated final risk/verdict pair from durable row JSON."""
    if not isinstance(state_json, dict):
        return False

    restored = False
    raw_risk = state_json.get("risk_score")
    if raw_risk is not None:
        try:
            risk = float(raw_risk)
            if math.isfinite(risk) and 0.0 <= risk <= 1.0:
                monitor._last_resolved_risk = risk
                restored = True
        except (TypeError, ValueError):
            pass

    verdict = state_json.get("verdict")
    if verdict in {"safe", "caution", "high-risk"}:
        monitor._last_resolved_verdict = verdict
        restored = True
    return restored


async def hydrate_resolved_authority_if_missing(
    monitor: UNITARESMonitor,
    agent_id: str,
) -> bool:
    """Heal a legacy file snapshot whose decision-time pair was not persisted.

    Existing snapshots already carry EISV/history, so replacing that state from
    PostgreSQL would be unnecessary and lossy.  Read only the latest durable
    row and restore its final risk/verdict pair.  Never raises.
    """
    if (
        getattr(monitor, "_last_resolved_risk", None) is not None
        and getattr(monitor, "_last_resolved_verdict", None) is not None
    ):
        return False
    try:
        from src import agent_storage

        latest = await agent_storage.get_latest_agent_state(agent_id)
        if latest is None:
            return False
        restored = _restore_resolved_authority(
            monitor, getattr(latest, "state_json", None)
        )
        if restored:
            logger.info("Hydrated resolved risk/verdict from core.agent_state")
        return restored
    except Exception as exc:
        logger.warning(
            "Resolved authority hydration failed: %s", type(exc).__name__
        )
        return False


def _restore_stated_confidence(monitor: UNITARESMonitor, state_json: object) -> bool:
    """Restore the stated-confidence history from durable row JSON and drain its mark.

    Display only (src/stated_confidence.py). Never raises.
    """
    try:
        from src.stated_confidence import (
            NEEDS_RESTORE_ATTR,
            has_stored_history,
            restore_from_state,
        )

        if not has_stored_history(state_json):
            # This row carries no block. An older row may (rows written while a
            # restore was still owed carry none), so leave the search to
            # hydrate_stated_confidence_if_missing.
            setattr(monitor, NEEDS_RESTORE_ATTR, True)
            return False
        setattr(monitor, NEEDS_RESTORE_ATTR, False)
        return restore_from_state(monitor, state_json)
    except Exception:
        logger.debug("Stated confidence restore skipped", exc_info=True)
        return False


async def hydrate_stated_confidence_if_missing(
    monitor: UNITARESMonitor,
    agent_id: str,
) -> bool:
    """Restore the stated-confidence history for a monitor loaded from a file snapshot.

    The file snapshot does not carry the history; the durable rows do. Reads the
    newest row that carries it. Until that read succeeds no row is written with
    a replacement block (``snapshot_for_persistence``), so a failed read cannot
    lose the stored history. Drains the mark `get_or_create_monitor` set, but only once the row has
    been read: callers that arrive while the read is in flight await the same
    read, so a check-in cannot record and persist a statement ahead of the
    restore, and a failed read leaves the mark set so the next caller retries.
    Never raises.
    """
    import asyncio

    from src.stated_confidence import NEEDS_RESTORE_ATTR

    if getattr(monitor, NEEDS_RESTORE_ATTR, False) is not True:
        return False

    task_attr = "_stated_confidence_restore_task"
    task = getattr(monitor, task_attr, None)
    if task is None or task.done():

        async def _restore() -> bool:
            from src import agent_storage

            from src.stated_confidence import STATE_KEY, restore_from_state

            # The newest row that carries a block, however far back: rows
            # written while a restore was owed carry none, so the latest row
            # is not always the one holding the history.
            block = await agent_storage.get_latest_state_json_block(agent_id, STATE_KEY)
            restored = restore_from_state(monitor, {STATE_KEY: block}) if block else False
            # The lookup answered: nothing left to restore.
            setattr(monitor, NEEDS_RESTORE_ATTR, False)
            return restored

        task = asyncio.ensure_future(_restore())
        setattr(monitor, task_attr, task)
    try:
        return bool(await asyncio.shield(task))
    except Exception as exc:
        logger.debug("Stated confidence hydration failed: %s", type(exc).__name__)
        return False
    finally:
        if task.done() and getattr(monitor, task_attr, None) is task:
            setattr(monitor, task_attr, None)


def _extract_row_ode_axes(row) -> tuple[float, float, float, float, bool]:
    """Extract (E, I, S, V, used_exact_ode) from a persisted AgentStateRecord.

    Prefers canonical ``state_json.eisv_telemetry.measurement.ode.values`` (with
    flat ``measurement.ode`` accepted as legacy fallback) so ODE state AND its
    rolling histories stay in the ODE coordinate system rather than mixing in
    behavioral primary columns.
    """
    sj = getattr(row, "state_json", None) or {}
    ode_container = (
        ((sj.get("eisv_telemetry") or {}).get("measurement") or {}).get("ode")
        if isinstance(sj, dict)
        else None
    )
    ode_block = (
        ode_container.get("values")
        if isinstance(ode_container, dict) and isinstance(ode_container.get("values"), dict)
        else ode_container
    )
    if (
        isinstance(ode_block, dict)
        and all(
            isinstance(ode_block.get(k), (int, float))
            and not isinstance(ode_block.get(k), bool)
            for k in ("E", "I", "S", "V")
        )
    ):
        return (
            float(ode_block["E"]),
            float(ode_block["I"]),
            float(ode_block["S"]),
            float(ode_block["V"]),
            True,
        )
    return (
        float(row.energy),
        float(row.integrity),
        float(row.entropy),
        float(row.void),
        False,
    )


def _apply_db_state_history(
    monitor: UNITARESMonitor,
    rows: list,
    *,
    prior_update_count: int = 0,
    prior_last_committed_state_id: int | None = None,
    total_db_count: int | None = None,
) -> bool:
    """Populate a monitor's ODE, behavioral, and authority state from DB rows.

    Returns True when ODE ``unitaires_state`` was seeded directly from stored
    ODE measurements (``eisv_telemetry.measurement.ode.values``), False when seeded
    from primary EISV columns (in which case callers mark hydration).
    """
    from datetime import datetime as _datetime

    chrono = list(reversed(rows))
    latest = chrono[-1]
    latest_sj = getattr(latest, "state_json", None) or {}

    # The DB row stores the exact final decision-time pair. Restore it
    # alongside EISV so get_metrics() cannot fall back to Φ history after a
    # JSON-snapshot-loss restart or P3 crash reconciliation.
    _restore_resolved_authority(monitor, latest_sj)

    # Extract ODE coordinates uniformly across both current unitaires_state AND
    # rolling histories so continuity/history features never see a discontinuity
    # between primary behavioral columns and ODE diagnostic state.
    def _row_ode_coherence(row_obj) -> float:
        sj = getattr(row_obj, "state_json", None)
        ctrl = sj.get("ode_controller") if isinstance(sj, dict) else None
        raw = ctrl.get("ode_coherence") if isinstance(ctrl, dict) else None
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            val = float(raw)
            if math.isfinite(val) and 0.0 <= val <= 1.0:
                return val
        return float(row_obj.coherence)

    ode_rows = [_extract_row_ode_axes(r) for r in chrono]
    lat_E, lat_I, lat_S, lat_V, used_exact_ode = ode_rows[-1]
    monitor.state.unitaires_state.E = lat_E
    monitor.state.unitaires_state.I = lat_I
    monitor.state.unitaires_state.S = lat_S
    monitor.state.unitaires_state.V = lat_V
    monitor.state.coherence = _row_ode_coherence(latest)
    monitor.state.regime = str(latest.regime)

    # Restore committed ODE controller + adaptive governor state BEFORE rebuilding
    # lambda1_history so fallback lambda1 reflects the recovered theta.
    ctrl_blob = latest_sj.get("ode_controller") if isinstance(latest_sj, dict) else None
    if isinstance(ctrl_blob, dict):
        theta = getattr(monitor.state, "unitaires_theta", None)
        if theta is not None:
            raw_eta1 = ctrl_blob.get("eta1")
            if isinstance(raw_eta1, (int, float)) and not isinstance(raw_eta1, bool) and math.isfinite(float(raw_eta1)):
                theta.eta1 = float(raw_eta1)
            raw_c1 = ctrl_blob.get("C1")
            if isinstance(raw_c1, (int, float)) and not isinstance(raw_c1, bool) and math.isfinite(float(raw_c1)):
                theta.C1 = float(raw_c1)
        raw_pi = ctrl_blob.get("pi_integral")
        if isinstance(raw_pi, (int, float)) and not isinstance(raw_pi, bool) and math.isfinite(float(raw_pi)):
            monitor.state.pi_integral = float(raw_pi)
        gov_blob = ctrl_blob.get("governor")
        gov = getattr(monitor, "adaptive_governor", None)
        if isinstance(gov_blob, dict) and gov is not None:
            try:
                from governance_core.adaptive_governor import GovernorState
                gov.state = GovernorState.from_dict(gov_blob)
            except Exception:
                logger.debug("AdaptiveGovernor state restore during DB reconcile skipped", exc_info=True)
        bl_blob = ctrl_blob.get("drift_baseline")
        if isinstance(bl_blob, dict):
            try:
                from governance_core.ethical_drift import AgentBaseline
                monitor._restored_drift_baseline = AgentBaseline.from_dict(bl_blob)
            except Exception:
                logger.debug("AgentBaseline restore during DB reconcile skipped", exc_info=True)
        for key_name, attr_obj, attr_name in (
            ("gap_recovery_cycles_remaining", monitor, "_gap_recovery_cycles_remaining"),
            ("lambda1_update_skips", monitor.state, "lambda1_update_skips"),
            ("locked_persistence_count", monitor.state, "locked_persistence_count"),
            ("resonance_events", monitor.state, "resonance_events"),
            ("damping_applied_count", monitor.state, "damping_applied_count"),
        ):
            raw_i = ctrl_blob.get(key_name)
            if isinstance(raw_i, int) and not isinstance(raw_i, bool):
                setattr(attr_obj, attr_name, raw_i)
        for key_name, attr_obj, attr_name in (
            ("state_time", monitor.state, "time"),
        ):
            raw_f = ctrl_blob.get(key_name)
            if isinstance(raw_f, (int, float)) and not isinstance(raw_f, bool) and math.isfinite(float(raw_f)):
                setattr(attr_obj, attr_name, float(raw_f))
        for key_name, attr_obj, attr_name in (
            ("void_threshold_effective", monitor.state, "void_threshold_effective"),
            ("prev_drift_norm", monitor, "_prev_drift_norm"),
            ("prev_confidence", monitor, "_prev_confidence"),
        ):
            if key_name in ctrl_blob:
                raw_f = ctrl_blob.get(key_name)
                if raw_f is None:
                    setattr(attr_obj, attr_name, None)
                elif isinstance(raw_f, (int, float)) and not isinstance(raw_f, bool) and math.isfinite(float(raw_f)):
                    setattr(attr_obj, attr_name, float(raw_f))
        if isinstance(ctrl_blob.get("void_active"), bool):
            monitor.state.void_active = bool(ctrl_blob["void_active"])
        if "prev_verdict_action" in ctrl_blob:
            raw_act = ctrl_blob.get("prev_verdict_action")
            monitor._prev_verdict_action = (
                raw_act if isinstance(raw_act, str) and raw_act else None
            )

    from config.governance_config import config as _gov_cfg
    _hist_cap = max(100, int(getattr(_gov_cfg, "HISTORY_WINDOW", 1000)))
    from src.agent_storage import extract_actions_verdicts
    actions, verdicts = extract_actions_verdicts(chrono)

    def _row_timestamp_iso(row_obj) -> str:
        ts = getattr(row_obj, "recorded_at", None)
        if isinstance(ts, _datetime):
            if ts.tzinfo is not None:
                ts = ts.astimezone().replace(tzinfo=None)
            return ts.isoformat()
        return ""

    _fallback_lambda1 = float(getattr(monitor.state, "lambda1", 0.1))

    def _row_lambda1(row_obj) -> float:
        sj = getattr(row_obj, "state_json", None)
        ctrl = sj.get("ode_controller") if isinstance(sj, dict) else None
        if isinstance(ctrl, dict):
            r_eta1 = ctrl.get("eta1")
            r_c1 = ctrl.get("C1")
            if (
                isinstance(r_eta1, (int, float))
                and not isinstance(r_eta1, bool)
                and isinstance(r_c1, (int, float))
                and not isinstance(r_c1, bool)
                and math.isfinite(float(r_eta1))
                and math.isfinite(float(r_c1))
            ):
                try:
                    from governance_core import Theta as _Theta, lambda1 as _lambda1_fn
                    from governance_core.parameters import get_active_params as _get_params

                    return float(_lambda1_fn(
                        _Theta(C1=float(r_c1), eta1=float(r_eta1)),
                        _get_params(),
                        lambda1_min=_gov_cfg.LAMBDA1_MIN,
                        lambda1_max=_gov_cfg.LAMBDA1_MAX,
                    ))
                except Exception:
                    pass
        return _fallback_lambda1

    def _row_risk(row_obj) -> float:
        sj = getattr(row_obj, "state_json", None)
        ctrl = sj.get("ode_controller") if isinstance(sj, dict) else None
        # Prefer the exact Φ-derived risk sample recorded in ode_controller.phi_risk
        # rather than resolved verdict risk_score (which can differ under behavioral verdicts).
        raw = ctrl.get("phi_risk") if isinstance(ctrl, dict) else None
        if raw is None and isinstance(sj, dict):
            raw = sj.get("risk_score")
        if raw is None:
            raw = getattr(row_obj, "risk_score", None)
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            val = float(raw)
            if math.isfinite(val) and 0.0 <= val <= 1.0:
                return val
        return 0.0

    def _row_ctrl_float(row_obj, key: str) -> float | None:
        sj = getattr(row_obj, "state_json", None)
        ctrl = sj.get("ode_controller") if isinstance(sj, dict) else None
        raw = ctrl.get(key) if isinstance(ctrl, dict) else None
        if isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(float(raw)):
            return float(raw)
        return None

    _compute_rho = getattr(monitor, "compute_update_coherence", None)

    def _step_rho(prev_e: float, prev_i: float, cur_e: float, cur_i: float) -> float:
        if callable(_compute_rho):
            try:
                return float(_compute_rho(cur_e - prev_e, cur_i - prev_i))
            except Exception:
                return 0.0
        return 0.0

    # Rolling histories: when an established monitor has intact history up to
    # prior_last_committed_state_id and the fetched rows bridge that watermark,
    # append only the new delta rows (trimmed to HISTORY_WINDOW) so older
    # samples are never truncated; otherwise rebuild from the fetched window.
    _anchor_idx: int | None = None
    if (
        prior_last_committed_state_id is not None
        and isinstance(prior_last_committed_state_id, int)
        and not isinstance(prior_last_committed_state_id, bool)
        and len(getattr(monitor.state, "V_history", []) or []) > 0
    ):
        for _idx, _row in enumerate(chrono):
            _rid = getattr(_row, "state_id", None)
            if isinstance(_rid, int) and not isinstance(_rid, bool) and _rid == prior_last_committed_state_id:
                _anchor_idx = _idx
                break

    if _anchor_idx is not None:
        _delta_start = _anchor_idx + 1
        if _delta_start < len(chrono):
            _delta_rows = chrono[_delta_start:]
            _delta_ode = ode_rows[_delta_start:]
            _delta_act, _delta_verd = extract_actions_verdicts(_delta_rows)
            _prev_e_step = float(monitor.state.E_history[-1])
            _prev_i_step = float(monitor.state.I_history[-1])
            _delta_rhos: list[float] = []
            for _ax in _delta_ode:
                _delta_rhos.append(_step_rho(_prev_e_step, _prev_i_step, _ax[0], _ax[1]))
                _prev_e_step, _prev_i_step = _ax[0], _ax[1]
            monitor.state.E_history = (list(monitor.state.E_history) + [ax[0] for ax in _delta_ode])[-_hist_cap:]
            monitor.state.I_history = (list(monitor.state.I_history) + [ax[1] for ax in _delta_ode])[-_hist_cap:]
            monitor.state.S_history = (list(monitor.state.S_history) + [ax[2] for ax in _delta_ode])[-_hist_cap:]
            monitor.state.V_history = (list(monitor.state.V_history) + [ax[3] for ax in _delta_ode])[-_hist_cap:]
            monitor.state.coherence_history = (
                list(monitor.state.coherence_history) + [_row_ode_coherence(r) for r in _delta_rows]
            )[-_hist_cap:]
            monitor.state.regime_history = (
                list(monitor.state.regime_history) + [str(r.regime) for r in _delta_rows]
            )[-_hist_cap:]
            monitor.state.decision_history = (list(monitor.state.decision_history) + _delta_act)[-_hist_cap:]
            monitor.state.verdict_history = (list(monitor.state.verdict_history) + _delta_verd)[-_hist_cap:]
            monitor.state.timestamp_history = (
                list(getattr(monitor.state, "timestamp_history", []) or [])
                + [_row_timestamp_iso(r) for r in _delta_rows]
            )[-_hist_cap:]
            monitor.state.lambda1_history = (
                list(getattr(monitor.state, "lambda1_history", []) or [])
                + [_row_lambda1(r) for r in _delta_rows]
            )[-_hist_cap:]
            _delta_risks = [_row_risk(r) for r in _delta_rows]
            _prior_risks = list(getattr(monitor.state, "risk_history", []) or [])
            # Keep risk_history strictly index-aligned with E_history/V_history.
            _target_prior_len = len(monitor.state.E_history) - len(_delta_rows)
            if len(_prior_risks) < _target_prior_len:
                _prior_risks = ([0.0] * (_target_prior_len - len(_prior_risks))) + _prior_risks
            monitor.state.risk_history = (_prior_risks + _delta_risks)[-_hist_cap:]
            monitor.state.rho_history = (
                list(getattr(monitor.state, "rho_history", []) or []) + _delta_rhos
            )[-_hist_cap:]
            _delta_ce = [v for r in _delta_rows if (v := _row_ctrl_float(r, "ce")) is not None]
            if _delta_ce:
                monitor.state.CE_history = (
                    list(getattr(monitor.state, "CE_history", []) or []) + _delta_ce
                )[-_hist_cap:]
            _delta_oi = [v for r in _delta_rows if (v := _row_ctrl_float(r, "oi")) is not None]
            if _delta_oi:
                monitor.state.oi_history = (
                    list(getattr(monitor.state, "oi_history", []) or []) + _delta_oi
                )[-_hist_cap:]
    else:
        _rebuilt_rhos: list[float] = []
        for _i, _ax in enumerate(ode_rows):
            if _i == 0:
                _rebuilt_rhos.append(0.0)
            else:
                _prev_ax = ode_rows[_i - 1]
                _rebuilt_rhos.append(_step_rho(_prev_ax[0], _prev_ax[1], _ax[0], _ax[1]))
        monitor.state.E_history = [ax[0] for ax in ode_rows][-_hist_cap:]
        monitor.state.I_history = [ax[1] for ax in ode_rows][-_hist_cap:]
        monitor.state.S_history = [ax[2] for ax in ode_rows][-_hist_cap:]
        monitor.state.V_history = [ax[3] for ax in ode_rows][-_hist_cap:]
        monitor.state.coherence_history = [_row_ode_coherence(r) for r in chrono][-_hist_cap:]
        monitor.state.regime_history = [str(r.regime) for r in chrono][-_hist_cap:]
        monitor.state.decision_history = actions[-_hist_cap:]
        monitor.state.verdict_history = verdicts[-_hist_cap:]
        monitor.state.timestamp_history = [_row_timestamp_iso(r) for r in chrono][-_hist_cap:]
        monitor.state.lambda1_history = [_row_lambda1(r) for r in chrono][-_hist_cap:]
        monitor.state.risk_history = [_row_risk(r) for r in chrono][-_hist_cap:]
        monitor.state.rho_history = _rebuilt_rhos[-_hist_cap:]
        _rebuilt_ce = [v for r in chrono if (v := _row_ctrl_float(r, "ce")) is not None]
        if _rebuilt_ce:
            monitor.state.CE_history = _rebuilt_ce[-_hist_cap:]
        _rebuilt_oi = [v for r in chrono if (v := _row_ctrl_float(r, "oi")) is not None]
        if _rebuilt_oi:
            monitor.state.oi_history = _rebuilt_oi[-_hist_cap:]

    # Restore previous-step ODE axes, 4D state velocity, and current_rho from
    # the recovered ODE trajectory so the next update scores ONLY its own step
    # (never a multi-step jump from pre-crash _prev_E/I/S/V!).
    monitor._prev_E = float(lat_E)
    monitor._prev_I = float(lat_I)
    monitor._prev_S = float(lat_S)
    monitor._prev_V = float(lat_V)
    if len(monitor.state.E_history) >= 2:
        _dE = float(monitor.state.E_history[-1]) - float(monitor.state.E_history[-2])
        _dI = float(monitor.state.I_history[-1]) - float(monitor.state.I_history[-2])
        _dS = float(monitor.state.S_history[-1]) - float(monitor.state.S_history[-2])
        _dV = float(monitor.state.V_history[-1]) - float(monitor.state.V_history[-2])
        monitor._last_state_velocity = math.sqrt(_dE * _dE + _dI * _dI + _dS * _dS + _dV * _dV)
        monitor.state.current_rho = _step_rho(
            float(monitor.state.E_history[-2]),
            float(monitor.state.I_history[-2]),
            float(monitor.state.E_history[-1]),
            float(monitor.state.I_history[-1]),
        )
    else:
        monitor._last_state_velocity = 0.0
        monitor.state.current_rho = 0.0

    # Advance monitor.last_update to the exact committed assessment clock
    # (ode_controller.last_update_iso, set when process_update() began), falling
    # back to recorded_at only for pre-P3 rows that lack last_update_iso.
    restored_clock = False
    raw_last_upd = ctrl_blob.get("last_update_iso") if isinstance(ctrl_blob, dict) else None
    if isinstance(raw_last_upd, str) and raw_last_upd.strip():
        try:
            parsed_lu = _datetime.fromisoformat(raw_last_upd.strip())
            if parsed_lu.tzinfo is not None:
                parsed_lu = parsed_lu.astimezone().replace(tzinfo=None)
            monitor.last_update = parsed_lu
            restored_clock = True
        except ValueError:
            pass
    if not restored_clock:
        rec_at = getattr(latest, "recorded_at", None)
        if isinstance(rec_at, _datetime):
            if rec_at.tzinfo is not None:
                rec_at = rec_at.astimezone().replace(tzinfo=None)
            monitor.last_update = rec_at

    # Derive update_count from exact DB truth without ever rewinding past the
    # fetched history window OR inventing +1 when a rolled-back commit added 0 rows.
    if total_db_count is not None and isinstance(total_db_count, int) and not isinstance(total_db_count, bool):
        monitor.state.update_count = max(int(total_db_count), len(chrono))
    elif (
        prior_last_committed_state_id is not None
        and isinstance(prior_last_committed_state_id, int)
        and not isinstance(prior_last_committed_state_id, bool)
    ):
        new_rows = sum(
            1
            for r in chrono
            if isinstance(getattr(r, "state_id", None), int)
            and not isinstance(getattr(r, "state_id", None), bool)
            and int(r.state_id) > prior_last_committed_state_id
        )
        monitor.state.update_count = max(len(chrono), prior_update_count + new_rows)
    else:
        monitor.state.update_count = max(prior_update_count, len(chrono))

    try:
        beh_blob = latest_sj.get("behavioral_eisv") if isinstance(latest_sj, dict) else None
        if isinstance(beh_blob, dict) and beh_blob:
            from src.behavioral_state import BehavioralEISV
            monitor._behavioral_state = BehavioralEISV.from_dict(beh_blob)
    except Exception:
        logger.debug("Behavioral baseline restore during hydrate skipped", exc_info=True)

    # Restore committed EISV instrument track (era/config_hash + updates_since_change)
    # so reconciling a committed assessment advances updates_since_change monotonically
    # rather than re-stamping the previous count on the next check-in.
    inst_blob = latest_sj.get("eisv_instrument") if isinstance(latest_sj, dict) else None
    if (
        isinstance(inst_blob, dict)
        and isinstance(inst_blob.get("id"), str)
        and isinstance(inst_blob.get("updates_since_change"), int)
        and not isinstance(inst_blob.get("updates_since_change"), bool)
    ):
        from src.eisv_instrument import restore_track
        restore_track(
            monitor,
            {
                "id": inst_blob["id"],
                "updates": inst_blob["updates_since_change"],
                "carried_from": inst_blob.get("carried_from"),
            },
        )

    _restore_stated_confidence(monitor, latest_sj)
    return used_exact_ode


_DB_RECONCILE_HISTORY_LIMIT = 100


async def reconcile_monitor_from_db(
    agent_id: str,
    *,
    monitors_dict: dict[str, UNITARESMonitor] | None = None,
    checkpoint_id: str | None = None,
    only_if_stale: bool = False,
    fail_closed_on_error: bool = False,
) -> bool:
    """Align the in-memory monitor with persisted ``core.agent_state`` rows.

    Used during P3 post-state-commit crash reconciliation and cold-snapshot
    catch-up: if ``core.agent_state`` contains committed row(s) ahead of
    ``monitors[agent_id]``, refreshes ``monitors[agent_id]`` from PostgreSQL
    instead of re-stepping ODE/EMA or advancing stale state. Re-binds
    ``_AGENT_PREDICTIONS`` and restores any unconsumed advertised prediction
    linked to ``checkpoint_id``.

    Returns True when the DB read succeeded and the monitor is synchronized
    (including when DB confirms 0 committed rows or no newer rows than the
    current monitor); returns False if the DB is unavailable (or raises
    ``CheckpointAssessmentCommitError`` when ``fail_closed_on_error=True`` and
    a configured DB fails transiently or cannot prove freshness).
    """
    from src.services.checkpoint_service import CheckpointAssessmentCommitError

    target = monitors_dict if monitors_dict is not None else monitors
    try:
        from src.db import get_db

        db = get_db()
        if db is None or not callable(getattr(db, "get_identity", None)):
            return False
        if not callable(getattr(db, "get_agent_state_history", None)):
            return False
        identity = await db.get_identity(agent_id)
        existing = target.get(agent_id)
        if identity is None:
            # DB answered cleanly: no identity/rows exist for this agent yet.
            if existing is not None:
                existing._needs_db_reconcile = False
                existing._needs_startup_db_sync = False
            clear_agent_needs_db_reconcile(agent_id)
            return True
        from config.governance_config import config as _reconcile_cfg
        _full_window = max(_DB_RECONCILE_HISTORY_LIMIT, int(getattr(_reconcile_cfg, "HISTORY_WINDOW", 1000)))
        has_watermark = (
            existing is not None
            and isinstance(existing, UNITARESMonitor)
            and isinstance(getattr(existing, "_last_committed_state_id", None), int)
            and not isinstance(getattr(existing, "_last_committed_state_id", None), bool)
        )
        fetch_limit = _DB_RECONCILE_HISTORY_LIMIT if has_watermark else _full_window
        rows = await db.get_agent_state_history(
            identity_id=identity.identity_id,
            limit=fetch_limit,
            exclude_synthetic=True,
        )
        if (
            has_watermark
            and len(rows) == fetch_limit
            and fetch_limit < _full_window
        ):
            oldest_sid = getattr(rows[-1], "state_id", None)
            wm_sid = int(getattr(existing, "_last_committed_state_id"))
            if isinstance(oldest_sid, int) and not isinstance(oldest_sid, bool) and oldest_sid > wm_sid:
                fetch_limit = _full_window
                rows = await db.get_agent_state_history(
                    identity_id=identity.identity_id,
                    limit=fetch_limit,
                    exclude_synthetic=True,
                )
        if not rows:
            # DB query succeeded and confirmed 0 committed non-synthetic rows
            # (e.g. a first check-in rolled back). Existing monitor is in sync.
            if existing is not None:
                existing._needs_db_reconcile = False
                existing._needs_startup_db_sync = False
            clear_agent_needs_db_reconcile(agent_id)
            return True

        total_db_count: int | None = None
        count_failed = False
        count_fn = getattr(db, "count_agent_states", None)
        if callable(count_fn):
            try:
                raw_count = await count_fn(identity.identity_id, exclude_synthetic=True)
                if isinstance(raw_count, int) and not isinstance(raw_count, bool):
                    total_db_count = raw_count
            except Exception:
                total_db_count = None
                count_failed = True

        latest = rows[0]
        latest_sid = getattr(latest, "state_id", None)
        latest_sid_int = (
            int(latest_sid)
            if isinstance(latest_sid, int) and not isinstance(latest_sid, bool)
            else None
        )
        prior_count = 0
        prior_sid: int | None = None
        prior_cpid: str | None = None
        if existing is not None and isinstance(existing, UNITARESMonitor):
            prior_count = int(getattr(existing.state, "update_count", 0) or 0)
            raw_psid = getattr(existing, "_last_committed_state_id", None)
            if isinstance(raw_psid, int) and not isinstance(raw_psid, bool):
                prior_sid = raw_psid
            raw_pcpid = getattr(existing, "_last_committed_checkpoint_id", None)
            if isinstance(raw_pcpid, str) and raw_pcpid.strip():
                prior_cpid = raw_pcpid.strip()

            # If existing monitor already reflects the latest committed state_id
            # in PostgreSQL (e.g. an atomic commit rolled back with 0 new rows),
            # preserve it intact without fabricating an update_count increment.
            if prior_sid is not None and latest_sid_int is not None and latest_sid_int <= prior_sid:
                existing._needs_db_reconcile = False
                existing._needs_hydration = False
                existing._needs_startup_db_sync = False
                clear_agent_needs_db_reconcile(agent_id)
                return True

            if only_if_stale:
                is_stale = False
                if prior_sid is not None and latest_sid_int is not None and latest_sid_int > prior_sid:
                    is_stale = True
                elif total_db_count is not None and total_db_count > prior_count:
                    is_stale = True
                elif len(rows) > prior_count:
                    is_stale = True
                elif checkpoint_id and prior_cpid != checkpoint_id:
                    get_by_cp = getattr(db, "get_agent_state_by_checkpoint_id", None)
                    if callable(get_by_cp):
                        try:
                            cp_row = await get_by_cp(
                                identity_id=identity.identity_id,
                                checkpoint_id=checkpoint_id,
                                agent_id=agent_id,
                            )
                            cp_sid = getattr(cp_row, "state_id", None) if cp_row is not None else None
                            if (
                                isinstance(cp_sid, int)
                                and not isinstance(cp_sid, bool)
                                and (prior_sid is None or cp_sid > prior_sid)
                            ):
                                is_stale = True
                        except Exception:
                            if fail_closed_on_error:
                                raise
                            return False
                if not is_stale:
                    # For a pre-upgrade snapshot (no last_committed_state_id)
                    # whose history fetch window is saturated and count_agent_states
                    # failed, we CANNOT prove the snapshot is fresh; fail closed
                    # rather than clearing _needs_startup_db_sync.
                    if prior_sid is None and len(rows) >= fetch_limit and count_failed:
                        if fail_closed_on_error:
                            raise CheckpointAssessmentCommitError(
                                "Startup monitor freshness check could not verify row count "
                                "against PostgreSQL; refusing to advance potentially stale snapshot."
                            )
                        return False
                    existing._needs_db_reconcile = False
                    existing._needs_startup_db_sync = False
                    clear_agent_needs_db_reconcile(agent_id)
                    return True

            reconciled = existing.clone_for_staged_update()
            reconciled._staged_update = False
            reconciled._staged_baseline = None
            reconciled._reattach_staged_redis_handles()
            reconciled._pending_staged_audit_callbacks = []
            reconciled.reset_transient_update_caches()
        else:
            reconciled = UNITARESMonitor(agent_id, load_state=False)

        used_exact_ode = _apply_db_state_history(
            reconciled,
            rows,
            prior_update_count=prior_count,
            prior_last_committed_state_id=prior_sid,
            total_db_count=total_db_count,
        )
        if latest_sid_int is not None:
            reconciled._last_committed_state_id = latest_sid_int
        if checkpoint_id:
            reconciled._last_committed_checkpoint_id = str(checkpoint_id)
        reconciled._needs_hydration = False
        reconciled._needs_db_reconcile = False
        reconciled._needs_startup_db_sync = False
        reconciled._cold_start_confirmation_lineage_status = "db_reconciled"
        clear_agent_needs_db_reconcile(agent_id)
        if not used_exact_ode or existing is None:
            from src.eisv_instrument import mark_hydrated
            mark_hydrated(reconciled)

        # Re-bind _AGENT_PREDICTIONS to the reconciled monitor's dict, preserving
        # any concurrent consumed=True flags and restoring the checkpoint's
        # durable advertised prediction if still open.
        from src.monitor_prediction import (
            bind_agent_predictions,
            get_agent_predictions,
            restore_open_predictions,
        )

        live_preds = get_agent_predictions(agent_id)
        if isinstance(live_preds, dict) and live_preds is not reconciled._open_predictions:
            for pid, live_rec in list(live_preds.items()):
                if isinstance(live_rec, dict) and live_rec.get("consumed"):
                    rec_entry = reconciled._open_predictions.get(pid)
                    if isinstance(rec_entry, dict):
                        rec_entry["consumed"] = True
        if checkpoint_id:
            get_adv = getattr(db, "get_checkpoint_advertised_prediction", None)
            if callable(get_adv):
                try:
                    adv = await get_adv(agent_id=agent_id, checkpoint_id=checkpoint_id)
                    if isinstance(adv, dict) and adv.get("prediction_id") and not adv.get("consumed") and not adv.get("expired"):
                        pid = str(adv["prediction_id"])
                        if pid not in reconciled._open_predictions:
                            created_iso = adv.get("created_at_iso")
                            created_epoch = time.time()
                            if isinstance(created_iso, str):
                                try:
                                    from datetime import datetime as _dt
                                    created_epoch = _dt.fromisoformat(created_iso).timestamp()
                                except ValueError:
                                    pass
                            restored = restore_open_predictions(
                                [{
                                    "prediction_id": pid,
                                    "confidence": adv.get("confidence", 0.5),
                                    "decision_action": adv.get("decision_action"),
                                    "created_at_epoch": created_epoch,
                                    "created_at_iso": created_iso,
                                    "checkpoint_id": checkpoint_id,
                                }],
                                float(getattr(reconciled, "_prediction_ttl_seconds", 3600.0)),
                            )
                            reconciled._open_predictions.update(restored)
                        if pid in reconciled._open_predictions:
                            reconciled._last_prediction_id = pid
                except Exception as pred_err:
                    logger.debug("Reconciled prediction restore skipped for %s: %s", agent_id, pred_err)
        bind_agent_predictions(
            agent_id,
            reconciled._open_predictions,
            clear_if_empty=not reconciled._open_predictions,
        )

        restored_baseline = getattr(reconciled, "_restored_drift_baseline", None)
        if restored_baseline is not None:
            reconciled._restored_drift_baseline = None
            try:
                from governance_core import set_agent_baseline
                set_agent_baseline(agent_id, restored_baseline)
            except Exception as bl_err:
                logger.debug("Reconciled drift baseline restore skipped for %s: %s", agent_id, bl_err)

        target[agent_id] = reconciled
        if target is not monitors and agent_id in monitors:
            monitors[agent_id] = reconciled
        try:
            await save_monitor_state_async(agent_id, reconciled)
        except Exception as save_err:
            logger.debug("Reconciled state file save skipped for %s: %s", agent_id, save_err)
        return True
    except CheckpointAssessmentCommitError:
        raise
    except Exception as exc:
        logger.debug("Monitor DB reconciliation skipped for %s: %s", agent_id, exc)
        if fail_closed_on_error:
            raise CheckpointAssessmentCommitError(
                "Monitor state reconciliation could not read PostgreSQL; "
                "refusing to advance potentially stale snapshot."
            ) from exc
        return False


async def hydrate_from_db_if_fresh(monitor: UNITARESMonitor, agent_id: str) -> bool:
    """Rehydrate a fresh monitor from core.agent_state when the JSON file is missing.

    The file and the DB are two independent persistence paths. If a save
    attempt is dropped (anyio executor stall, crash mid-write, unwritten
    file for any reason), every subsequent server restart loads the monitor
    as update_count=0 — displayed to the user as "uninitialized" —
    even though the DB has the full history. This function closes that gap:
    when called on a fresh monitor, it populates EISV, coherence, regime,
    and rolling histories from the last ~50 DB records.

    Safe to call unconditionally — no-ops if the monitor already has updates
    or if the DB has no history for this agent. Never raises.

    Returns True if hydration actually applied new state.
    """
    # Defensive: some test paths hand us SimpleNamespace-style state objects
    # without the full GovernanceState interface. Treat missing update_count
    # as 0 (which means "attempt hydrate") rather than crashing the handler.
    if getattr(monitor.state, "update_count", 0) > 0:
        return False
    try:
        from src.db import get_db
        db = get_db()
        identity = await db.get_identity(agent_id)
        if identity is None:
            if getattr(monitor, "_cold_start_confirmation_lineage_status", None) == "hydration_uncertain":
                monitor._cold_start_confirmation_lineage_status = None
            return False
        # Most-recent-first; we'll reverse for chronological history arrays.
        #
        # exclude_synthetic=True per onboard-bootstrap-checkin §4 inclusion-
        # exception + filter-audit site #6: the in-memory monitor's
        # E/I/S/V/coherence/regime/histories MUST NEVER be seeded from a
        # bootstrap row. Every downstream consumer of monitor.state
        # (self-recovery, dialectic, trajectory ODE prior-reads) treats
        # seeded values as measured. A bootstrap-only agent stays
        # update_count=0 here so those downstream paths' existing
        # "no measured trajectory yet" guards refuse-with-explanation.
        from config.governance_config import config as _hyd_cfg
        _hyd_limit = max(_DB_RECONCILE_HISTORY_LIMIT, int(getattr(_hyd_cfg, "HISTORY_WINDOW", 1000)))
        rows = await db.get_agent_state_history(
            identity_id=identity.identity_id, limit=_hyd_limit,
            exclude_synthetic=True,
        )
        if not rows:
            if getattr(monitor, "_cold_start_confirmation_lineage_status", None) == "hydration_uncertain":
                monitor._cold_start_confirmation_lineage_status = None
            return False
        total_db_count: int | None = None
        count_fn = getattr(db, "count_agent_states", None)
        if callable(count_fn):
            try:
                raw_cnt = await count_fn(identity.identity_id, exclude_synthetic=True)
                if isinstance(raw_cnt, int) and not isinstance(raw_cnt, bool):
                    total_db_count = raw_cnt
            except Exception:
                total_db_count = None
        _apply_db_state_history(monitor, rows, total_db_count=total_db_count)
        restored_baseline = getattr(monitor, "_restored_drift_baseline", None)
        if restored_baseline is not None:
            monitor._restored_drift_baseline = None
            try:
                from governance_core import set_agent_baseline
                set_agent_baseline(agent_id, restored_baseline)
            except Exception:
                pass
        latest_sid = getattr(rows[0], "state_id", None)
        if isinstance(latest_sid, int) and not isinstance(latest_sid, bool):
            monitor._last_committed_state_id = latest_sid

        logger.info(
            "Hydrated monitor from core.agent_state: "
            "%s records, coherence=%.3f, regime=%s",
            len(rows),
            monitor.state.coherence,
            monitor.state.regime,
        )
        # Confirmation counts never cross a restart/hydration boundary.  The
        # shadow gate therefore treats this lineage as uncertain and leaves any
        # pause intact, even though measurement state itself was restored.
        monitor._cold_start_confirmation_lineage_status = "db_hydrated_restart"
        from src.eisv_instrument import mark_hydrated

        mark_hydrated(monitor)
        return True
    except Exception as e:
        monitor._cold_start_confirmation_lineage_status = "hydration_uncertain"
        logger.warning("DB hydration failed: %s", type(e).__name__)
        return False
    finally:
        if getattr(monitor, "_needs_hydration", False) is True:
            monitor._needs_hydration = False


async def ensure_hydrated(monitor: UNITARESMonitor, agent_id: str) -> bool:
    """Drain the `_needs_hydration` mark set by `get_or_create_monitor`.

    Idempotent: returns immediately when the flag is unset (the common hot-path
    case). A fresh monitor receives full EISV/history hydration; a legacy file
    snapshot that already has state receives only its missing resolved
    risk/verdict pair. The flag is cleared regardless of outcome.

    Call this at the top of any async handler that reads `monitor.state`.
    Without this drain, monitors created cold from a missing snapshot would
    return seed-default EISV (the "uninitialized" symptom) on every read.

    The flag-and-drain split exists because `get_or_create_monitor` is sync
    (used from background tasks and CLI), but DB hydration is async. Sync
    callers that never reach an async drain see the same seed-default behavior
    they had before this fix — no regression.

    Returns True iff hydration actually applied new state.
    """
    # Strict identity check — `is True` (not truthy). The factory sets the flag
    # explicitly to True or False; any other value (None, MagicMock from tests,
    # absent attr) means "not marked" and we no-op. Without this, MagicMock
    # monitors in test fixtures fall through to hydrate and crash on
    # `MagicMock > 0` inside hydrate_from_db_if_fresh.
    if getattr(monitor, "_needs_hydration", False) is not True:
        await hydrate_stated_confidence_if_missing(monitor, agent_id)
        return False
    try:
        if getattr(monitor.state, "update_count", 0) > 0:
            return await hydrate_resolved_authority_if_missing(monitor, agent_id)
        return await hydrate_from_db_if_fresh(monitor, agent_id)
    finally:
        # A fresh hydrate restores the stated-confidence history from the row
        # it read; any other path reads the latest row for it here.
        await hydrate_stated_confidence_if_missing(monitor, agent_id)
        # Single-shot: drain the mark even on hydrate failure (DB unreachable
        # etc.) so we don't retry on every subsequent read. Behavior degrades
        # to seed defaults — same as the pre-fix state.
        monitor._needs_hydration = False
