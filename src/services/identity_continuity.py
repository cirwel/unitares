"""Helpers for reporting identity continuity mode across transports and health surfaces."""

from __future__ import annotations

import asyncio
import inspect
from typing import Any, Dict, Optional

_REDIS_PROBE_TIMEOUT_SECONDS = 2.0


def _pg_primary_sessions_enabled() -> bool:
    """Whether PostgreSQL session-binding reads are enabled (default ON)."""
    try:
        from config.governance_config import session_mirror_apply_enabled

        return bool(session_mirror_apply_enabled())
    except Exception:
        return True


def _pg_session_shadow_enabled() -> bool:
    """Whether PostgreSQL session-binding writes are enabled (default ON)."""
    try:
        from config.governance_config import session_mirror_shadow_enabled

        return bool(session_mirror_shadow_enabled())
    except Exception:
        return True


async def _probe_pg_migration_091_state() -> Optional[Dict[str, Any]]:
    """Probe PostgreSQL for migration 091 schema objects and reconciliation state.

    Returns:
      - ``None`` if no real DB connection is available (e.g. mocked unit tests
        or unreachable DB, which primary_db health reports separately).
      - ``{"missing_091": [...], "pg_primary_reconciled": True|False|None}``:
        * ``missing_091`` lists any missing migration-091 session/anchor objects.
        * ``pg_primary_reconciled`` is ``True`` when ``core.runtime_state``
          exists and records ``session_primary_mode = 'postgres_reconciled'``,
          ``False`` when ``core.runtime_state`` exists without that marker, or
          ``None`` when ``core.runtime_state`` is absent/unprobed.
    """
    try:
        from src.db import get_db

        db = get_db()
        if db is None:
            return None
        acquire_fn = getattr(db, "acquire", None)
        if not callable(acquire_fn):
            return None

        async def _check() -> Optional[Dict[str, Any]]:
            ctx = acquire_fn()
            if not hasattr(ctx, "__aenter__"):
                if inspect.iscoroutine(ctx):
                    ctx.close()
                return None
            async with ctx as conn:
                fetchrow = getattr(conn, "fetchrow", None)
                if not callable(fetchrow):
                    return None
                row = await fetchrow(
                    """
                    SELECT
                        to_regclass('core.session_bindings') IS NOT NULL AS has_session_bindings,
                        EXISTS (
                            SELECT 1 FROM information_schema.columns
                            WHERE table_schema = 'core'
                              AND table_name = 'session_bindings'
                              AND column_name = 'agent_label'
                        ) AS has_agent_label,
                        to_regclass('core.identity_anchors') IS NOT NULL AS has_identity_anchors,
                        to_regclass('core.runtime_state') IS NOT NULL AS has_runtime_state
                    """
                )
                if row is None:
                    return None
                try:
                    has_sb = row["has_session_bindings"]
                    has_al = row["has_agent_label"]
                    has_ia = row["has_identity_anchors"]
                except Exception:
                    return None
                if not (
                    isinstance(has_sb, bool)
                    and isinstance(has_al, bool)
                    and isinstance(has_ia, bool)
                ):
                    return None
                missing: list[str] = []
                if not has_sb:
                    missing.append("core.session_bindings")
                elif not has_al:
                    missing.append("core.session_bindings.agent_label")
                if not has_ia:
                    missing.append("core.identity_anchors")

                pg_primary_reconciled: Optional[bool] = None
                try:
                    has_rs = row["has_runtime_state"]
                except Exception:
                    has_rs = None
                if has_rs is True:
                    mode_row = await fetchrow(
                        "SELECT value AS session_primary_mode "
                        "FROM core.runtime_state "
                        "WHERE key = 'session_primary_mode'"
                    )
                    if mode_row is None:
                        pg_primary_reconciled = False
                    else:
                        try:
                            mode_val = mode_row["session_primary_mode"]
                        except Exception:
                            mode_val = None
                        pg_primary_reconciled = mode_val == "postgres_reconciled"

                return {
                    "missing_091": missing,
                    "pg_primary_reconciled": pg_primary_reconciled,
                }

        return await asyncio.wait_for(_check(), timeout=_REDIS_PROBE_TIMEOUT_SECONDS)
    except Exception:
        return None


async def _probe_pg_migration_091_missing() -> Optional[list[str]]:
    """Backwards-compatible wrapper returning missing migration-091 schema objects."""
    state = await _probe_pg_migration_091_state()
    return state["missing_091"] if isinstance(state, dict) else None


