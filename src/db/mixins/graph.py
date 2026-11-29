"""Graph (AGE) operations mixin for PostgresBackend."""

from __future__ import annotations

import json
import re
import secrets
from typing import Any, Dict, List, Optional
from weakref import WeakKeyDictionary

from src.logging_utils import get_logger

logger = get_logger(__name__)


class GraphMixin:
    """Apache AGE graph query operations."""

    # Set True once the configured AGE graph is confirmed to exist, so the
    # steady-state read path can skip the per-query ag_catalog.ag_graph
    # existence round-trip. Reset by the stale-graph repair path so existence
    # is re-validated after a drop/recreate.
    _graph_exists_confirmed: bool = False
    _is_superuser_cached: Optional[bool] = None

    @staticmethod
    def _conn_rollback_seq(conn: Any) -> Optional[int]:
        """Return integer rollback sequence for instrumented connections, else None.

        Only instrumented wrappers (such as ``ExecutorPool._Connection``) expose
        an integer ``_txn_rollback_seq`` that increments on savepoint/transaction
        rollback. Uninstrumented raw ``asyncpg.Connection`` instances return
        ``None`` so AGE ``SET search_path`` is never cached across raw savepoints
        whose rollback could otherwise abort an outer transaction.
        """
        d = getattr(conn, "__dict__", None)
        if isinstance(d, dict):
            seq = d.get("_txn_rollback_seq")
        else:
            seq = getattr(conn, "_txn_rollback_seq", None)
        if isinstance(seq, int) and not isinstance(seq, bool):
            return seq
        return None

    def _is_age_conn_prepared(self, conn: Any) -> bool:
        cur_seq = self._conn_rollback_seq(conn)
        if cur_seq is None:
            return False
        prepared = getattr(self, "_age_prepared_conns", None)
        if prepared is None:
            return False
        try:
            seq = prepared.get(conn)
        except TypeError:
            return False
        if seq is None:
            return False
        return seq == cur_seq

    def _mark_age_conn_prepared(self, conn: Any) -> None:
        cur_seq = self._conn_rollback_seq(conn)
        if cur_seq is None:
            return
        prepared = getattr(self, "_age_prepared_conns", None)
        if prepared is None:
            prepared = WeakKeyDictionary()
            self._age_prepared_conns = prepared
        try:
            prepared[conn] = cur_seq
        except TypeError:
            pass

    def _discard_age_prepared_conn(self, conn: Any = None) -> None:
        prepared = getattr(self, "_age_prepared_conns", None)
        if prepared is None:
            return
        if conn is None:
            prepared.clear()
            return
        try:
            prepared.pop(conn, None)
        except TypeError:
            pass

    async def graph_available(self) -> bool:
        """Check if AGE graph queries are available."""
        async with self.acquire() as conn:
            try:
                await self._prepare_age_connection(conn)
                await self._ensure_age_graph_exists(conn)
                await self._probe_age_graph(conn)
                return True
            except Exception:
                return False

    async def graph_status(self) -> str:
        """Classify graph availability as ``available``, ``absent`` or ``error``.

        ``graph_available()`` folds every failure into False. A caller that
        reports to a reader has to keep two of those apart: a database without
        the AGE extension has no graph by deployment (``absent``), while a
        probe that raised on a database that has the extension, transient or
        not, is a failure the reader should see as one (``error``) rather than
        as a missing backend. An extension check that itself fails is
        ``error`` too: unknown is not absent.
        """
        async with self.acquire() as conn:
            try:
                installed = await conn.fetchval(
                    "SELECT EXISTS(SELECT 1 FROM pg_extension WHERE extname = 'age')"
                )
            except Exception as exc:
                logger.warning(f"AGE extension check failed: {exc}")
                return "error"
            if not installed:
                return "absent"
            try:
                await self._prepare_age_connection(conn)
                await self._ensure_age_graph_exists(conn)
                await self._probe_age_graph(conn)
            except Exception as exc:
                logger.warning(f"AGE graph probe failed: {exc}")
                return "error"
            return "available"

    async def _prepare_age_connection(self, conn) -> None:
        """Load AGE and configure the required search path on a connection."""
        # A native administrator can preload AGE for this role/database. LOAD
        # still requires superuser even when the library is already loaded;
        # avoid it here so the application role need not be a cluster admin.
        # session_preload_libraries itself is a privileged setting to read.
        # Non-superusers rely on administrator preload; the ensuing graph
        # operation/probe establishes readiness, rather than assuming it here.
        if self._is_superuser_cached is None:
            unprivileged = await conn.fetchval("SELECT current_setting('is_superuser') = 'off'")
            self._is_superuser_cached = unprivileged is not True
        if self._is_superuser_cached:
            await conn.execute("LOAD 'age'")
        await conn.execute("SET search_path = ag_catalog, core, audit, public")

    async def _ensure_age_graph_exists(self, conn, *, external_conn: bool = False) -> None:
        """Ensure the configured AGE graph exists, creating it when absent.

        Short-circuits once existence is confirmed (steady state). When
        ``external_conn`` is True the connection belongs to a caller-owned
        transaction (e.g. the dual-write in add_discovery): creating the graph
        here would issue DDL — an implicit COMMIT — mid-transaction and break
        the caller's atomicity. So we never create on a borrowed transaction
        connection; we surface a clear error and let the caller run graph setup
        outside the transaction.
        """
        if self._graph_exists_confirmed:
            return
        graph_exists = await conn.fetchval(
            "SELECT EXISTS(SELECT 1 FROM ag_catalog.ag_graph WHERE name = $1)",
            self._age_graph,
        )
        if graph_exists:
            self._graph_exists_confirmed = True
            return
        if external_conn:
            raise RuntimeError(
                f"AGE graph '{self._age_graph}' is missing and cannot be created on a "
                "caller-owned transaction connection (DDL would break the transaction). "
                "Run graph setup outside the transaction."
            )
        logger.warning(f"AGE graph '{self._age_graph}' missing, creating it")
        await conn.execute("SELECT * FROM ag_catalog.create_graph($1)", self._age_graph)
        self._graph_exists_confirmed = True

    _RECONCILE_AGE_GRAPH_OID_SQL = """
        WITH old_graph AS (
            SELECT g.graphid AS old_id, n.oid AS new_id
            FROM ag_catalog.ag_graph AS g
            JOIN pg_namespace AS n ON n.nspname = g.name
            WHERE g.name = $1
              AND g.graphid <> n.oid
              AND EXISTS (
                  SELECT 1
                  FROM pg_class AS c
                  WHERE c.relnamespace = n.oid
                    AND c.relname = '_ag_label_vertex'
              )
        ), updated_graph AS (
            UPDATE ag_catalog.ag_graph AS g
            SET graphid = old_graph.new_id,
                namespace = old_graph.new_id::regnamespace
            FROM old_graph
            WHERE g.name = $1
            RETURNING g.graphid
        ), updated_labels AS (
            UPDATE ag_catalog.ag_label AS l
            SET graph = old_graph.new_id
            FROM old_graph
            WHERE l.graph = old_graph.old_id
            RETURNING 1
        )
        SELECT EXISTS(SELECT 1 FROM updated_graph)
    """

    async def _probe_age_graph(self, conn, *, _allow_repair: bool = True) -> None:
        """Verify the configured AGE graph can execute a trivial Cypher query.

        A probe may reconcile catalog OIDs in place, but it never recreates the
        graph: availability checks run on nearly every knowledge-graph read.
        """
        try:
            await conn.fetch(
                f"SELECT * FROM cypher('{self._age_graph}', $$ RETURN 1 $$) as (result agtype)"
            )
        except Exception as exc:
            if _allow_repair and self._is_stale_age_graph_error(exc):
                repaired = await self._repair_stale_age_graph(conn, exc, allow_recreate=False)
                if repaired:
                    await self._prepare_age_connection(conn)
                    await self._ensure_age_graph_exists(conn)
                    await self._probe_age_graph(conn, _allow_repair=False)
                    return
            raise

    async def _reconcile_age_graph_oid(self, conn) -> bool:
        """Reconcile ag_catalog OIDs in-place when a restored graph schema has a new OID."""
        reconciled = await conn.fetchval(
            self._RECONCILE_AGE_GRAPH_OID_SQL,
            self._age_graph,
        )
        return reconciled is True

    async def _age_graph_schema_exists(self, conn) -> bool:
        """Report whether the graph's PostgreSQL schema, which holds its data, exists."""
        exists = await conn.fetchval(
            "SELECT EXISTS(SELECT 1 FROM pg_namespace WHERE nspname = $1)",
            self._age_graph,
        )
        return exists is True

    async def _reconcile_existing_age_graph(self, conn) -> bool:
        """Make an existing graph schema usable in place, without ever dropping it.

        Returns False, leaving the data untouched, when the catalog cannot be
        updated or the graph still fails its probe. A False from the reconcile
        itself only means the OIDs already agree, which is what a concurrent
        repair leaves behind, so the probe decides the outcome.
        """
        try:
            reconciled = await self._reconcile_age_graph_oid(conn)
        except Exception as exc:
            logger.warning(
                f"In-place AGE OID reconciliation failed for '{self._age_graph}': {exc}; "
                "leaving the graph untouched. This repair needs UPDATE on "
                "ag_catalog.ag_graph and ag_catalog.ag_label."
            )
            return False
        try:
            await self._probe_age_graph(conn, _allow_repair=False)
        except Exception as exc:
            logger.warning(
                f"AGE graph '{self._age_graph}' still fails its probe after reconciliation "
                f"({exc}); leaving the graph untouched"
            )
            return False
        if reconciled:
            logger.info(f"Reconciled stale AGE catalog OID for '{self._age_graph}' in-place")
        self._graph_exists_confirmed = True
        return True

    @staticmethod
    def _is_stale_age_graph_error(error: Exception) -> bool:
        """Detect AGE catalog drift where the named graph points at a dead OID."""
        message = str(error).lower()
        return "graph with oid" in message and "does not exist" in message

    @staticmethod
    def _is_column_arity_error(error: Exception) -> bool:
        """Detect a RETURN-arity vs output-column mismatch.

        graph_query declares a single ``result agtype`` output column, so a
        multi-column ``RETURN a, b`` is rejected by AGE/PostgreSQL. Surfaced as
        a clear, actionable error rather than a silently-swallowed empty result.
        """
        message = str(error).lower()
        return "column definition list" in message and (
            "do not match" in message
            or "does not match" in message
            or "same number" in message
        )

    @staticmethod
    def _decode_agtype_value(result: Any) -> Any:
        """Decode one ``agtype`` output-column value (text form) into Python.

        AGE annotates typed values with a ``::vertex``/``::edge``/``::path``
        suffix AFTER the object/array they annotate — INCLUDING inside a map or
        list, e.g. ``{"node": {...}::vertex, "depth": 0}``. We strip those
        suffixes wherever they follow a ``}``/``]`` (the lookbehind avoids
        touching identical text inside a quoted string value), plus a trailing
        scalar ``::agtype``, so the whole value parses as JSON. Non-string
        inputs (already-decoded dict/list/scalars) pass through unchanged.
        """
        if not isinstance(result, str):
            return result
        clean = re.sub(r"(?<=[}\]])::(?:vertex|edge|path)\b", "", result)
        if clean.endswith("::agtype"):
            clean = clean[: -len("::agtype")]
        try:
            return json.loads(clean)
        except json.JSONDecodeError:
            return result

    @staticmethod
    def _cypher_sql(graph: str, cypher: str) -> str:
        """Wrap Cypher text in a ``cypher()`` call under an unguessable dollar-quote tag.

        PostgreSQL ends a dollar-quoted literal at the first matching delimiter,
        whatever Cypher quoting surrounds it. With a bare ``$$`` wrapper, any
        interpolated value containing ``$$`` (shell ``$$``, SQL docs) closes the
        literal early and the rest of the value is lexed as SQL. A random tag
        that is checked absent from the text cannot be closed from inside it.
        """
        while True:
            delimiter = f"$cypher_{secrets.token_hex(8)}$"
            if delimiter not in cypher:
                break
        return (
            f"SELECT * FROM cypher('{graph}', {delimiter} {cypher} {delimiter}) "
            "as (result agtype)"
        )

    def _interpolate_params(self, cypher: str, params: Optional[Dict[str, Any]]) -> str:
        """Substitute ``${key}`` placeholders with sanitized values in ONE pass.

        AGE has no native parameterization, so values are sanitized and
        interpolated. A single combined-pattern pass (rather than re-scanning
        the string per key) ensures a sanitized value that itself contains a
        ``${otherkey}`` sequence — e.g. discovery text describing template
        syntax — can never be re-interpolated on a later key's pass.
        """
        if not params:
            return cypher
        sanitized = {k: self._sanitize_cypher_param(v) for k, v in params.items()}
        pattern = re.compile(
            r"\$\{(" + "|".join(re.escape(k) for k in sanitized) + r")\}"
        )
        return pattern.sub(lambda m: sanitized[m.group(1)], cypher)

    async def _repair_stale_age_graph(
        self, conn, error: Exception, *, allow_recreate: bool = True
    ) -> bool:
        """
        Repair a stale AGE catalog entry by reconciling catalog OIDs or recreating the graph.

        When a pg_dump restore recreates the graph schema with a new pg_namespace OID while
        copying the source cluster's literal graphid into ag_catalog.ag_graph and
        ag_catalog.ag_label, in-place OID reconciliation preserves all restored vertices
        and edges.

        drop_graph + create_graph runs only on positive evidence that the graph's schema
        is gone, and only when ``allow_recreate`` is true. While the schema exists it may
        hold the only copy of the data, so every failure there returns False and the
        caller surfaces the original error.

        Uses a fresh non-transactional connection because catalog repair and
        drop_graph/create_graph cannot safely run inside an aborted caller transaction.
        """
        if not self._is_stale_age_graph_error(error):
            return False

        logger.warning(
            f"Repairing stale AGE graph '{self._age_graph}' after error: {error}"
        )
        self._is_superuser_cached = None
        async with self.acquire() as fresh_conn:
            await self._prepare_age_connection(fresh_conn)
            if await self._age_graph_schema_exists(fresh_conn):
                return await self._reconcile_existing_age_graph(fresh_conn)
            if not allow_recreate:
                return False

            await fresh_conn.execute("SELECT * FROM ag_catalog.drop_graph($1, true)", self._age_graph)
            await fresh_conn.execute("SELECT * FROM ag_catalog.create_graph($1)", self._age_graph)
        # OID changed; force the next query to re-validate existence.
        self._graph_exists_confirmed = False
        self._discard_age_prepared_conn()
        return True

    async def graph_query(
        self,
        cypher: str,
        params: Optional[Dict[str, Any]] = None,
        conn=None,
    ) -> List[Dict[str, Any]]:
        """
        Execute a Cypher query against the AGE graph.

        Parameters are validated and safely interpolated since AGE doesn't support
        parameterized Cypher queries ($1, $2 style).

        Convention: a query must have a SINGLE return expression so it maps to
        the one ``result agtype`` output column. For multiple values, project a
        map literal: ``RETURN {a: expr1, b: expr2}`` (decoded to one dict per
        row). A bare multi-column ``RETURN a, b`` raises an AGE column-arity
        error.

        Args:
            cypher: Cypher query with ${param} placeholders
            params: Parameter dict for interpolation
            conn: Optional existing connection (for use within transactions).
                  When provided, reuses this connection instead of acquiring from pool.
        """
        return await self._execute_graph_query(cypher, params, conn)

    async def _execute_graph_query(
        self,
        cypher: str,
        params: Optional[Dict[str, Any]],
        conn=None,
    ) -> List[Dict[str, Any]]:
        """Internal graph query execution, supports both pooled and passed connections.

        A passed-in ``conn`` is a caller-owned transaction connection: it is
        flagged ``external_conn=True`` so the AGE-graph existence/repair paths
        never run DDL on it (which would break the caller's transaction).
        """
        if conn is not None:
            return await self._run_cypher_on_conn(conn, cypher, params, external_conn=True)

        async with self.acquire() as pooled_conn:
            return await self._run_cypher_on_conn(pooled_conn, cypher, params, external_conn=False)

    @staticmethod
    def _is_unprepared_age_error(error: Exception) -> bool:
        """Detect missing AGE search_path/LOAD state (e.g. after subtransaction rollback)."""
        message = str(error).lower()
        return ("cypher" in message or "agtype" in message) and "does not exist" in message

    async def _run_cypher_on_conn(
        self,
        conn,
        cypher: str,
        params: Optional[Dict[str, Any]],
        *,
        _allow_repair: bool = True,
        _allow_reprepare: bool = True,
        external_conn: bool = False,
    ) -> List[Dict[str, Any]]:
        """Execute a Cypher query on a specific connection."""
        was_prepared = self._is_age_conn_prepared(conn)
        try:
            # Skip redundant LOAD + SET round-trips when this exact connection
            # has already been prepared during the current checkout/transaction.
            # Pooled connections are discarded from _age_prepared_conns on release
            # and on transaction/savepoint rollback.
            if not was_prepared:
                await self._prepare_age_connection(conn)
                self._mark_age_conn_prepared(conn)
            await self._ensure_age_graph_exists(conn, external_conn=external_conn)

            safe_cypher = self._interpolate_params(cypher, params)

            rows = await conn.fetch(self._cypher_sql(self._age_graph, safe_cypher))

            return [self._decode_agtype_value(row["result"]) for row in rows]

        except Exception as e:
            self._discard_age_prepared_conn(conn)
            if was_prepared and _allow_reprepare and self._is_unprepared_age_error(e):
                try:
                    return await self._run_cypher_on_conn(
                        conn,
                        cypher,
                        params,
                        _allow_repair=_allow_repair,
                        _allow_reprepare=False,
                        external_conn=external_conn,
                    )
                except Exception:
                    raise e
            if self._is_column_arity_error(e):
                # Do NOT log the query text — a caller-built cypher can carry
                # inline sensitive literals (clear-text-logging). The message is
                # self-explanatory and the re-raise preserves the traceback.
                logger.error(
                    "Cypher query failed (column arity): graph_query supports a "
                    "single return expression — use a map literal "
                    "RETURN {a: expr1, b: expr2} for multiple values."
                )
                raise
            # Never attempt DDL-based repair on a caller-owned transaction
            # connection: drop/create_graph plus a retry on an already-aborted
            # transaction corrupts the caller's atomicity (dual-write loss).
            if _allow_repair and not external_conn and self._is_stale_age_graph_error(e):
                repaired = await self._repair_stale_age_graph(conn, e)
                if repaired:
                    return await self._run_cypher_on_conn(
                        conn,
                        cypher,
                        params,
                        _allow_repair=False,
                        external_conn=external_conn,
                    )
            logger.error(f"Cypher query failed: {e}")
            raise
        except BaseException:
            self._discard_age_prepared_conn(conn)
            raise

    # Maximum character length for a single string parameter. Keep this above
    # the KG handler's largest persisted details value (MAX_DETAILS_LEN, 64 KiB
    # plus its explicit truncation marker, on store; MAX_UPDATED_DETAILS_LEN,
    # 96 KiB with resolution notes appended, on update) while retaining a
    # bounded interpolation surface for callers that construct arbitrary
    # Cypher parameters.
    _MAX_PARAM_LENGTH = 128 * 1024
    # Maximum recursion depth for nested list/dict params
    _MAX_PARAM_DEPTH = 8

    def _sanitize_cypher_param(self, value: Any, _depth: int = 0) -> str:
        """
        Sanitize a parameter value for safe inclusion in a Cypher query.

        AGE doesn't support parameterized queries, so we must validate values.
        Enforces length limits, rejects null bytes, and escapes all dangerous chars.
        """
        if _depth > self._MAX_PARAM_DEPTH:
            raise ValueError(f"Cypher param nesting too deep (>{self._MAX_PARAM_DEPTH})")

        if value is None:
            return "NULL"
        elif isinstance(value, bool):
            return "true" if value else "false"
        elif isinstance(value, (int, float)):
            import math as _math
            if isinstance(value, float) and (_math.isnan(value) or _math.isinf(value)):
                raise ValueError(f"Cypher param cannot be NaN or Inf: {value}")
            return str(value)
        elif isinstance(value, str):
            if '\x00' in value:
                raise ValueError("Cypher param contains null byte")
            if len(value) > self._MAX_PARAM_LENGTH:
                raise ValueError(
                    f"Cypher param too long ({len(value)} > {self._MAX_PARAM_LENGTH})"
                )
            escaped = (
                value
                .replace("\\", "\\\\")
                .replace("\n", "\\n")
                .replace("\r", "\\r")
                .replace("\t", "\\t")
                .replace("'", "\\'")
                .replace('"', '\\"')
            )
            return f"'{escaped}'"
        elif isinstance(value, list):
            sanitized_elements = [
                self._sanitize_cypher_param(item, _depth + 1) for item in value
            ]
            return f"[{', '.join(sanitized_elements)}]"
        elif isinstance(value, dict):
            json_str = json.dumps(value)
            if len(json_str) > self._MAX_PARAM_LENGTH:
                raise ValueError(
                    f"Cypher dict param too long ({len(json_str)} > {self._MAX_PARAM_LENGTH})"
                )
            escaped = json_str.replace("\\", "\\\\").replace("'", "\\'")
            return f"'{escaped}'"
        else:
            raise ValueError(f"Unsupported Cypher param type: {type(value)}")
