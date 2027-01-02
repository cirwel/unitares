"""
PostgreSQL Backend

Async PostgreSQL backend using asyncpg.
Methods are organized into mixin modules under src/db/mixins/.
"""

from __future__ import annotations

import asyncio
import os
import time
from typing import Any, Dict, Optional

try:
    import asyncpg
except ImportError:
    asyncpg = None  # type: ignore

from .base import DatabaseBackend
from .executor_pool import ExecutorPool
from .mixins import (
    IdentityMixin,
    AgentMixin,
    SessionMixin,
    StateMixin,
    AuditMixin,
    CalibrationMixin,
    GraphMixin,
    ToolUsageMixin,
    KnowledgeGraphMixin,
    BaselineMixin,
    ThreadMixin,
    CheckpointMixin,
)
from src.logging_utils import get_logger

logger = get_logger(__name__)

# Bounded timeout for the recovery-path failed_pool.close() call. close()
# can hang indefinitely against a wedged executor loop (asyncpg released
# connections but DISCARD ALL responses unread, observed 2026-04-27 →
# "Pool.close() is taking over 60 seconds"). Must exceed
# ExecutorPool.CLOSE_TIMEOUT_SECONDS (10.0s) so ExecutorPool.close() can hit
# its own inner timeout and force-terminate raw sockets before this outer guard
# cancels it. Module-level so tests can patch.
POOL_CLOSE_TIMEOUT_SECONDS = 12.0

# Maximum consecutive 60s health-check intervals that may skip an active probe
# (or tolerate an acquire TimeoutError) solely because get_idle_size() == 0.
# After two consecutive 60s busy health-check intervals, the 3rd busy interval
# forces an active probe and destroys/recreates the pool if acquire still times
# out, preserving self-healing when all connections are leaked or wedged.
MAX_BUSY_POOL_CHECK_SKIPS = 2

# How long one connection attempt may run. Under heavy host load Postgres can
# stall for 20s before accepting a connection, then accept the next at once.
# An attempt cut short is wasted and has to start again, so callers wait their
# own shorter time and the attempt carries on without them.
CONNECT_ATTEMPT_TIMEOUT_SECONDS = 60.0

# How long a caller waits for a pool that is still being created.
POOL_WAIT_TIMEOUT_SECONDS = 5.0

# asyncpg's per-statement command timeout for the pool. It also bounds how long
# a statement still running when a tool times out can take to finish, which the
# timeout reply of a write reports as its settled_by time (error_helpers).
COMMAND_TIMEOUT_SECONDS = 30

# Postgres extensions the server needs. This tuple is the source of truth for
# "required": init() logs any that are missing, health_check() reports them as
# degraded, and tests/test_required_stack_docs.py holds the docs to it.
# Both ship in stock PostgreSQL contrib; pgvector is optional (for bge-m3/HNSW)
# and Apache AGE is retired.
#   pgcrypto - required contrib extension (optional historical bcrypt fallback in core.verify_api_key(); canonical API keys use built-in sha256())
#   pg_trgm  - created by schema.sql (trigram similarity for FTS)
REQUIRED_EXTENSIONS = ("pgcrypto", "pg_trgm")


def embedded_database() -> bool:
    """True when src/local_install.py started this server on its own database.

    That PostgreSQL uses no extensions. The launcher selects the postgres
    knowledge backend with pure-NumPy local embeddings.
    """
    return os.environ.get("UNITARES_EMBEDDED_DATABASE", "") == "1"


def required_extensions() -> tuple[str, ...]:
    return () if embedded_database() else REQUIRED_EXTENSIONS


def _hash_db_url(db_url: str) -> str:
    """Short non-reversible tag for the connection target. Hashes the full
    URL — including any embedded credentials — so the emitted payload never
    leaks the password/user/host that observers could replay."""
    import hashlib
    return hashlib.sha256(db_url.encode("utf-8")).hexdigest()[:12]