def _apply_migration_091_warning(status: Dict[str, Any], missing_091: list[str]) -> None:
    """Annotate a postgres-mode continuity status dict when migration 091 is absent."""
    if not missing_091:
        return
    missing_csv = ", ".join(missing_091)
    msg = (
        f"PostgreSQL migration 091_identity_anchors.sql is not applied "
        f"(missing {missing_csv}); apply db/postgres/migrations/091_identity_anchors.sql. "
        f"If upgrading from a pre-cutover Redis-primary stack, stop writers and run "
        f"'./scripts/unitares update' (Docker Compose) or apply 091_identity_anchors.sql "
        f"and run scripts/migration/migrate_redis_to_postgres.py."
    )
    status["status"] = "warning"
    status["reason"] = "migration_091_missing"
    status["migration_091_missing"] = list(missing_091)
    degraded = status.setdefault("degraded_capabilities", [])
    if isinstance(degraded, list):
        degraded.append(f"migration_091: missing {missing_csv}")
    caps = status.get("capabilities")
    if isinstance(caps, dict):
        if "core.identity_anchors" in missing_091:
            caps["identity_anchors"] = (
                "unavailable (apply db/postgres/migrations/091_identity_anchors.sql)"
            )
        if "core.session_bindings.agent_label" in missing_091:
            caps["session_binding"] = (
                "postgres (pre-091 fallback: agent_label column missing; apply 091_identity_anchors.sql)"
            )
    if status.get("warning"):
        status["warning"] = f"{status['warning']} {msg}"
    else:
        status["warning"] = msg


def _apply_unreconciled_warning(status: Dict[str, Any]) -> None:
    """Annotate a postgres-mode continuity status dict when core.runtime_state lacks postgres_reconciled."""
    msg = (
        "PostgreSQL core.runtime_state has not recorded "
        "session_primary_mode='postgres_reconciled'. If this deployment upgraded "
        "from Redis-primary without reconciling, quiesce writers and run "
        "scripts/migration/migrate_redis_to_postgres.py (or "
        "'./scripts/unitares update' on Docker Compose) to reconcile legacy Redis state."
    )
    status["status"] = "warning"
    status["pg_primary_reconciled"] = False
    status.setdefault("reason", "pg_primary_unreconciled")
    degraded = status.setdefault("degraded_capabilities", [])
    if isinstance(degraded, list):
        degraded.append(
            "pg_primary_reconciliation: core.runtime_state session_primary_mode != 'postgres_reconciled'"
        )
    if status.get("warning"):
        status["warning"] = f"{status['warning']} {msg}"
    else:
        status["warning"] = msg


async def apply_migration_091_probe(status: Dict[str, Any]) -> Dict[str, Any]:
    """Probe PostgreSQL for migration 091 schema objects and reconciliation marker."""
    if isinstance(status, dict) and status.get("mode") == "postgres":
        probe_state = await _probe_pg_migration_091_state()
        if isinstance(probe_state, dict):
            missing_091 = probe_state.get("missing_091") or []
            if missing_091:
                _apply_migration_091_warning(status, missing_091)
            reconciled = probe_state.get("pg_primary_reconciled")
            if reconciled is True:
                status["pg_primary_reconciled"] = True
            elif reconciled is False and bool(status.get("redis_configured")):
                _apply_unreconciled_warning(status)
    return status


def _apply_configured_redis_unavailable(status: Dict[str, Any]) -> None:
    """Annotate continuity status consistently when Redis is configured but unreachable."""
    status["configured_but_unavailable"] = True
    status["status"] = "warning"
    caps = status.get("capabilities")
    if isinstance(caps, dict) and "metadata_cache" in caps:
        caps["metadata_cache"] = (
            "in-process (optional redis cache configured but unavailable)"
        )
    if _pg_primary_sessions_enabled() and _pg_session_shadow_enabled():
        status["note"] = (
            "PostgreSQL is authoritative for identities, session bindings, onboard pins, "
            "identity anchors, OAuth state, and provider cooldowns. Optional Redis cache "
            "is configured but unavailable."
        )
        status["warning"] = (
            "Optional Redis cache is configured but unreachable; PostgreSQL remains "
            "authoritative for all durable session and identity state."
        )
    elif _pg_primary_sessions_enabled():
        status["note"] = (
            "Misconfigured session continuity: UNITARES_SESSION_MIRROR_APPLY=1 is enabled "
            "while UNITARES_SESSION_MIRROR_SHADOW=0 disables PostgreSQL session writes, "
            "and optional Redis is configured but unavailable."
        )
        status["warning"] = (
            "UNITARES_SESSION_MIRROR_APPLY is enabled while UNITARES_SESSION_MIRROR_SHADOW "
            "is disabled and Redis is unavailable; new session bindings are not durable."
        )
    else:
        status["note"] = (
            "Redis is configured but unavailable; identity continuity is running in degraded-local "
            "mode with process-local session bindings and PostgreSQL persistence."
        )
        status["warning"] = (
            "Redis connectivity failed during startup; degraded-local continuity is active."
        )


