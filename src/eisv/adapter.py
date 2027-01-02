"""Internal synchronous EISV invocation, awaited within the caller's agent lock.

Admission, checkpoint delivery, policy actuation and persistence remain with
their existing callers. This adapter creates/hydrates the live monitor and
advances it; it is not a pure function or a replay boundary.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Any

from src.perf_monitor import record_ms as _perf_record_ms

if TYPE_CHECKING:
    from src.governance_monitor import UNITARESMonitor


@dataclass(frozen=True)
class EisvRequest:
    """Call-local handoff, shallowly frozen rather than an input snapshot.

    Keep the original state mapping, including absent versus explicit values
    and checkpoint provenance injected after admission. Do not copy or
    normalize it; the existing estimator can mutate this same mapping.
    """

    agent_id: str
    agent_state: dict[str, Any]
    confidence: float | None = None


@dataclass(frozen=True)
class EisvAssessment:
    """Original result and live monitor for the caller's legacy effects.

    Neither object is an immutable assessment snapshot. Returning the monitor
    is a transitional bridge for existing policy and persistence orchestration.
    """

    result: dict[str, Any]
    monitor: UNITARESMonitor


async def assess_eisv(request: EisvRequest) -> EisvAssessment:
    """Run the existing monitor invocation without changing executor semantics.

    The caller owns admission and locking. Exceptions and cancellation propagate;
    cancelling an executor await does not stop work already running in its thread.
    """
    from src.agent_lifecycle import get_or_create_monitor

    loop = asyncio.get_running_loop()
    _t_setup = time.perf_counter()
    monitor = await loop.run_in_executor(None, get_or_create_monitor, request.agent_id)
    # Hydrate a missing file's monitor from the existing DB history before
    # advancing it, at the same await point as the legacy admitted execution.
    from src.agent_monitor_state import (
        agent_needs_db_reconcile,
        hydrate_from_db_if_fresh,
        hydrate_resolved_authority_if_missing,
        mark_agent_needs_db_reconcile,
        reconcile_monitor_from_db,
    )
    if (
        getattr(monitor, "_needs_db_reconcile", False) is True
        or agent_needs_db_reconcile(request.agent_id)
    ):
        reconciled_ok = await reconcile_monitor_from_db(request.agent_id)
        if not reconciled_ok:
            # Fail closed: preserve _needs_db_reconcile = True and refuse to
            # advance potentially stale in-memory state when DB cannot be read.
            from src.services.checkpoint_service import CheckpointAssessmentCommitError

            monitor._needs_db_reconcile = True
            mark_agent_needs_db_reconcile(request.agent_id)
            raise CheckpointAssessmentCommitError(
                "Monitor state requires database reconciliation after an uncertain "
                "prior commit, but the database could not be read; retry once the "
                "database recovers."
            )
        monitor = await loop.run_in_executor(None, get_or_create_monitor, request.agent_id)
        monitor._needs_db_reconcile = False
    await hydrate_from_db_if_fresh(monitor, request.agent_id)
    if (
        getattr(monitor, "_cold_start_confirmation_lineage_status", None) == "hydration_uncertain"
        and isinstance(request.agent_state, dict)
        and request.agent_state.get("_staged_publish_slot") is not None
    ):
        # Fail closed on a zero-count monitor when DB hydration failed transiently
        # during a checkpoint-backed assessment: an earlier check-in may already
        # have committed to PostgreSQL before the snapshot file was written.
        from src.services.checkpoint_service import CheckpointAssessmentCommitError

        monitor._needs_hydration = True
        monitor._needs_db_reconcile = True
        mark_agent_needs_db_reconcile(request.agent_id)
        raise CheckpointAssessmentCommitError(
            "Fresh monitor hydration could not read PostgreSQL; refusing to "
            "advance from seed state while prior durable history is unknown."
        )
    if (
        getattr(monitor, "_needs_startup_db_sync", False) is True
        and getattr(monitor.state, "update_count", 0) > 0
    ):
        # Cold-loaded snapshot may lag PostgreSQL if a previous process crashed
        # after an atomic checkpoint commit and before writing the JSON file.
        # Fail closed if a configured DB backend cannot confirm freshness.
        reconciled_ok = await reconcile_monitor_from_db(
            request.agent_id, only_if_stale=True, fail_closed_on_error=True,
        )
        if reconciled_ok:
            monitor = await loop.run_in_executor(
                None, get_or_create_monitor, request.agent_id,
            )
            monitor._needs_startup_db_sync = False
        else:
            from src.db import get_db as _get_sync_db

            _sync_db = None
            try:
                _sync_db = _get_sync_db()
            except Exception:
                _sync_db = None
            if (
                _sync_db is not None
                and callable(getattr(_sync_db, "get_identity", None))
                and callable(getattr(_sync_db, "get_agent_state_history", None))
            ):
                from src.services.checkpoint_service import CheckpointAssessmentCommitError

                monitor._needs_startup_db_sync = True
                raise CheckpointAssessmentCommitError(
                    "Cold-loaded monitor snapshot could not verify freshness against "
                    "PostgreSQL; refusing to advance potentially stale state."
                )
    if getattr(monitor, "_needs_hydration", False) is True:
        try:
            if getattr(monitor.state, "update_count", 0) > 0:
                await hydrate_resolved_authority_if_missing(monitor, request.agent_id)
        finally:
            monitor._needs_hydration = False
    _perf_record_ms("ode.monitor_setup_ms", (time.perf_counter() - _t_setup) * 1000.0)

    prepare_restored = request.agent_state.pop("_prepare_restored_monitor", None)
    if callable(prepare_restored):
        await prepare_restored(monitor)

    from src.behavioral_sensor import actor_work_tool_stats_enabled

    if (
        actor_work_tool_stats_enabled()
        and "_actor_work_tool_stats" not in request.agent_state
    ):
        from src.audit_db import ensure_actor_work_tool_stats_async

        await ensure_actor_work_tool_stats_async(request.agent_id, request.agent_state)

    task_type = request.agent_state.get("task_type", "mixed")
    # P3 commit-before-monitor-mutation: when the caller passes an internal
    # staging slot, evaluate ODE/EMA on a deep-copied clone so live
    # monitors[agent_id] stays untouched until durable DB commit succeeds.
    staged_slot = request.agent_state.pop("_staged_publish_slot", None)
    working_monitor = monitor
    if (
        isinstance(staged_slot, dict)
        and callable(getattr(monitor, "clone_for_staged_update", None))
    ):
        working_monitor = monitor.clone_for_staged_update()
        staged_slot["base_monitor"] = monitor
        staged_slot["staged_monitor"] = working_monitor

    # This span includes default-executor queue wait as well as numpy work.
    # Keep run_in_executor: to_thread would additionally propagate contextvars.
    _t_numpy = time.perf_counter()
    result = await loop.run_in_executor(
        None,
        partial(
            working_monitor.process_update, request.agent_state,
            confidence=request.confidence, task_type=task_type,
        ),
    )
    _perf_record_ms("ode.numpy_step_ms", (time.perf_counter() - _t_numpy) * 1000.0)
    return EisvAssessment(result=result, monitor=working_monitor)