def _emit_bootstrap_coord_failure(
    db_url: str,
    error_class: str,
    *,
    timeout_s: float,
) -> None:
    """Wave 0 step 2B (RFC roadmap §86): emit
    `coordination_failure.asyncpg_connect_error.bootstrap` when `_create_pool`
    fails to bring up the asyncpg pool.

    Failure-safe by contract — a raising emit must NOT mask the original
    ConnectionError that the caller is about to raise. `emit_coordination_
    failure_sync` swallows its own errors, but we wrap defensively so a
    surprise ImportError or environment hiccup at this site can never
    swap the user-facing exception."""
    try:
        from uuid import uuid4

        from src.coordination_failure_emit import emit_coordination_failure_sync

        emit_coordination_failure_sync(
            service="governance_mcp",
            event_type="coordination_failure.asyncpg_connect_error.bootstrap",
            payload={
                "error_class": error_class,
                "db_url_hash": _hash_db_url(db_url),
                "timeout_s": timeout_s,
                "attempt": 1,
                "incident_id": str(uuid4()),
            },
            agent_id=None,
        )
    except Exception as exc:  # noqa: BLE001 — observability MUST NOT mask the real bug
        logger.warning(
            "[coord-events] bootstrap emit raised — original ConnectionError "
            "will still propagate: %r",
            exc,
        )


def _emit_runtime_coord_failure(
    *,
    error_class: str,
    pool_size: int,
    pool_max: int,
    pool_idle: int,
    timeout_s: float,
) -> None:
    """Wave 0 steps 2B + 2C-2 (RFC roadmap §86): emit a coordination_failure
    when an established pool fails to deliver a connection. Picks the
    event_type by the saturation discriminator (post-council reshape):

      pool_size == pool_max AND pool_idle == 0
        → `coordination_failure.executor_pool_exhaustion.acquire_timeout`
          (the pool is full and nothing's coming back — true saturation)

      otherwise
        → `coordination_failure.asyncpg_connect_error.runtime`
          (idle capacity exists OR pool can grow — the timeout is
          substrate-side, not saturation; reserves the asyncpg_connect_error
          family for substrate-unreachable semantics per architect F10)

    Same failure-safety contract as the bootstrap helper above."""
    saturated = pool_size == pool_max and pool_idle == 0
    event_type = (
        "coordination_failure.executor_pool_exhaustion.acquire_timeout"
        if saturated
        else "coordination_failure.asyncpg_connect_error.runtime"
    )
    try:
        from uuid import uuid4

        from src.coordination_failure_emit import emit_coordination_failure_sync
        from src.mcp_handlers.context import (
            get_context_agent_id,
            get_context_session_key,
        )

        emit_coordination_failure_sync(
            service="governance_mcp",
            event_type=event_type,
            payload={
                "error_class": error_class,
                "pool_size": pool_size,
                "pool_max": pool_max,
                "pool_idle": pool_idle,
                "timeout_s": timeout_s,
                "incident_id": str(uuid4()),
            },
            agent_id=get_context_agent_id(),
            session_id=get_context_session_key(),
        )
    except Exception as exc:  # noqa: BLE001 — observability MUST NOT mask the real bug
        logger.warning(
            "[coord-events] runtime emit raised — original ConnectionError "
            "will still propagate: %r",
            exc,
        )


def _pool_is_busy_no_idle(pool: Any) -> bool:
    """Return True when integer pool counters report zero idle connections.

    Size 0 counts: asyncpg drops idle connections after five minutes and opens
    new ones on demand, so an empty pool is not a broken one.
    """
    try:
        size = pool.get_size()
        idle = pool.get_idle_size()
    except Exception:
        return False
    return (
        isinstance(size, int)
        and not isinstance(size, bool)
        and isinstance(idle, int)
        and not isinstance(idle, bool)
        and size >= 0
        and idle == 0
    )


def _pool_must_connect(pool: Any) -> bool:
    """True when the next acquire has to open a connection, not wait for one."""
    if not _pool_is_busy_no_idle(pool):
        return False
    try:
        maximum = pool.get_max_size()
    except Exception:
        return False
    return isinstance(maximum, int) and pool.get_size() < maximum