async def _clear_pg_reconciled_marker_on_rollback() -> None:
    """Fail-closed startup clear of core.runtime_state session_primary_mode when APPLY=0.

    Called ONLY during startup (``probe_identity_continuity_status``), never on
    ``/health/deep``, so rolling back via direct ``docker compose --profile redis up -d``
    or native start with ``UNITARES_SESSION_MIRROR_APPLY=0`` ensures returning to
    ``APPLY=1`` later re-reconciles Redis -> PostgreSQL.

    Raises ``RuntimeError`` if PostgreSQL is unavailable, times out, or rejects
    the delete so rollback writers never start while a stale ``postgres_reconciled``
    marker survives.
    """
    from src.db import get_db

    db = get_db()
    if db is None:
        raise RuntimeError(
            "Cannot clear PostgreSQL core.runtime_state session_primary_mode on "
            "UNITARES_SESSION_MIRROR_APPLY=0 rollback (database backend is None); "
            "refusing to start rollback writers with a potentially stale reconciliation marker."
        )
    acquire_fn = getattr(db, "acquire", None)
    if not callable(acquire_fn):
        raise RuntimeError(
            "Cannot clear PostgreSQL core.runtime_state session_primary_mode on "
            "UNITARES_SESSION_MIRROR_APPLY=0 rollback (database backend lacks acquire()); "
            "refusing to start rollback writers with a potentially stale reconciliation marker."
        )

    async def _clear() -> None:
        ctx = acquire_fn()
        if not hasattr(ctx, "__aenter__"):
            if inspect.iscoroutine(ctx):
                ctx.close()
            raise RuntimeError(
                "Database acquire() did not return an async context manager."
            )
        async with ctx as conn:
            execute = getattr(conn, "execute", None)
            if not callable(execute):
                raise RuntimeError("Database connection lacks execute().")
            await execute(
                "DO $$ BEGIN IF to_regclass('core.runtime_state') IS NOT NULL THEN "
                "DELETE FROM core.runtime_state WHERE key = 'session_primary_mode'; "
                "END IF; END $$;"
            )

    try:
        await asyncio.wait_for(_clear(), timeout=_REDIS_PROBE_TIMEOUT_SECONDS)
    except Exception as exc:
        raise RuntimeError(
            "Failed to clear PostgreSQL core.runtime_state session_primary_mode on "
            "UNITARES_SESSION_MIRROR_APPLY=0 rollback; refusing to start rollback "
            f"writers while a stale reconciliation marker may survive ({type(exc).__name__}: {exc})."
        ) from exc


async def probe_identity_continuity_status() -> Dict[str, Any]:
    """Probe actual Redis operability and PG migration 091 schema before announcing continuity mode."""
    redis_configured = False
    redis_operational = False
    try:
        from src.cache import get_redis, is_redis_enabled

        redis_configured = bool(is_redis_enabled())
        if redis_configured:
            client = await asyncio.wait_for(
                get_redis(), timeout=_REDIS_PROBE_TIMEOUT_SECONDS
            )
            if client is not None:
                ping = getattr(client, "ping", None)
                if callable(ping):
                    res = ping()
                    if hasattr(res, "__await__"):
                        res = await asyncio.wait_for(
                            res, timeout=_REDIS_PROBE_TIMEOUT_SECONDS
                        )
                    redis_operational = bool(res)
                else:
                    redis_operational = True
    except Exception:
        redis_operational = False

    if not _pg_primary_sessions_enabled():
        await _clear_pg_reconciled_marker_on_rollback()

    status = get_identity_continuity_status(
        redis_present=redis_operational,
        redis_operational=redis_operational,
        redis_configured=redis_configured,
    )
    await apply_migration_091_probe(status)
    return status


