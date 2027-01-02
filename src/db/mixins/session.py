"""Session operations mixin for PostgresBackend."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from typing import Any, Dict, List, Optional

from ..base import SessionRecord
from .identity import identity_join_on_id_sql
from src.logging_utils import get_logger

logger = get_logger(__name__)

# Sentinel NIL UUID written to core.session_bindings when SessionCache.unbind()
# runs with optional Redis enabled so a failed Redis delete cannot resurrect
# the unbound session via transitional Redis read-through once Redis recovers.
# Satisfies CHECK (agent_uuid ~ '^[0-9a-fA-F-]{36}$') and is reaped by
# core.cleanup_expired_sessions() when expires_at elapses.
SESSION_UNBOUND_TOMBSTONE_UUID = "00000000-0000-0000-0000-000000000000"

_SESSION_IDENTITY_JOIN_SQL = identity_join_on_id_sql("s", "i")


_WARNED_MISSING_091_AGENT_LABEL = False
_WARNED_MISSING_091_IDENTITY_ANCHORS = False


def _is_undefined_column_error(exc: BaseException, column_name: str) -> bool:
    if getattr(exc, "sqlstate", None) == "42703":
        return column_name in str(exc) or not str(exc)
    return "UndefinedColumnError" in type(exc).__name__ and column_name in str(exc)


def _is_undefined_table_error(exc: BaseException, table_name: str) -> bool:
    if getattr(exc, "sqlstate", None) == "42P01":
        return table_name in str(exc) or not str(exc)
    return "UndefinedTableError" in type(exc).__name__ and table_name in str(exc)


def _warn_missing_091_agent_label_once() -> None:
    global _WARNED_MISSING_091_AGENT_LABEL
    if not _WARNED_MISSING_091_AGENT_LABEL:
        _WARNED_MISSING_091_AGENT_LABEL = True
        logger.warning(
            "[MIGRATION_091_MISSING] core.session_bindings.agent_label column is absent; "
            "apply db/postgres/migrations/091_identity_anchors.sql — falling back to "
            "pre-091 session binding SQL for rolling-upgrade compatibility"
        )


def _warn_missing_091_identity_anchors_once() -> None:
    global _WARNED_MISSING_091_IDENTITY_ANCHORS
    if not _WARNED_MISSING_091_IDENTITY_ANCHORS:
        _WARNED_MISSING_091_IDENTITY_ANCHORS = True
        logger.warning(
            "[MIGRATION_091_MISSING] core.identity_anchors table is absent; "
            "apply db/postgres/migrations/091_identity_anchors.sql — skipping "
            "PostgreSQL identity anchor read/write until migration 091 is applied"
        )


class SessionMixin:
    """Session CRUD operations."""

    async def create_session(
        self,
        session_id: str,
        identity_id: int,
        expires_at,
        client_type: Optional[str] = None,
        client_info: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """
        Create a new session row (or reclaim an ended/expired row for the same session_id).

        Returns True when a row is inserted or an inactive/expired row is
        reclaimed. If an active, unexpired row for ``session_id`` already
        exists, returns False without mutating it.
        """
        async with self.acquire() as conn:
            try:
                result = await conn.execute(
                    """
                    INSERT INTO core.sessions (session_id, identity_id, expires_at, client_type, client_info)
                    VALUES ($1, $2, $3, $4, $5)
                    ON CONFLICT (session_id) DO UPDATE
                    SET identity_id = EXCLUDED.identity_id,
                        created_at = now(),
                        last_active = now(),
                        expires_at = EXCLUDED.expires_at,
                        client_type = EXCLUDED.client_type,
                        client_info = EXCLUDED.client_info,
                        is_active = TRUE
                    WHERE core.sessions.is_active = FALSE
                       OR core.sessions.expires_at <= now()
                    """,
                    session_id, identity_id, expires_at, client_type, json.dumps(client_info or {}),
                )
                return "INSERT 0 1" in result
            except Exception:
                return False

    async def refresh_session_bind_fingerprint(
        self,
        session_id: str,
        identity_id: int,
        bind_ip_ua: str,
    ) -> bool:
        """Refresh ``client_info.bind_ip_ua`` (and its UTC timestamp) on an
        active same-identity session row."""
        async with self.acquire() as conn:
            try:
                result = await conn.execute(
                    """
                    UPDATE core.sessions
                    SET client_info = COALESCE(client_info, '{}'::jsonb)
                        || jsonb_build_object(
                            'bind_ip_ua', $3::text,
                            'bind_ip_ua_at', to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"+00:00"')
                        )
                    WHERE session_id = $1
                      AND identity_id = $2
                      AND is_active = TRUE
                    """,
                    session_id,
                    identity_id,
                    bind_ip_ua,
                )
                return "UPDATE 1" in result
            except Exception:
                return False

    async def get_session(self, session_id: str) -> Optional[SessionRecord]:
        async with self.acquire() as conn:
            row = await conn.fetchrow(
                f"""
                SELECT s.session_id, s.identity_id, i.agent_id, s.created_at, s.last_active,
                       s.expires_at, s.is_active, s.client_type, s.client_info, s.metadata
                FROM core.sessions s
                {_SESSION_IDENTITY_JOIN_SQL}
                WHERE s.session_id = $1
                """,
                session_id,
            )
            if not row:
                return None
            return self._row_to_session(row)

    async def update_session_activity(self, session_id: str) -> bool:
        from config.governance_config import GovernanceConfig
        ttl_hours = int(GovernanceConfig.SESSION_TTL_HOURS)
        async with self.acquire() as conn:
            result = await conn.execute(
                """
                UPDATE core.sessions
                SET last_active = now(),
                    expires_at = now() + ($2 * interval '1 hour')
                WHERE session_id = $1 AND is_active = TRUE
                """,
                session_id,
                ttl_hours,
            )
            return "UPDATE 1" in result

    async def end_session(self, session_id: str) -> bool:
        async with self.acquire() as conn:
            result = await conn.execute(
                """
                UPDATE core.sessions
                SET is_active = FALSE
                WHERE session_id = $1
                """,
                session_id,
            )
            return "UPDATE 1" in result

    async def get_active_sessions_for_identity(
        self,
        identity_id: int,
    ) -> List[SessionRecord]:
        async with self.acquire() as conn:
            rows = await conn.fetch(
                f"""
                SELECT s.session_id, s.identity_id, i.agent_id, s.created_at, s.last_active,
                       s.expires_at, s.is_active, s.client_type, s.client_info, s.metadata
                FROM core.sessions s
                {_SESSION_IDENTITY_JOIN_SQL}
                WHERE s.identity_id = $1 AND s.is_active = TRUE AND s.expires_at > now()
                ORDER BY s.last_active DESC
                """,
                identity_id,
            )
            return [self._row_to_session(r) for r in rows]

    async def get_last_inactive_session(
        self,
        identity_id: int,
    ) -> Optional[SessionRecord]:
        """Get most recent inactive session for an identity."""
        async with self.acquire() as conn:
            row = await conn.fetchrow(
                f"""
                SELECT s.session_id, s.identity_id, i.agent_id, s.created_at, s.last_active,
                       s.expires_at, s.is_active, s.client_type, s.client_info, s.metadata
                FROM core.sessions s
                {_SESSION_IDENTITY_JOIN_SQL}
                WHERE s.identity_id = $1 AND s.is_active = FALSE
                ORDER BY s.last_active DESC
                LIMIT 1
                """,
                identity_id,
            )
            if not row:
                return None
            return self._row_to_session(row)

    async def cleanup_expired_sessions(self) -> int:
        async with self.acquire() as conn:
            result = await conn.fetchval("SELECT core.cleanup_expired_sessions()")
            return result or 0

    def _row_to_session(self, row) -> SessionRecord:
        return SessionRecord(
            session_id=row["session_id"],
            identity_id=row["identity_id"],
            agent_id=row["agent_id"],
            created_at=row["created_at"],
            last_active=row["last_active"],
            expires_at=row["expires_at"],
            is_active=row["is_active"],
            client_type=row["client_type"],
            client_info=json.loads(row["client_info"]) if isinstance(row["client_info"], str) else row["client_info"],
            metadata=json.loads(row["metadata"]) if isinstance(row["metadata"], str) else row["metadata"],
        )

    # ------------------------------------------------------------------
    # Session-binding mirror (Redis-retirement Phase 1)
    #
    # FK-less durable mirror of the Redis session: payload, keyed by
    # session_key. INERT — nothing in production calls these yet; the
    # dual-write/read wiring is a separate flag-gated PR. See
    # docs/proposals/archive/redis-retirement-phase-1-plan.md.
    # ------------------------------------------------------------------

    async def upsert_session_binding(
        self,
        session_key: str,
        agent_uuid: str,
        *,
        public_agent_id: Optional[str] = None,
        display_agent_id: Optional[str] = None,
        api_key_hash: Optional[str] = None,
        spawn_reason: Optional[str] = None,
        bind_ip_ua: Optional[str] = None,
        trajectory_required: bool = False,
        expires_at=None,
        mint_guard: bool = False,
        respect_tombstone: bool = False,
        agent_label: Optional[str] = None,
        expected_agent_uuid: Optional[str] = None,
        expected_bound_at: Optional[Any] = None,
    ) -> Optional[str]:
        """Upsert a session_key -> agent_uuid binding into core.session_bindings.

        Returns one of:
          - ``"inserted"``: a new row was created
          - ``"updated"``:  an existing row was updated
          - ``"blocked"``:  ``mint_guard=True`` and an existing live row binds a
                            *different* ``agent_uuid`` (S21-a collision), or
                            ``respect_tombstone=True`` and a live unbind
                            tombstone occupies the slot (fallback promotion guard)
          - ``None``:       exact row-state CAS (``expected_agent_uuid``,
                            ``expected_bound_at``) rejected the conditional
                            update atomically (0 rows returned; zero clocks,
                            invariant to await delays and cross-host skew)

        Falls back to pre-091 SQL (omitting ``agent_label``) with a once-per-process
        warning if migration ``091_identity_anchors.sql`` has not been applied yet.
        """
        if (expected_agent_uuid is None) != (expected_bound_at is None):
            raise ValueError(
                "expected_agent_uuid and expected_bound_at must both be set"
            )
        parsed_expected_bound_at = expected_bound_at
        if isinstance(parsed_expected_bound_at, str):
            from datetime import datetime, timezone

            dt = datetime.fromisoformat(parsed_expected_bound_at.replace("Z", "+00:00"))
            parsed_expected_bound_at = (
                dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
            )

        async def _execute_upsert(*, include_agent_label: bool):
            params: list[Any] = [
                session_key, agent_uuid, public_agent_id, display_agent_id,
                api_key_hash, spawn_reason, bind_ip_ua, trajectory_required,
                expires_at,
            ]
            if include_agent_label:
                params.append(agent_label)

            # Exact-row CAS heal path: MUST execute a pure conditional UPDATE
            # (never INSERT ... ON CONFLICT) so deleting row A between read and
            # heal matches 0 rows instead of recreating the deleted binding!
            if expected_agent_uuid is not None and parsed_expected_bound_at is not None:
                params.append(expected_agent_uuid)
                uuid_param = f"${len(params)}"
                params.append(parsed_expected_bound_at)
                bound_param = f"${len(params)}"
                if include_agent_label:
                    label_set_sql = """,
                    agent_label         = CASE
                        WHEN core.session_bindings.agent_uuid = $2
                             AND (core.session_bindings.expires_at IS NULL OR core.session_bindings.expires_at > now())
                        THEN COALESCE($10::text, core.session_bindings.agent_label)
                        ELSE $10::text
                    END"""
                else:
                    label_set_sql = ""
                where_conditions = [
                    "core.session_bindings.session_key = $1",
                    f"core.session_bindings.agent_uuid = {uuid_param}",
                    f"core.session_bindings.bound_at = {bound_param}",
                    "(core.session_bindings.expires_at IS NULL OR core.session_bindings.expires_at > now())",
                ]
                if mint_guard:
                    where_conditions.append("core.session_bindings.agent_uuid = $2")
                where_sql = " AND ".join(where_conditions)
                sql = f"""
                    UPDATE core.session_bindings SET
                        agent_uuid          = $2,
                        public_agent_id     = $3,
                        display_agent_id    = $4,
                        api_key_hash        = $5,
                        spawn_reason        = CASE
                            WHEN core.session_bindings.agent_uuid = $2
                                 AND (core.session_bindings.expires_at IS NULL OR core.session_bindings.expires_at > now())
                            THEN COALESCE($6::text, core.session_bindings.spawn_reason)
                            ELSE $6::text
                        END,
                        bind_ip_ua          = CASE
                            WHEN core.session_bindings.agent_uuid = $2
                                 AND (core.session_bindings.expires_at IS NULL OR core.session_bindings.expires_at > now())
                            THEN COALESCE($7::text, core.session_bindings.bind_ip_ua)
                            ELSE $7::text
                        END,
                        bound_at            = CASE
                            WHEN $7::text IS NOT NULL
                                 OR core.session_bindings.agent_uuid <> $2
                                 OR (core.session_bindings.expires_at IS NOT NULL AND core.session_bindings.expires_at <= now())
                            THEN now()
                            ELSE core.session_bindings.bound_at
                        END,
                        trajectory_required = $8,
                        bind_count          = core.session_bindings.bind_count + 1,
                        expires_at          = $9{label_set_sql}
                    WHERE {where_sql}
                    RETURNING FALSE AS inserted, bound_at
                """
                async with self.acquire() as conn:
                    return await conn.fetchrow(sql, *params)

            if mint_guard:
                tombstone_clause = (
                    ""
                    if respect_tombstone
                    else f"OR core.session_bindings.agent_uuid = '{SESSION_UNBOUND_TOMBSTONE_UUID}' "
                )
                guard_clause = (
                    "WHERE (core.session_bindings.agent_uuid = EXCLUDED.agent_uuid "
                    f"{tombstone_clause}"
                    "OR (core.session_bindings.expires_at IS NOT NULL "
                    "AND core.session_bindings.expires_at <= now()))"
                )
            else:
                guard_clause = ""
            if include_agent_label:
                cols_sql = "bound_at, expires_at, agent_label"
                vals_sql = "$1, $2, $3, $4, $5, $6, $7, $8, now(), $9, $10"
                label_update_sql = """,
                agent_label         = CASE
                    WHEN core.session_bindings.agent_uuid = EXCLUDED.agent_uuid
                         AND (core.session_bindings.expires_at IS NULL OR core.session_bindings.expires_at > now())
                    THEN COALESCE(EXCLUDED.agent_label, core.session_bindings.agent_label)
                    ELSE EXCLUDED.agent_label
                END"""
            else:
                cols_sql = "bound_at, expires_at"
                vals_sql = "$1, $2, $3, $4, $5, $6, $7, $8, now(), $9"
                label_update_sql = ""
            sql = f"""
                INSERT INTO core.session_bindings (
                    session_key, agent_uuid, public_agent_id, display_agent_id,
                    api_key_hash, spawn_reason, bind_ip_ua, trajectory_required,
                    {cols_sql}
                ) VALUES ({vals_sql})
                ON CONFLICT (session_key) DO UPDATE SET
                    agent_uuid          = EXCLUDED.agent_uuid,
                    public_agent_id     = EXCLUDED.public_agent_id,
                    display_agent_id    = EXCLUDED.display_agent_id,
                    api_key_hash        = EXCLUDED.api_key_hash,
                    spawn_reason        = CASE
                        WHEN core.session_bindings.agent_uuid = EXCLUDED.agent_uuid
                             AND (core.session_bindings.expires_at IS NULL OR core.session_bindings.expires_at > now())
                        THEN COALESCE(EXCLUDED.spawn_reason, core.session_bindings.spawn_reason)
                        ELSE EXCLUDED.spawn_reason
                    END,
                    bind_ip_ua          = CASE
                        WHEN core.session_bindings.agent_uuid = EXCLUDED.agent_uuid
                             AND (core.session_bindings.expires_at IS NULL OR core.session_bindings.expires_at > now())
                        THEN COALESCE(EXCLUDED.bind_ip_ua, core.session_bindings.bind_ip_ua)
                        ELSE EXCLUDED.bind_ip_ua
                    END,
                    bound_at            = CASE
                        WHEN EXCLUDED.bind_ip_ua IS NOT NULL
                             OR core.session_bindings.agent_uuid <> EXCLUDED.agent_uuid
                             OR (core.session_bindings.expires_at IS NOT NULL AND core.session_bindings.expires_at <= now())
                        THEN now()
                        ELSE core.session_bindings.bound_at
                    END,
                    trajectory_required = EXCLUDED.trajectory_required,
                    bind_count          = core.session_bindings.bind_count + 1,
                    expires_at          = EXCLUDED.expires_at{label_update_sql}
                {guard_clause}
                RETURNING (xmax = 0) AS inserted, bound_at
            """
            async with self.acquire() as conn:
                return await conn.fetchrow(sql, *params)

        has_label = getattr(self, "_has_session_binding_agent_label", None)
        if has_label is False:
            row = await _execute_upsert(include_agent_label=False)
        else:
            try:
                row = await _execute_upsert(include_agent_label=True)
                self._has_session_binding_agent_label = True
            except Exception as exc:
                if _is_undefined_column_error(exc, "agent_label"):
                    self._has_session_binding_agent_label = False
                    _warn_missing_091_agent_label_once()
                    row = await _execute_upsert(include_agent_label=False)
                else:
                    raise

        if row is None:
            return "blocked" if mint_guard else None
        bound_at = row.get("bound_at") if hasattr(row, "get") else None
        if bound_at is not None:
            try:
                from src.cache.session_cache import record_observed_pg_binding
                record_observed_pg_binding(session_key, agent_uuid, bound_at)
            except Exception:
                pass
        return "inserted" if row["inserted"] else "updated"

    async def get_session_binding(
        self,
        session_key: str,
        *,
        include_tombstone: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Read a live (unexpired) session binding as a plain dict, or None.

        Returns a dict (not a dataclass) so callers like the PATH 2 fingerprint
        hijack check can do binding.get("bind_ip_ua") uniformly. Expired rows
        (expires_at <= now) are treated as absent — Redis enforced this via TTL;
        PG must filter explicitly. expires_at IS NULL means permanent.
        Falls back cleanly to ``NULL::text AS agent_label`` on pre-091 databases.

        Live unbind tombstones (``agent_uuid == SESSION_UNBOUND_TOMBSTONE_UUID``)
        return ``None`` by default so callers never mistake the NIL sentinel for
        an agent; pass ``include_tombstone=True`` on Redis read-through paths to
        distinguish an explicit unbind from an absent row.
        """
        sql_with_label = """
            SELECT session_key, agent_uuid, public_agent_id, display_agent_id,
                   api_key_hash, spawn_reason, bind_ip_ua, trajectory_required,
                   bind_count, bound_at, expires_at, agent_label
            FROM core.session_bindings
            WHERE session_key = $1
              AND (expires_at IS NULL OR expires_at > now())
        """
        sql_without_label = """
            SELECT session_key, agent_uuid, public_agent_id, display_agent_id,
                   api_key_hash, spawn_reason, bind_ip_ua, trajectory_required,
                   bind_count, bound_at, expires_at, NULL::text AS agent_label
            FROM core.session_bindings
            WHERE session_key = $1
              AND (expires_at IS NULL OR expires_at > now())
        """

        def _format_row(row: Any) -> Optional[Dict[str, Any]]:
            if not row:
                return None
            data = dict(row)
            if str(data.get("agent_uuid") or "") == SESSION_UNBOUND_TOMBSTONE_UUID:
                if include_tombstone:
                    return {
                        "session_key": data.get("session_key", session_key),
                        "agent_uuid": SESSION_UNBOUND_TOMBSTONE_UUID,
                        "tombstone": True,
                        "bound_at": data.get("bound_at"),
                        "expires_at": data.get("expires_at"),
                    }
                return None
            return data

        has_label = getattr(self, "_has_session_binding_agent_label", None)
        if has_label is False:
            async with self.acquire() as conn:
                row = await conn.fetchrow(sql_without_label, session_key)
                return _format_row(row)
        try:
            async with self.acquire() as conn:
                row = await conn.fetchrow(sql_with_label, session_key)
                self._has_session_binding_agent_label = True
                return _format_row(row)
        except Exception as exc:
            if _is_undefined_column_error(exc, "agent_label"):
                self._has_session_binding_agent_label = False
                _warn_missing_091_agent_label_once()
                async with self.acquire() as conn:
                    row = await conn.fetchrow(sql_without_label, session_key)
                    return _format_row(row)
            raise

    async def refresh_session_binding_fingerprint(
        self, session_key: str, agent_uuid: str, bind_ip_ua: str,
    ) -> bool:
        """Replace bind_ip_ua on a binding that already maps to ``agent_uuid``.

        Only ever touches the fingerprint, and only on a row for the same UUID,
        so it cannot rebind a session to a different agent. True if a row was
        updated.
        """
        async with self.acquire() as conn:
            row = await conn.fetchrow(
                """
                UPDATE core.session_bindings
                SET bind_ip_ua = $3,
                    bound_at = now()
                WHERE session_key = $1 AND agent_uuid = $2
                  AND bind_ip_ua IS DISTINCT FROM $3
                RETURNING bound_at
                """,
                session_key, agent_uuid, bind_ip_ua,
            )
            if row is not None:
                bound_at = row.get("bound_at") if hasattr(row, "get") else None
                try:
                    from src.cache.session_cache import (
                        clear_observed_pg_binding,
                        record_observed_pg_binding,
                    )
                    if bound_at is not None:
                        record_observed_pg_binding(session_key, agent_uuid, bound_at)
                    else:
                        clear_observed_pg_binding(session_key)
                except Exception:
                    pass
                return True
            return False

    async def delete_session_binding(
        self,
        session_key: str,
        *,
        expected_agent_uuid: Optional[str] = None,
        expected_bound_at: Optional[datetime] = None,
        tombstone_ttl_seconds: Optional[int] = None,
    ) -> bool:
        """Remove a session binding (e.g. on force_new). True if a row was removed.

        When both ``expected_agent_uuid`` and ``expected_bound_at`` are supplied,
        executes an exact-row CAS delete/tombstone so a delayed unbind cannot
        erase a newer replacement binding committed for the same ``session_key``.

        When ``tombstone_ttl_seconds`` is supplied (used when optional Redis is
        enabled), writes a TTL-bounded NIL-UUID tombstone row instead of hard
        deleting so a failed Redis delete cannot resurrect the unbound session
        via transitional Redis read-through once Redis recovers.
        """
        expected_dt: Optional[datetime] = None
        if expected_agent_uuid is not None and expected_bound_at is not None:
            expected_dt = (
                expected_bound_at.replace(tzinfo=timezone.utc)
                if expected_bound_at.tzinfo is None
                else expected_bound_at.astimezone(timezone.utc)
            )

        if tombstone_ttl_seconds is not None:
            ttl_secs = max(1, int(tombstone_ttl_seconds))

            async def _execute_tombstone(*, include_agent_label: bool) -> str:
                label_set = ", agent_label = NULL" if include_agent_label else ""
                async with self.acquire() as conn:
                    if expected_agent_uuid is not None and expected_dt is not None:
                        return await conn.execute(
                            f"""
                            UPDATE core.session_bindings
                            SET agent_uuid = $4,
                                public_agent_id = NULL,
                                display_agent_id = NULL,
                                api_key_hash = NULL,
                                spawn_reason = NULL,
                                bind_ip_ua = NULL,
                                trajectory_required = FALSE,
                                bound_at = now(),
                                expires_at = now() + make_interval(secs => $5){label_set}
                            WHERE session_key = $1
                              AND agent_uuid = $2
                              AND bound_at = $3
                            """,
                            session_key,
                            expected_agent_uuid,
                            expected_dt,
                            SESSION_UNBOUND_TOMBSTONE_UUID,
                            float(ttl_secs),
                        )
                    return await conn.execute(
                        f"""
                        INSERT INTO core.session_bindings (
                            session_key, agent_uuid, bound_at, expires_at
                        ) VALUES ($1, $2, now(), now() + make_interval(secs => $3))
                        ON CONFLICT (session_key) DO UPDATE SET
                            agent_uuid = EXCLUDED.agent_uuid,
                            public_agent_id = NULL,
                            display_agent_id = NULL,
                            api_key_hash = NULL,
                            spawn_reason = NULL,
                            bind_ip_ua = NULL,
                            trajectory_required = FALSE,
                            bound_at = now(),
                            expires_at = EXCLUDED.expires_at{label_set}
                        """,
                        session_key,
                        SESSION_UNBOUND_TOMBSTONE_UUID,
                        float(ttl_secs),
                    )

            has_label = getattr(self, "_has_session_binding_agent_label", None)
            if has_label is False:
                result = await _execute_tombstone(include_agent_label=False)
            else:
                try:
                    result = await _execute_tombstone(include_agent_label=True)
                    self._has_session_binding_agent_label = True
                except Exception as exc:
                    if _is_undefined_column_error(exc, "agent_label"):
                        self._has_session_binding_agent_label = False
                        _warn_missing_091_agent_label_once()
                        result = await _execute_tombstone(include_agent_label=False)
                    else:
                        raise
            deleted = ("UPDATE 1" in result) or ("INSERT 0 1" in result)
        else:
            async with self.acquire() as conn:
                if expected_agent_uuid is not None and expected_dt is not None:
                    result = await conn.execute(
                        """
                        DELETE FROM core.session_bindings
                        WHERE session_key = $1
                          AND agent_uuid = $2
                          AND bound_at = $3
                        """,
                        session_key,
                        expected_agent_uuid,
                        expected_dt,
                    )
                else:
                    result = await conn.execute(
                        "DELETE FROM core.session_bindings WHERE session_key = $1",
                        session_key,
                    )
            deleted = "DELETE 1" in result

        if deleted:
            try:
                from src.cache.session_cache import (
                    clear_observed_pg_binding,
                    get_observed_pg_binding,
                )
                if expected_agent_uuid is not None and expected_dt is not None:
                    if get_observed_pg_binding(session_key) == (
                        str(expected_agent_uuid),
                        expected_dt,
                    ):
                        clear_observed_pg_binding(session_key)
                else:
                    clear_observed_pg_binding(session_key)
            except Exception:
                pass
        return deleted

    async def refresh_session_binding_ttl(
        self,
        session_key: str,
        *,
        ttl_seconds: Optional[int] = None,
        expected_agent_uuid: Optional[str] = None,
    ) -> bool:
        """Slide expires_at forward on a live, non-permanent session binding.

        Permanent rows (expires_at IS NULL), expired rows (expires_at <= now()),
        and unbind tombstones are intentionally untouched. When
        ``expected_agent_uuid`` is provided, only refreshes if that exact agent
        still owns the binding (fencing deferred renewals against concurrent
        rebind or unbind). Returns True iff a row was updated.
        """
        if ttl_seconds is None:
            from config.governance_config import GovernanceConfig

            ttl_seconds = int(GovernanceConfig.SESSION_TTL_SECONDS)
        async with self.acquire() as conn:
            if expected_agent_uuid is not None:
                result = await conn.execute(
                    f"""
                    UPDATE core.session_bindings
                    SET expires_at = now() + ($2 * interval '1 second')
                    WHERE session_key = $1
                      AND agent_uuid = $3
                      AND agent_uuid <> '{SESSION_UNBOUND_TOMBSTONE_UUID}'
                      AND expires_at IS NOT NULL
                      AND expires_at > now()
                    """,
                    session_key,
                    int(ttl_seconds),
                    str(expected_agent_uuid),
                )
            else:
                result = await conn.execute(
                    f"""
                    UPDATE core.session_bindings
                    SET expires_at = now() + ($2 * interval '1 second')
                    WHERE session_key = $1
                      AND agent_uuid <> '{SESSION_UNBOUND_TOMBSTONE_UUID}'
                      AND expires_at IS NOT NULL
                      AND expires_at > now()
                    """,
                    session_key,
                    int(ttl_seconds),
                )
            return result == "UPDATE 1"

    # ------------------------------------------------------------------
    # Onboard pins (Redis-retirement Phase 1A) — durable recent_onboard:* mirror
    # ------------------------------------------------------------------

    async def set_onboard_pin_pg(
        self,
        fingerprint: str,
        agent_uuid: str,
        client_session_id: str,
        *,
        ttl_seconds: int = 1800,
        if_absent: bool = False,
    ) -> bool:
        """Write an onboard pin (fingerprint -> client_session_id) with a TTL.

        if_absent=True implements the NX-claim semantics (a subagent must not
        displace the driver's *live* pin), returning True only when this call
        actually claimed the slot. An EXPIRED pin is claimable — it matches Redis
        SET NX EX where the expired key is gone, so a new NX claim succeeds
        (Codex review #1: TTL/NX parity). if_absent=False upserts unconditionally
        and always returns True.
        """
        async with self.acquire() as conn:
            if if_absent:
                # Claim when the slot is empty OR the existing pin is expired;
                # a live pin (expires_at in the future) is left untouched (the
                # conditional UPDATE matches no row -> RETURNING is empty).
                row = await conn.fetchrow(
                    """
                    INSERT INTO core.onboard_pins (fingerprint, agent_uuid, client_session_id, expires_at)
                    VALUES ($1, $2, $3, now() + ($4 * interval '1 second'))
                    ON CONFLICT (fingerprint) DO UPDATE SET
                        agent_uuid        = EXCLUDED.agent_uuid,
                        client_session_id = EXCLUDED.client_session_id,
                        expires_at        = EXCLUDED.expires_at
                    WHERE core.onboard_pins.expires_at <= now()
                    RETURNING 1
                    """,
                    fingerprint, agent_uuid, client_session_id, ttl_seconds,
                )
                return row is not None
            await conn.execute(
                """
                INSERT INTO core.onboard_pins (fingerprint, agent_uuid, client_session_id, expires_at)
                VALUES ($1, $2, $3, now() + ($4 * interval '1 second'))
                ON CONFLICT (fingerprint) DO UPDATE SET
                    agent_uuid        = EXCLUDED.agent_uuid,
                    client_session_id = EXCLUDED.client_session_id,
                    expires_at        = EXCLUDED.expires_at
                """,
                fingerprint, agent_uuid, client_session_id, ttl_seconds,
            )
            return True

    async def set_onboard_pins_pg(
        self,
        fingerprints: list[str],
        agent_uuid: str,
        client_session_id: str,
        *,
        ttl_seconds: int = 1800,
        if_absent: bool = False,
    ) -> tuple[bool, set[str]]:
        """Atomically write multiple onboard pin aliases in one PG transaction.

        All candidate upserts execute inside a single ``conn.transaction()``
        over sorted fingerprints (deadlock-free) so any failure rolls back
        every alias together — preventing partial split-brain across connector
        aliases (mirrors Redis transactional pipeline semantics).

        Returns ``(wrote_any, nx_blocked_fps)``.
        """
        unique_fps = sorted({fp for fp in fingerprints if isinstance(fp, str) and fp})
        if not unique_fps:
            return False, set()

        async with self.acquire() as conn:
            async with conn.transaction():
                if if_absent:
                    rows = await conn.fetch(
                        """
                        INSERT INTO core.onboard_pins (fingerprint, agent_uuid, client_session_id, expires_at)
                        SELECT fp, $2, $3, now() + ($4 * interval '1 second')
                        FROM unnest($1::text[]) AS fp
                        ON CONFLICT (fingerprint) DO UPDATE SET
                            agent_uuid        = EXCLUDED.agent_uuid,
                            client_session_id = EXCLUDED.client_session_id,
                            expires_at        = EXCLUDED.expires_at
                        WHERE core.onboard_pins.expires_at <= now()
                        RETURNING fingerprint
                        """,
                        unique_fps,
                        agent_uuid,
                        client_session_id,
                        int(ttl_seconds),
                    )
                    claimed = {str(r["fingerprint"]) for r in (rows or [])}
                    return bool(claimed), set(unique_fps) - claimed

                await conn.execute(
                    """
                    INSERT INTO core.onboard_pins (fingerprint, agent_uuid, client_session_id, expires_at)
                    SELECT fp, $2, $3, now() + ($4 * interval '1 second')
                    FROM unnest($1::text[]) AS fp
                    ON CONFLICT (fingerprint) DO UPDATE SET
                        agent_uuid        = EXCLUDED.agent_uuid,
                        client_session_id = EXCLUDED.client_session_id,
                        expires_at        = EXCLUDED.expires_at
                    """,
                    unique_fps,
                    agent_uuid,
                    client_session_id,
                    int(ttl_seconds),
                )
                return True, set()

    async def lookup_onboard_pin_record_pg(
        self,
        fingerprint: str,
        *,
        refresh_ttl: bool = False,
        ttl_seconds: int = 1800,
    ) -> Optional[Dict[str, Any]]:
        """Return the full live onboard pin record for a fingerprint, or None.

        Returns ``{"agent_uuid", "client_session_id", "expires_at"}``. Expired
        pins are treated as absent. ``refresh_ttl`` extends the pin's TTL on a
        hit (mirrors the Redis expire-on-read behavior).
        """
        async with self.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT agent_uuid, client_session_id, expires_at
                FROM core.onboard_pins
                WHERE fingerprint = $1 AND expires_at > now()
                """,
                fingerprint,
            )
            if not row:
                return None
            expires_at = row["expires_at"]
            if refresh_ttl:
                refreshed = await conn.fetchrow(
                    """
                    UPDATE core.onboard_pins
                    SET expires_at = now() + ($2 * interval '1 second')
                    WHERE fingerprint = $1 AND expires_at > now()
                    RETURNING expires_at
                    """,
                    fingerprint,
                    int(ttl_seconds),
                )
                if refreshed:
                    expires_at = refreshed["expires_at"]
            return {
                "agent_uuid": row["agent_uuid"],
                "client_session_id": row["client_session_id"],
                "expires_at": expires_at,
            }

    async def lookup_onboard_pin_pg(
        self,
        fingerprint: str,
        *,
        refresh_ttl: bool = False,
        ttl_seconds: int = 1800,
    ) -> Optional[str]:
        """Return the pinned client_session_id for a fingerprint, or None.

        Expired pins are treated as absent. refresh_ttl extends the pin's TTL on
        a hit (mirrors the Redis expire-on-read behavior).
        """
        record = await self.lookup_onboard_pin_record_pg(
            fingerprint, refresh_ttl=refresh_ttl, ttl_seconds=ttl_seconds
        )
        return record["client_session_id"] if record else None

    # ------------------------------------------------------------------
    # Identity anchors (migration 091) — durable pre-mint recovery store
    # ------------------------------------------------------------------

    async def set_identity_anchor_pg(
        self,
        fingerprint: str,
        agent_uuid: str,
        session_key: str,
        *,
        client_session_id: Optional[str] = None,
        ttl_seconds: int = 14400,
    ) -> bool:
        """Upsert a durable fingerprint -> last resumed identity anchor."""
        try:
            async with self.acquire() as conn:
                await conn.execute(
                    """
                    INSERT INTO core.identity_anchors (
                        fingerprint, agent_uuid, session_key, client_session_id, expires_at, updated_at
                    ) VALUES ($1, $2, $3, $4, now() + ($5 * interval '1 second'), now())
                    ON CONFLICT (fingerprint) DO UPDATE SET
                        agent_uuid        = EXCLUDED.agent_uuid,
                        session_key       = EXCLUDED.session_key,
                        client_session_id = EXCLUDED.client_session_id,
                        expires_at        = EXCLUDED.expires_at,
                        updated_at        = now()
                    """,
                    fingerprint,
                    agent_uuid,
                    session_key,
                    client_session_id,
                    int(ttl_seconds),
                )
                return True
        except Exception as exc:
            if _is_undefined_table_error(exc, "identity_anchors"):
                _warn_missing_091_identity_anchors_once()
                return False
            raise

    async def lookup_identity_anchor_pg(
        self,
        fingerprint: str,
    ) -> Optional[Dict[str, Any]]:
        """Return the live identity anchor record for a fingerprint, or None."""
        try:
            async with self.acquire() as conn:
                row = await conn.fetchrow(
                    """
                    SELECT agent_uuid, session_key, client_session_id
                    FROM core.identity_anchors
                    WHERE fingerprint = $1 AND expires_at > now()
                    """,
                    fingerprint,
                )
                if not row:
                    return None
                return {
                    "agent_uuid": row["agent_uuid"],
                    "session_key": row["session_key"],
                    "client_session_id": row["client_session_id"],
                }
        except Exception as exc:
            if _is_undefined_table_error(exc, "identity_anchors"):
                _warn_missing_091_identity_anchors_once()
                return None
            raise