def _consume_task_result(task: asyncio.Task) -> None:
    """Mark a background failure as seen; its waiters already reported it."""
    if not task.cancelled():
        task.exception()


class PostgresBackend(
    IdentityMixin,
    AgentMixin,
    SessionMixin,
    StateMixin,
    AuditMixin,
    CalibrationMixin,
    GraphMixin,
    ToolUsageMixin,
    KnowledgeGraphMixin,
    BaselineMixin,
    ThreadMixin,
    CheckpointMixin,
    DatabaseBackend,
):
    """
    PostgreSQL backend.

    Requires:
        pip install asyncpg

    Environment:
        DB_POSTGRES_URL=postgresql://user:pass@host:port/dbname
        DB_POSTGRES_MIN_CONN=2
        DB_POSTGRES_MAX_CONN=10
    """

    def __init__(self):
        if asyncpg is None:
            raise ImportError("asyncpg is required for PostgreSQL backend. pip install asyncpg")

        self._pool: Optional[asyncpg.Pool] = None
        self._db_url = os.environ.get("DB_POSTGRES_URL", "postgresql://postgres:postgres@localhost:5432/governance")
        # Increased default pool size to handle concurrent requests
        # Can be overridden with DB_POSTGRES_MIN_CONN and DB_POSTGRES_MAX_CONN
        self._min_conn = int(os.environ.get("DB_POSTGRES_MIN_CONN", "5"))
        self._max_conn = int(os.environ.get("DB_POSTGRES_MAX_CONN", "25"))
        self._age_graph = os.environ.get("DB_AGE_GRAPH", "governance_graph")
        self._init_lock = asyncio.Lock()
        self._last_pool_check = time.time()  # Avoid immediate health check on first request
        self._consecutive_busy_pool_checks: int = 0
        self._pool_check_in_progress: bool = False
        self._pool_creation: Optional[asyncio.Task] = None
        self._late_acquires: set[asyncio.Task] = set()
        # When connecting began to fail, or None; /health reports it.
        self.connect_failing_since: Optional[float] = None

    async def _ensure_pool(self, wait: Optional[float] = None) -> asyncpg.Pool:
        """
        Ensure connection pool is available, recreating if necessary.

        ``wait`` bounds how long this caller waits for a pool being created;
        the default is POOL_WAIT_TIMEOUT_SECONDS.

        This provides automatic recovery from:
        - Pool becoming None after close()
        - Connection timeouts
        - PostgreSQL restarts
        """
        import asyncio
        import time

        # Fast path: pool exists and is healthy
        pool = self._pool
        if pool is not None:
            # Skip the 60s probe interval when the wrapper already reports
            # closed (e.g. its executor loop exited on its own — #3393).
            # Strict `is True` avoids false positives on unconfigured MagicMocks
            # in unit tests while matching ExecutorPool._closed and asyncpg.
            destroy_message: Optional[str] = None
            if getattr(pool, "_closed", False) is True:
                destroy_message = (
                    f"Pool wrapper reported closed, destroying pool (backend={id(self)})"
                )
            else:
                # Periodic health check (every 60s). Guard with _pool_check_in_progress
                # so concurrent callers arriving at a 60s boundary do not launch
                # duplicate 5s acquire probes or bump _consecutive_busy_pool_checks
                # multiple times within a single interval.
                now = time.time()
                if (
                    now - self._last_pool_check > 60
                    and not getattr(self, "_pool_check_in_progress", False)
                ):
                    self._pool_check_in_progress = True
                    try:
                        busy_skips = getattr(self, "_consecutive_busy_pool_checks", 0)
                        if _pool_is_busy_no_idle(pool) and busy_skips < MAX_BUSY_POOL_CHECK_SKIPS:
                            # Every pooled connection is actively executing work —
                            # defer the active probe for up to two consecutive 60s
                            # busy health-check intervals before forcing a real
                            # acquire probe to detect genuinely wedged/leaked pools.
                            self._consecutive_busy_pool_checks = busy_skips + 1
                            self._last_pool_check = now
                        else:
                            if not _pool_is_busy_no_idle(pool):
                                self._consecutive_busy_pool_checks = 0
                            try:
                                async with pool.acquire(timeout=5) as conn:
                                    await conn.fetchval("SELECT 1")
                                self._consecutive_busy_pool_checks = 0
                                self._last_pool_check = now

                                # Check pool size and warn if getting full
                                pool_size = pool.get_size()
                                pool_max = pool.get_max_size()
                                if pool_size >= pool_max * 0.9:  # 90% full
                                    logger.warning(
                                        f"Connection pool nearly full: {pool_size}/{pool_max}. "
                                        f"Consider increasing DB_POSTGRES_MAX_CONN or checking for connection leaks."
                                    )
                            except asyncio.TimeoutError as e:
                                busy_skips = getattr(self, "_consecutive_busy_pool_checks", 0)
                                if _pool_is_busy_no_idle(pool) and busy_skips < MAX_BUSY_POOL_CHECK_SKIPS:
                                    self._consecutive_busy_pool_checks = busy_skips + 1
                                    self._last_pool_check = now
                                    logger.warning(
                                        f"Pool health check acquire timed out under load "
                                        f"(size={pool.get_size()}, idle=0, "
                                        f"skip={self._consecutive_busy_pool_checks}/{MAX_BUSY_POOL_CHECK_SKIPS}); "
                                        f"keeping active pool (backend={id(self)})"
                                    )
                                else:
                                    self._consecutive_busy_pool_checks = 0
                                    destroy_message = (
                                        f"Pool health check failed, destroying pool (backend={id(self)}): {e}"
                                    )
                            except Exception as e:
                                self._consecutive_busy_pool_checks = 0
                                destroy_message = (
                                    f"Pool health check failed, destroying pool (backend={id(self)}): {e}"
                                )
                    finally:
                        self._pool_check_in_progress = False

            if destroy_message is not None:
                # Health check failed (or wrapper already closed) — acquire lock,
                # re-check pool identity, then log+destroy. The log MUST be
                # inside the lock + after the identity re-check; otherwise N
                # concurrent failing tasks all log "destroying pool" before
                # queueing on the lock, but only one actually destroys. That
                # fan-in inflates the apparent destroy count by the concurrency
                # factor and makes the recovery path look deadlocked when it
                # isn't.
                async with self._init_lock:
                    # Only destroy if still the same pool (another task may have already replaced it)
                    if self._pool is not None and self._pool is pool:
                        logger.warning(destroy_message)
                        # Null-before-close: drop the reference *before*
                        # awaiting close() so concurrent acquires take
                        # the slow-path create branch instead of blocking
                        # on _init_lock for the close()'s lifetime.
                        # close() can hang indefinitely if the executor
                        # loop is wedged (asyncpg released connections
                        # but DISCARD ALL responses unread, observed
                        # 2026-04-27 → "Pool.close() is taking over 60
                        # seconds"). Without this, _init_lock is held
                        # forever and every subsequent acquire 5s-times
                        # out → cascading wedge.
                        self._pool = None
                        try:
                            await asyncio.wait_for(
                                pool.close(),
                                timeout=POOL_CLOSE_TIMEOUT_SECONDS,
                            )
                        except asyncio.TimeoutError:
                            logger.warning(
                                f"Pool close timed out after {POOL_CLOSE_TIMEOUT_SECONDS}s "
                                f"(backend={id(self)}); orphaning pool "
                                f"and proceeding to recreate. The "
                                f"executor loop is likely wedged; the "
                                f"daemon thread will die with the "
                                f"process."
                            )
                        except Exception as close_err:
                            logger.debug(
                                f"Pool close raised (non-fatal): "
                                f"{close_err}"
                            )

        if self._pool is not None:
            return self._pool

        # Slow path: one creation runs for all callers and outlives any of them,
        # so a caller that times out does not throw the attempt away.
        loop = asyncio.get_running_loop()
        creation = self._pool_creation
        if creation is None or creation.done() or creation.get_loop() is not loop:
            creation = loop.create_task(self._create_and_install_pool())
            creation.add_done_callback(_consume_task_result)
            self._pool_creation = creation
        if wait is None:
            wait = POOL_WAIT_TIMEOUT_SECONDS
        try:
            return await asyncio.wait_for(
                asyncio.shield(creation), timeout=wait
            )
        except asyncio.TimeoutError:
            self._note_connect_failure()
            raise ConnectionError(
                f"PostgreSQL is still connecting after {wait:g}s; "
                "the attempt continues in the background. Retry shortly."
            ) from None
        except asyncio.CancelledError:
            if creation.cancelled():
                raise ConnectionError("PostgreSQL connection attempt was stopped") from None
            raise
        except ConnectionError:
            self._note_connect_failure()
            raise

    async def _create_and_install_pool(self) -> Any:
        async with self._init_lock:
            if self._pool is None:
                self._pool = await self._create_pool()
                self._last_pool_check = time.time()
                self._consecutive_busy_pool_checks = 0
                self.connect_failing_since = None
                logger.info("PostgreSQL connection pool created")
            return self._pool

    def _note_connect_failure(self) -> None:
        if self.connect_failing_since is None:
            self.connect_failing_since = time.time()

    async def _acquire_from(self, pool: Any, timeout: float) -> Any:
        """Acquire within ``timeout`` without wasting a connection attempt.

        When a new connection is needed, the attempt runs in its own task. If
        the caller gives up first, the finished connection goes to the pool.
        """
        if not _pool_must_connect(pool):
            return await pool.acquire(timeout=timeout)

        async def _connect() -> Any:
            return await pool.acquire(timeout=CONNECT_ATTEMPT_TIMEOUT_SECONDS)

        attempt = asyncio.get_running_loop().create_task(_connect())
        try:
            return await asyncio.wait_for(asyncio.shield(attempt), timeout=timeout)
        except BaseException:
            late = asyncio.get_running_loop().create_task(
                self._return_late_connection(pool, attempt)
            )
            self._late_acquires.add(late)
            late.add_done_callback(self._late_acquires.discard)
            raise

    async def _return_late_connection(self, pool: Any, attempt: asyncio.Task) -> None:
        try:
            conn = await attempt
            await pool.release(conn)
            self.connect_failing_since = None
        except Exception as e:
            self._note_connect_failure()
            logger.debug("Late connection attempt failed: %s", type(e).__name__)

    async def _create_pool(self):
        """Create a new connection pool. Caller must hold _init_lock.

        Wraps the asyncpg pool in ExecutorPool so all DB operations route
        through a dedicated background thread+loop, isolating asyncpg from
        the MCP SDK's anyio task group. See src/db/executor_pool.py.
        """
        logger.info("Creating PostgreSQL connection pool...")
        try:
            def _create_factory():
                return asyncio.wait_for(
                    asyncpg.create_pool(
                        self._db_url,
                        # Open one connection to prove the database answers.
                        # The rest open on demand, so a slow host does not
                        # have to accept them all before any can be used.
                        min_size=min(1, self._min_conn),
                        max_size=self._max_conn,
                        command_timeout=COMMAND_TIMEOUT_SECONDS,
                        max_inactive_connection_lifetime=300,  # Close idle connections after 5 minutes
                        max_queries=50000,  # Recycle connections after 50k queries
                    ),
                    timeout=CONNECT_ATTEMPT_TIMEOUT_SECONDS,
                )
            return await ExecutorPool.create(_create_factory)
        except asyncio.TimeoutError:
            _emit_bootstrap_coord_failure(self._db_url, "TimeoutError", timeout_s=CONNECT_ATTEMPT_TIMEOUT_SECONDS)
            # URLs and driver exception chains can contain credentials, even
            # when the driver's top-level message appears harmless.
            raise ConnectionError(
                f"PostgreSQL connection timeout after {CONNECT_ATTEMPT_TIMEOUT_SECONDS:g}s. "
                "Check PostgreSQL availability and connection settings."
            ) from None
        except Exception as e:
            _emit_bootstrap_coord_failure(self._db_url, type(e).__name__, timeout_s=CONNECT_ATTEMPT_TIMEOUT_SECONDS)
            raise ConnectionError(
                f"Failed to connect to PostgreSQL ({type(e).__name__}). "
                "Check PostgreSQL availability and connection settings."
            ) from None

    def acquire(self, timeout: float = None):
        """
        Get a connection from the pool with automatic recovery.

        Usage:
            async with self.acquire() as conn:
                await conn.fetchval("SELECT 1")

        This wraps pool.acquire() and ensures the pool exists.
        """
        class _AcquireContext:
            def __init__(ctx_self, backend, timeout):
                ctx_self.backend = backend
                ctx_self.timeout = timeout
                ctx_self.conn = None
                ctx_self.acquired_pool = None  # Track which pool we acquired from

            async def __aenter__(ctx_self):
                pool = await ctx_self.backend._ensure_pool()
                ctx_self.acquired_pool = pool  # Store reference to THIS pool
                acquire_timeout = ctx_self.timeout or 10.0
                try:
                    # Use timeout to prevent hanging (default 10s)
                    ctx_self.conn = await ctx_self.backend._acquire_from(pool, acquire_timeout)
                    ctx_self.backend.connect_failing_since = None
                    return ctx_self.conn
                except asyncio.TimeoutError:
                    if _pool_must_connect(pool):
                        ctx_self.backend._note_connect_failure()
                    logger.error(f"Connection pool timeout after {acquire_timeout}s. Pool size: {pool.get_size()}, free: {pool.get_idle_size()}")
                    _emit_runtime_coord_failure(
                        error_class="TimeoutError",
                        pool_size=pool.get_size(),
                        pool_max=pool.get_max_size(),
                        pool_idle=pool.get_idle_size(),
                        timeout_s=acquire_timeout,
                    )
                    raise ConnectionError(
                        f"PostgreSQL connection pool exhausted. "
                        f"Current pool: {pool.get_size()}/{pool.get_max_size()}. "
                        f"Try increasing DB_POSTGRES_MAX_CONN or check for connection leaks."
                    )
                except BaseException as error:
                    if isinstance(error, Exception) and _pool_must_connect(pool):
                        # Refused outright, for one: the database is stopped.
                        ctx_self.backend._note_connect_failure()
                    # Cancellation (anyio task-group teardown) or any other
                    # exception after asyncpg has internally registered a
                    # connection but before we return it would leak that
                    # connection — the pool's checked-out set keeps a
                    # reference, PG sees it idle, the app sees free=0. Watcher
                    # fingerprint #3df34c78 flags this exact line range. Match
                    # the pattern used in _TransactionContext.__aenter__.
                    if ctx_self.conn is not None:
                        try:
                            await pool.release(ctx_self.conn)
                        except Exception:
                            pass
                        ctx_self.conn = None
                    ctx_self.acquired_pool = None
                    raise

            async def __aexit__(ctx_self, exc_type, exc_val, exc_tb):
                if ctx_self.conn is not None:
                    ctx_self.backend._discard_age_prepared_conn(ctx_self.conn)
                if ctx_self.conn and ctx_self.acquired_pool:
                    # Only release to the SAME pool we acquired from
                    # If pool was recreated, current_pool will differ from acquired_pool
                    current_pool = ctx_self.backend._pool
                    if current_pool is ctx_self.acquired_pool:
                        try:
                            await ctx_self.acquired_pool.release(ctx_self.conn)
                        except Exception as e:
                            logger.warning(f"Error releasing connection: {e}")
                    else:
                        # Pool was recreated - connection is orphaned, just close it
                        logger.debug("Pool was recreated during operation, closing orphan connection")
                        try:
                            await ctx_self.conn.close()
                        except Exception:
                            pass  # Connection may already be closed
                ctx_self.conn = None
                ctx_self.acquired_pool = None
                return False

        return _AcquireContext(self, timeout)

    def transaction(self, timeout: float = None):
        """
        Get a connection from the pool wrapped in an explicit transaction.

        Usage:
            async with self.transaction() as conn:
                await conn.execute("INSERT ...")
                await conn.execute("UPDATE ...")
                # auto-commits on exit, auto-rollbacks on exception

        This provides atomicity for multi-statement operations. The
        connection is acquired via acquire() (preserving pool orphan
        protection) and wrapped in asyncpg's conn.transaction().
        """
        class _TransactionContext:
            def __init__(ctx_self, backend, timeout):
                ctx_self.backend = backend
                ctx_self.timeout = timeout
                ctx_self._acquire_ctx = None
                ctx_self._txn = None
                ctx_self.conn = None

            async def __aenter__(ctx_self):
                ctx_self._acquire_ctx = ctx_self.backend.acquire(timeout=ctx_self.timeout)
                ctx_self.conn = await ctx_self._acquire_ctx.__aenter__()
                # Connection acquired. If anything below raises before we
                # return, __aexit__ will NOT run (async-CM protocol), so we
                # must release the inner acquire ourselves. The realistic
                # trigger is CancelledError when the executor wedges
                # mid-txn-start (same wedge class this branch is fixing) —
                # CancelledError is a BaseException in 3.8+, so catch
                # broadly.
                try:
                    ctx_self._txn = ctx_self.conn.transaction()
                    await ctx_self._txn.start()
                except BaseException:
                    inner = ctx_self._acquire_ctx
                    ctx_self._acquire_ctx = None
                    ctx_self.conn = None
                    ctx_self._txn = None
                    try:
                        await inner.__aexit__(None, None, None)
                    except Exception as release_err:
                        logger.warning(
                            f"Connection release after failed txn-start "
                            f"raised (non-fatal): {release_err}"
                        )
                    raise
                return ctx_self.conn

            async def __aexit__(ctx_self, exc_type, exc_val, exc_tb):
                try:
                    if exc_type is not None:
                        ctx_self.backend._discard_age_prepared_conn(ctx_self.conn)
                        await ctx_self._txn.rollback()
                    else:
                        await ctx_self._txn.commit()
                except BaseException as e:
                    ctx_self.backend._discard_age_prepared_conn(ctx_self.conn)
                    if isinstance(e, Exception):
                        logger.warning(f"Transaction cleanup error: {e}")
                    else:
                        raise
                finally:
                    # Release connection back to pool
                    await ctx_self._acquire_ctx.__aexit__(exc_type, exc_val, exc_tb)
                return False

        return _TransactionContext(self, timeout)

    async def init(self) -> None:
        """Initialize connection pool and verify schema."""
        already_existed = self._pool is not None
        # Delegate pool creation to _ensure_pool (handles locking, dedup).
        # Startup exits when this raises, so wait out the whole attempt; its
        # own timeout ends it first.
        await self._ensure_pool(wait=CONNECT_ATTEMPT_TIMEOUT_SECONDS + 5.0)

        # Skip schema verification if pool already existed (already verified)
        if already_existed:
            return

        # Verify schema exists
        async with self.acquire() as conn:
            # Check core schema
            result = await conn.fetchval(
                "SELECT EXISTS(SELECT 1 FROM information_schema.schemata WHERE schema_name = 'core')"
            )
            if not result:
                raise RuntimeError(
                    "PostgreSQL schema not initialized. Run db/postgres/schema.sql first."
                )

            missing = await self._missing_required_extensions(conn)
            if missing:
                logger.error(
                    f"PostgreSQL is missing required extension(s) {', '.join(missing)}; "
                    "the server runs degraded (health_check reports status=degraded). "
                    "See db/postgres/README.md."
                )

    async def _missing_required_extensions(self, conn) -> Optional[list]:
        """Return REQUIRED_EXTENSIONS absent from pg_extension, or None if the
        check itself failed (unknown is not the same as all-present)."""
        try:
            rows = await conn.fetch(
                "SELECT extname FROM pg_extension WHERE extname = ANY($1::text[])",
                list(required_extensions()),
            )
            installed = {r["extname"] for r in rows}
        except Exception as e:
            logger.warning(f"Could not read pg_extension: {e}")
            return None
        return [ext for ext in required_extensions() if ext not in installed]

    async def close(self) -> None:
        """Close connection pool.

        Same null-before-close discipline as the recovery path: drop the
        reference *before* awaiting close() so a wedged executor loop
        doesn't strand any concurrent caller observing self._pool. The
        ExecutorPool.close() is internally idempotent + bounded by
        CLOSE_TIMEOUT_SECONDS, so this caller doesn't need its own
        wait_for — but null-before-close still matters for callers that
        check self._pool directly (test code, shutdown coordinators).
        """
        if self._pool_creation is not None and not self._pool_creation.done():
            self._pool_creation.cancel()
        self._pool_creation = None
        if self._pool:
            failed_pool = self._pool
            self._pool = None
            try:
                await failed_pool.close()
            except Exception as e:
                logger.debug(f"Pool close raised during shutdown (non-fatal): {e}")

    async def health_check(self) -> Dict[str, Any]:
        """Return health/status information."""
        if not self._pool:
            return {"status": "error", "error": "Pool not initialized"}

        async with self.acquire() as conn:
            from .mixins.identity import IDENTITY_COUNT_SCALAR_SQL

            # Single query for schema version and counts (also proves connectivity)
            row = await conn.fetchrow(f"""
                SELECT
                    (SELECT MAX(version) FROM core.schema_migrations) AS schema_version,
                    {IDENTITY_COUNT_SCALAR_SQL} AS identity_count,
                    (SELECT COUNT(*) FROM core.sessions WHERE is_active = TRUE) AS active_session_count
            """)
            version = row["schema_version"]
            identity_count = row["identity_count"]
            session_count = row["active_session_count"]

            # Apache AGE is retired as a runtime backend; age_available=False
            # reports retired runtime capability (not whether a legacy `age`
            # extension still lingers in pg_extension) and avoids failing Cypher probes.
            age_available = False

            missing_extensions = await self._missing_required_extensions(conn)

            pgvector_table_available: Optional[bool] = None
            embeddings_table_available: Optional[bool] = None
            try:
                from src.embeddings import get_active_table_name

                embed_row = await conn.fetchrow(
                    """
                    SELECT
                        EXISTS (
                            SELECT 1 FROM pg_extension WHERE extname = 'vector'
                        ) AS has_vector_ext,
                        (
                            SELECT t.typname
                            FROM pg_attribute a
                            JOIN pg_type t ON t.oid = a.atttypid
                            WHERE a.attrelid = to_regclass($1)
                              AND a.attname = 'embedding'
                              AND NOT a.attisdropped
                            LIMIT 1
                        ) AS embedding_typname
                    """,
                    get_active_table_name(),
                )
                has_vector_ext = bool(embed_row and embed_row["has_vector_ext"])
                typname = embed_row["embedding_typname"] if embed_row else None
                pgvector_table_available = has_vector_ext and typname == "vector"
                embeddings_table_available = pgvector_table_available or (
                    typname in ("_float4", "_float8")
                )
            except Exception:
                pgvector_table_available = None
                embeddings_table_available = None

            return {
                # None (the check failed) is unverified, so it is not healthy.
                "status": "healthy" if missing_extensions == [] else "degraded",
                "missing_extensions": missing_extensions,
                "pgvector_table_available": pgvector_table_available,
                "embeddings_table_available": embeddings_table_available,
                "backend": "postgres",
                "db_url": self._db_url.split("@")[-1] if "@" in self._db_url else "***",  # Hide credentials
                "pool_size": self._pool.get_size(),
                "pool_idle": self._pool.get_idle_size(),
                "pool_free": self._pool.get_idle_size(),  # Alias for compatibility
                "pool_max": self._pool.get_max_size(),
                "schema_version": version,
                "identity_count": identity_count,
                "active_session_count": session_count,
                "age_available": age_available,
                "age_graph": self._age_graph if age_available else None,
            }