def get_identity_continuity_status(
    *,
    redis_present: Optional[bool] = None,
    redis_operational: Optional[bool] = None,
    redis_configured: Optional[bool] = None,
) -> Dict[str, Any]:
    """Describe the active identity continuity backing store and posture."""
    if redis_present is None:
        try:
            from src.cache import is_redis_available

            redis_present = bool(is_redis_available())
        except Exception:
            redis_present = False

    if redis_operational is None:
        redis_operational = bool(redis_present)

    def _finalize(result: Dict[str, Any]) -> Dict[str, Any]:
        result["redis_configured"] = (
            bool(redis_configured)
            if redis_configured is not None
            else bool(redis_present)
        )
        if redis_configured is True and not redis_operational:
            _apply_configured_redis_unavailable(result)
        return result

    pg_apply = _pg_primary_sessions_enabled()
    pg_shadow = _pg_session_shadow_enabled()

    if pg_apply and pg_shadow:
        status = "warning" if (redis_present and not redis_operational) else "healthy"
        backend = (
            "postgres (core.session_bindings) + optional redis cache"
            if redis_present
            else "postgres (core.session_bindings)"
        )
        note = (
            "PostgreSQL is the durable source of truth for identities, session bindings, "
            "onboard pins, identity anchors, OAuth state, and provider cooldowns. "
            + (
                "Optional Redis acceleration cache is present."
                if redis_present
                else "Optional Redis cache is not configured."
            )
        )
        capabilities = {
            "identity_persistence": "postgres (survives restart)",
            "session_binding": (
                "postgres (core.session_bindings, survives restart; optional redis cache present)"
                if redis_present
                else "postgres (core.session_bindings, survives restart)"
            ),
            "onboard_pins": "postgres (core.onboard_pins, 30min TTL, survives restart)",
            "identity_anchors": "postgres (core.identity_anchors, 4h TTL, survives restart)",
            "oauth_state": "postgres (core.oauth_state, survives restart)",
            "provider_cooldowns": "postgres (core.provider_cooldowns, survives restart)",
            "metadata_cache": (
                "redis (optional acceleration cache)"
                if redis_present
                else "in-process (optional redis cache not configured)"
            ),
        }
        payload: Dict[str, Any] = {
            "status": status,
            "mode": "postgres",
            "redis_present": bool(redis_present),
            "source_of_truth": (
                "postgres (identities, session bindings, onboard pins, "
                "identity anchors, OAuth, cooldowns)"
            ),
            "identity_source_of_truth": "postgres",
            "session_binding_source_of_truth": "postgres",
            "session_binding_backend": backend,
            "capabilities": capabilities,
            "degraded_capabilities": [],
            "note": note,
        }
        if redis_present and not redis_operational:
            payload["warning"] = (
                "Optional Redis cache is present but not operating cleanly; "
                "PostgreSQL remains authoritative."
            )
        return _finalize(payload)

    if pg_apply and not pg_shadow:
        # Misconfigured posture: PostgreSQL reads are enabled while PostgreSQL
        # writes (UNITARES_SESSION_MIRROR_SHADOW) are disabled. Do NOT report
        # healthy PG durability.
        fallback_binding = "redis" if redis_present else "in-memory"
        return _finalize({
            "status": "warning",
            "mode": "degraded-postgres",
            "redis_present": bool(redis_present),
            "source_of_truth": (
                "postgres (identities); "
                + ("redis (writes only — PG session writes disabled)" if redis_present else "in-memory (PG session writes disabled, lost on restart)")
            ),
            "identity_source_of_truth": "postgres",
            "session_binding_source_of_truth": fallback_binding,
            "session_binding_backend": (
                "postgres reads without postgres writes (UNITARES_SESSION_MIRROR_SHADOW=0)"
            ),
            "capabilities": {
                "identity_persistence": "postgres (survives restart)",
                "session_binding": (
                    "degraded (PG reads on, PG writes off via UNITARES_SESSION_MIRROR_SHADOW=0)"
                ),
                "onboard_pins": (
                    "degraded (PG writes disabled; falling back to redis)"
                    if redis_present
                    else "degraded (PG writes disabled and redis absent)"
                ),
                "identity_anchors": (
                    "degraded (PG writes disabled; falling back to redis)"
                    if redis_present
                    else "degraded (PG writes disabled and redis absent)"
                ),
                "oauth_state": "postgres (core.oauth_state, survives restart)",
                "provider_cooldowns": "postgres (core.provider_cooldowns, survives restart)",
                "metadata_cache": (
                    "redis (optional acceleration cache)"
                    if redis_present
                    else "in-process (optional redis cache not configured)"
                ),
            },
            "degraded_capabilities": [
                "session_binding: UNITARES_SESSION_MIRROR_APPLY=1 without UNITARES_SESSION_MIRROR_SHADOW=1; new session bindings, onboard pins, and identity anchors are not persisted to PostgreSQL",
            ],
            "warning": (
                "UNITARES_SESSION_MIRROR_APPLY is enabled while UNITARES_SESSION_MIRROR_SHADOW "
                "is disabled; new session bindings, onboard pins, and identity anchors are not "
                "written to PostgreSQL. Enable UNITARES_SESSION_MIRROR_SHADOW=1 or set "
                "UNITARES_SESSION_MIRROR_APPLY=0."
            ),
            "note": (
                "Degraded session continuity: PostgreSQL primary reads are enabled "
                "(UNITARES_SESSION_MIRROR_APPLY=1) while PostgreSQL session writes are disabled "
                "(UNITARES_SESSION_MIRROR_SHADOW=0)."
            ),
        })

    # Legacy rollback mode (UNITARES_SESSION_MIRROR_APPLY=0)
    mode = "redis" if redis_present else "degraded-local"

    if mode == "redis":
        status = "healthy" if redis_operational else "warning"
        note = (
            "Legacy rollback mode (UNITARES_SESSION_MIRROR_APPLY=0): Redis is "
            "the AUTHORITATIVE store for live session bindings — most active "
            "sessions exist only in Redis, because the default resolve path is "
            "persist=False. PostgreSQL is durable for identities; losing Redis "
            "loses live session bindings in this rollback posture."
        )
    else:
        status = "healthy"
        note = (
            "Legacy rollback mode (UNITARES_SESSION_MIRROR_APPLY=0) and Redis is absent; "
            "identity continuity is running in degraded-local mode with process-local "
            "session bindings and PostgreSQL persistence."
        )

    if mode == "redis":
        capabilities = {
            "identity_persistence": "postgres (survives restart)",
            "session_binding": "redis-backed (cross-process, fast TTL expiry)",
            "onboard_pins": "redis (30min TTL, browser fingerprint resumption)",
            "metadata_cache": "redis (sub-ms reads)",
        }
        degraded_capabilities: list = []
    else:
        capabilities = {
            "identity_persistence": "postgres (survives restart)",
            "session_binding": "in-memory (this process only, lost on restart)",
            "onboard_pins": "unavailable (redis-only in rollback mode)",
            "metadata_cache": "in-memory (per-process, no shared cache)",
        }
        degraded_capabilities = [
            "session_binding: in-memory only, lost on restart, not shared across processes",
            "onboard_pins: unavailable, clients must pass explicit client_session_id",
            "metadata_cache: per-process only, no cross-instance sharing",
        ]

    payload = {
        "status": status,
        "mode": mode,
        "redis_present": bool(redis_present),
        "source_of_truth": (
            "postgres (identities); redis (live session bindings)"
            if mode == "redis"
            else "postgres (identities); in-memory (session bindings, lost on restart)"
        ),
        "identity_source_of_truth": "postgres",
        "session_binding_source_of_truth": "redis" if mode == "redis" else "in-memory",
        "session_binding_backend": (
            "redis-backed session cache" if mode == "redis" else "in-memory fallback cache"
        ),
        "capabilities": capabilities,
        "degraded_capabilities": degraded_capabilities,
        "note": note,
    }
    if mode == "redis" and not redis_operational:
        payload["warning"] = (
            "Redis is present but not operating cleanly; fallback session behavior may be active."
        )
    return _finalize(payload)


def format_identity_continuity_startup_message(status: Optional[Dict[str, Any]] = None) -> str:
    """Render a single-line startup message for operators."""
    status = status or get_identity_continuity_status()
    redis_clause = "Redis present" if status.get("redis_present") else "Redis absent"
    binding = status.get("session_binding_source_of_truth", "unknown")
    return (
        f"Identity continuity mode: {status.get('mode', 'unknown')} "
        f"({redis_clause}; identities durable in PostgreSQL, "
        f"live session bindings authoritative in {binding})"
    )
