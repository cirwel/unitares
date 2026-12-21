"""
ExecutorPool — wraps asyncpg.Pool so DB operations run on a dedicated
background thread with its own asyncio event loop.

Why: . The MCP SDK's anyio
task group conflicts with asyncpg/Redis cancellation semantics. Running
asyncpg coroutines on a separate event loop (in a separate thread) means
the anyio context never sees an asyncpg await — only a future from the
caller's loop, which anyio handles cleanly.

Caller surface is unchanged: handlers still write
    async with db.acquire() as conn:
        await conn.fetchval(...)
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import inspect
import logging
import threading
from typing import Any

logger = logging.getLogger(__name__)

# Bounded timeout for ExecutorPool.close(). If the executor loop is wedged
# (asyncpg released connections but DISCARD ALL responses unread, observed
# 2026-04-27), close() must still return so the postgres backend's recovery
# path can release _init_lock and proceed. Module-level so tests can patch.
CLOSE_TIMEOUT_SECONDS = 10.0
THREAD_JOIN_TIMEOUT_SECONDS = 2.0
LOOP_START_TIMEOUT_SECONDS = 5.0


def _emit_executor_loop_died(sub_type: str, *, error_class: str | None) -> None:
    """Failure-safe emit for `coordination_failure.executor_loop_died.<sub_type>`.

    Wave 0 follow-up to PR #369's reshape: the original §2.executor_loop
    scoping under `anyio_cancellation` was structurally wrong (no main
    coroutine to receive cancel; CPython #105836 prevents anyio teardown
    from propagating cancel across `run_coroutine_threadsafe`). The honest
    failure class for this loop is "the loop died" — premature `run_forever()`
    return or uncaught exception in `_run_loop` — a different family.

    `sub_type` is one of: "uncaught", "premature_return".

    Same failure-safety contract as the postgres_backend coord-failure
    helpers — wraps the inner emit in try/except so neither an ImportError
    nor an emit-side bug can mask the original exception (`raise` follows
    in `_run_loop` for the uncaught path)."""
    try:
        from uuid import uuid4

        from src.coordination_failure_emit import emit_coordination_failure_sync

        emit_coordination_failure_sync(
            service="governance_mcp",
            event_type=f"coordination_failure.executor_loop_died.{sub_type}",
            payload={
                "error_class": error_class,
                "incident_id": str(uuid4()),
            },
            agent_id=None,
        )
    except Exception as exc:  # noqa: BLE001 — observability MUST NOT mask the real bug
        logger.warning(
            "[coord-events] executor_loop_died emit raised — original "
            "exception (if any) will still propagate: %r",
            exc,
        )


async def _await_on_loop(
    target: Any,
    loop: asyncio.AbstractEventLoop,
    *,
    dispatch_lock: threading.RLock | threading.Lock | None = None,
    is_accepting: Any | None = None,
    inflight: set[tuple[concurrent.futures.Future[Any], Any]] | None = None,
) -> Any:
    """Schedule on `loop` (a different thread's loop) and await the result.

    Accepts either:
    - A **callable** returning a coroutine/awaitable — called *inside* the
      executor loop so any Futures it creates are loop-bound correctly.
      **Use this form for asyncpg ops** (asyncpg internals capture the
      running loop when creating Futures).
    - A coroutine — passed straight to ``run_coroutine_threadsafe``.
      Safe only for plain coroutines that don't internally create Futures
      bound to the calling loop.
    """
    if callable(target):
        async def _call_on_executor():
            result = target()
            if asyncio.iscoroutine(result) or hasattr(result, "__await__"):
                return await result
            return result
        coro = _call_on_executor()
    elif asyncio.iscoroutine(target):
        coro = target
    else:
        async def _wrap():
            return await target
        coro = _wrap()
    if dispatch_lock is not None:
        with dispatch_lock:
            accepting = True if is_accepting is None else bool(is_accepting())
            if not accepting or not loop.is_running():
                coro.close()
                raise ConnectionError("Database executor loop is not running")
            try:
                future = asyncio.run_coroutine_threadsafe(coro, loop)
            except RuntimeError:
                coro.close()
                raise ConnectionError("Database executor loop is not running") from None
            if inflight is not None:
                entry = (future, coro)
                inflight.add(entry)
        if inflight is not None:
            def _discard(
                _done: concurrent.futures.Future[Any],
                _entry: tuple[concurrent.futures.Future[Any], Any] = entry,
            ) -> None:
                with dispatch_lock:
                    inflight.discard(_entry)
            future.add_done_callback(_discard)
    else:
        if not loop.is_running():
            coro.close()
            raise ConnectionError("Database executor loop is not running")
        try:
            future = asyncio.run_coroutine_threadsafe(coro, loop)
        except RuntimeError:
            coro.close()
            raise ConnectionError("Database executor loop is not running") from None
    try:
        return await asyncio.wrap_future(future)
    except asyncio.CancelledError:
        # A forced close() cancels the work on the executor loop, and
        # wrap_future raises that here as CancelledError although nobody
        # cancelled this task. A background loop takes it for a shutdown and
        # exits for good, so report the lost operation instead. A shutdown, an
        # asyncio.timeout and an anyio scope all cancel the task itself.
        task = asyncio.current_task()
        if task is None or task.cancelling():
            raise
        raise ConnectionError(
            "Database operation cancelled: its connection pool was closed"
        ) from None


class _Transaction:
    """
    Wraps an asyncpg transaction so __aenter__/__aexit__ both round-trip
    to the executor loop. asyncpg connections are loop-bound — a transaction
    started on one loop and committed on another silently corrupts.
    """

    def __init__(
        self,
        raw_txn: Any,
        loop: asyncio.AbstractEventLoop,
        *,
        owner_conn: Any | None = None,
        dispatch_lock: threading.RLock | threading.Lock | None = None,
        is_accepting: Any | None = None,
        inflight: set[tuple[concurrent.futures.Future[Any], Any]] | None = None,
    ):
        self._raw = raw_txn
        self._loop = loop
        self._owner_conn = owner_conn
        self._dispatch_kwargs = {
            "dispatch_lock": dispatch_lock,
            "is_accepting": is_accepting,
            "inflight": inflight,
        }

    async def __aenter__(self) -> Any:
        return await _await_on_loop(
            lambda: self._raw.__aenter__(), self._loop, **self._dispatch_kwargs
        )

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> Any:
        if exc_type is not None and self._owner_conn is not None:
            self._owner_conn._txn_rollback_seq += 1
        try:
            return await _await_on_loop(
                lambda: self._raw.__aexit__(exc_type, exc_val, exc_tb),
                self._loop,
                **self._dispatch_kwargs,
            )
        except BaseException:
            if self._owner_conn is not None:
                self._owner_conn._txn_rollback_seq += 1
            raise

    async def start(self) -> Any:
        return await _await_on_loop(
            lambda: self._raw.start(), self._loop, **self._dispatch_kwargs
        )

    async def commit(self) -> Any:
        return await _await_on_loop(
            lambda: self._raw.commit(), self._loop, **self._dispatch_kwargs
        )

    async def rollback(self) -> Any:
        if self._owner_conn is not None:
            self._owner_conn._txn_rollback_seq += 1
        return await _await_on_loop(
            lambda: self._raw.rollback(), self._loop, **self._dispatch_kwargs
        )


class _Connection:
    """Wraps an asyncpg Connection, dispatching all calls to the executor loop."""

    def __init__(
        self,
        raw_conn: Any,
        loop: asyncio.AbstractEventLoop,
        *,
        dispatch_lock: threading.RLock | threading.Lock | None = None,
        is_accepting: Any | None = None,
        inflight: set[tuple[concurrent.futures.Future[Any], Any]] | None = None,
    ):
        self._raw = raw_conn
        self._loop = loop
        self._txn_rollback_seq: int = 0
        self._dispatch_kwargs = {
            "dispatch_lock": dispatch_lock,
            "is_accepting": is_accepting,
            "inflight": inflight,
        }

    async def fetchval(self, *args: Any, **kwargs: Any) -> Any:
        return await _await_on_loop(
            lambda: self._raw.fetchval(*args, **kwargs),
            self._loop,
            **self._dispatch_kwargs,
        )

    async def fetch(self, *args: Any, **kwargs: Any) -> Any:
        return await _await_on_loop(
            lambda: self._raw.fetch(*args, **kwargs),
            self._loop,
            **self._dispatch_kwargs,
        )

    async def fetchrow(self, *args: Any, **kwargs: Any) -> Any:
        return await _await_on_loop(
            lambda: self._raw.fetchrow(*args, **kwargs),
            self._loop,
            **self._dispatch_kwargs,
        )

    async def execute(self, *args: Any, **kwargs: Any) -> Any:
        return await _await_on_loop(
            lambda: self._raw.execute(*args, **kwargs),
            self._loop,
            **self._dispatch_kwargs,
        )

    async def executemany(self, *args: Any, **kwargs: Any) -> Any:
        return await _await_on_loop(
            lambda: self._raw.executemany(*args, **kwargs),
            self._loop,
            **self._dispatch_kwargs,
        )

    def transaction(self, *args: Any, **kwargs: Any) -> _Transaction:
        # transaction() is a sync method on asyncpg.Connection that returns
        # a Transaction object — the actual BEGIN/COMMIT happen in __aenter__/
        # __aexit__, both of which must round-trip to the executor loop.
        return _Transaction(
            self._raw.transaction(*args, **kwargs),
            self._loop,
            owner_conn=self,
            **self._dispatch_kwargs,
        )

    async def close(self) -> None:
        return await _await_on_loop(
            lambda: self._raw.close(), self._loop, **self._dispatch_kwargs
        )


class _AcquireContext:
    """
    Mirrors asyncpg's PoolAcquireContext: BOTH awaitable AND an async context
    manager. `async with pool.acquire(): ...` auto-releases. `await pool.acquire()`
    returns the connection directly — caller must `pool.release(conn)` later.
    """

    def __init__(
        self,
        raw_pool: Any,
        loop: asyncio.AbstractEventLoop,
        timeout: Any = None,
        *,
        dispatch_lock: threading.RLock | threading.Lock | None = None,
        is_accepting: Any | None = None,
        acquire_is_accepting: Any | None = None,
        inflight: set[tuple[concurrent.futures.Future[Any], Any]] | None = None,
    ):
        self._raw_pool = raw_pool
        self._loop = loop
        self._timeout = timeout
        self._dispatch_kwargs = {
            "dispatch_lock": dispatch_lock,
            "is_accepting": is_accepting,
            "inflight": inflight,
        }
        self._acquire_dispatch_kwargs = {
            "dispatch_lock": dispatch_lock,
            "is_accepting": acquire_is_accepting if acquire_is_accepting is not None else is_accepting,
            "inflight": inflight,
        }
        self._raw_acquire_ctx: Any = None
        self._raw_conn: Any = None

    def __await__(self):
        async def _direct_acquire():
            def _factory():
                kwargs = {} if self._timeout is None else {"timeout": self._timeout}
                return self._raw_pool.acquire(**kwargs)
            return await _await_on_loop(_factory, self._loop, **self._acquire_dispatch_kwargs)

        raw_conn = yield from _direct_acquire().__await__()
        return _Connection(raw_conn, self._loop, **self._dispatch_kwargs)

    async def __aenter__(self) -> _Connection:
        # The PoolAcquireContext is created on the executor loop AND its
        # __aenter__ is awaited there, so the connection comes back loop-bound
        # to the executor loop. Storing the ctx so __aexit__ can reuse it.
        def _enter_factory():
            kwargs = {} if self._timeout is None else {"timeout": self._timeout}
            self._raw_acquire_ctx = self._raw_pool.acquire(**kwargs)
            return self._raw_acquire_ctx.__aenter__()

        self._raw_conn = await _await_on_loop(
            _enter_factory, self._loop, **self._acquire_dispatch_kwargs
        )
        return _Connection(self._raw_conn, self._loop, **self._dispatch_kwargs)

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> Any:
        return await _await_on_loop(
            lambda: self._raw_acquire_ctx.__aexit__(exc_type, exc_val, exc_tb),
            self._loop,
            **self._dispatch_kwargs,
        )


class ExecutorPool:
    """
    Wraps an asyncpg.Pool. All DB operations route through a dedicated
    background thread that owns its own asyncio event loop.
    """

    def _ensure_dispatch_state(self) -> None:
        if not hasattr(self, "_dispatch_lock"):
            self._dispatch_lock = threading.RLock()
        closed = bool(getattr(self, "_closed_flag", False))
        if not hasattr(self, "_closing"):
            self._closing = closed
        if not hasattr(self, "_loop_accepting"):
            loop = getattr(self, "_loop", None)
            self._loop_accepting = bool(loop is not None and loop.is_running() and not closed)
        if not hasattr(self, "_inflight_futures"):
            self._inflight_futures: set[tuple[concurrent.futures.Future[Any], Any]] = set()

    def _dispatch_kwargs(self) -> dict[str, Any]:
        self._ensure_dispatch_state()
        return {
            "dispatch_lock": self._dispatch_lock,
            "is_accepting": lambda: self._loop_accepting,
            "inflight": self._inflight_futures,
        }

    def _acquire_dispatch_kwargs(self) -> dict[str, Any]:
        self._ensure_dispatch_state()
        return {
            "dispatch_lock": self._dispatch_lock,
            "is_accepting": lambda: self._loop_accepting and not self._closing,
            "inflight": self._inflight_futures,
        }

    def _init_loop_state(self) -> None:
        # Close coordination: lock serializes concurrent close() callers;
        # done event lets the second caller AWAIT the first's completion
        # rather than return prematurely while raw_pool.close() is still
        # in flight (council-found bug pre-shipping).
        self._close_lock = asyncio.Lock()
        self._close_done = asyncio.Event()
        self._closed_flag = False
        self._closing = False
        self._dispatch_lock = threading.RLock()
        self._loop_accepting = False
        self._inflight_futures: set[tuple[concurrent.futures.Future[Any], Any]] = set()
        self._startup_pool: Any = None
        self._loop = asyncio.new_event_loop()
        self._loop_ready = threading.Event()
        self._thread = threading.Thread(
            target=self._run_loop,
            name="ExecutorPool-loop",
            daemon=True,
        )

    def _abort_startup_sync(self) -> None:
        self._ensure_dispatch_state()
        self._closed_flag = True
        with self._dispatch_lock:
            self._closing = True
            self._loop_accepting = False
        self._close_done.set()
        try:
            self._loop.call_soon_threadsafe(self._loop.stop)
        except Exception:
            pass
        self._thread.join(timeout=THREAD_JOIN_TIMEOUT_SECONDS)
        if not self._thread.is_alive() and not self._loop.is_running():
            try:
                self._loop.close()
            except Exception:
                pass

    async def _abort_startup(self) -> None:
        self._ensure_dispatch_state()
        self._closed_flag = True
        with self._dispatch_lock:
            self._closing = True
            self._loop_accepting = False
        self._close_done.set()

        async def _cancel_and_stop() -> None:
            try:
                current = asyncio.current_task()
                pending = [
                    t
                    for t in asyncio.all_tasks()
                    if t is not current and not t.done()
                ]
                for task in pending:
                    if not task.cancelling():
                        task.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
                pool, self._startup_pool = self._startup_pool, None
                close_fn = getattr(pool, "close", None)
                if callable(close_fn):
                    try:
                        maybe_coro = close_fn()
                        if asyncio.iscoroutine(maybe_coro):
                            await maybe_coro
                    except Exception:
                        pass
            finally:
                self._loop.stop()

        scheduled_drain = False
        fut = None
        if self._loop.is_running():
            coro = _cancel_and_stop()
            try:
                fut = asyncio.run_coroutine_threadsafe(coro, self._loop)
                fut.add_done_callback(
                    lambda f: f.exception() if not f.cancelled() else None
                )
                scheduled_drain = True
            except Exception:
                coro.close()
        if not scheduled_drain:
            try:
                self._loop.call_soon_threadsafe(self._loop.stop)
            except Exception:
                pass
        join_timeout = (
            CLOSE_TIMEOUT_SECONDS if scheduled_drain else THREAD_JOIN_TIMEOUT_SECONDS
        )
        try:
            await asyncio.get_running_loop().run_in_executor(
                None, self._thread.join, join_timeout
            )
        except BaseException:
            pass
        if self._thread.is_alive():
            if fut is not None:
                fut.cancel()
            self._cancel_orphan_tasks_on_executor_loop()
            try:
                self._loop.call_soon_threadsafe(self._loop.stop)
            except Exception:
                pass
            try:
                await asyncio.get_running_loop().run_in_executor(
                    None, self._thread.join, THREAD_JOIN_TIMEOUT_SECONDS
                )
            except BaseException:
                pass
        if not self._thread.is_alive() and not self._loop.is_running():
            try:
                self._loop.close()
            except Exception:
                pass

    def __init__(self, raw_pool: Any):
        # Direct constructor: caller has already-created pool (mocks, tests).
        # Production code should use `await ExecutorPool.create(coro_factory)`
        # so the asyncpg pool is created on the executor loop — asyncpg
        # connections are loop-bound (architect's per-thread pinning).
        self._raw_pool = raw_pool
        self._init_loop_state()
        self._thread.start()
        if not self._loop_ready.wait(timeout=LOOP_START_TIMEOUT_SECONDS):
            self._abort_startup_sync()
            raise ConnectionError("Database executor loop failed to start")

    @classmethod
    async def create(cls, create_pool_factory: Any) -> "ExecutorPool":
        """Create the asyncpg pool ON the executor loop.

        ``create_pool_factory`` is a callable returning the awaitable from
        ``asyncpg.create_pool(...)`` — calling it inside the executor loop
        means the pool and all its connections are bound to that loop.
        """
        instance = cls.__new__(cls)
        instance._init_loop_state()
        instance._thread.start()
        if not instance._loop_ready.wait(timeout=LOOP_START_TIMEOUT_SECONDS):
            await instance._abort_startup()
            raise ConnectionError("Database executor loop failed to start")
        # Pass the factory (not the result) so it's called *inside* the
        # executor loop — asyncpg.create_pool's Futures must be loop-bound
        # to the executor loop.
        async def _create_and_record() -> Any:
            result = create_pool_factory()
            if asyncio.iscoroutine(result) or hasattr(result, "__await__"):
                result = await result
            instance._startup_pool = result
            return result

        try:
            instance._raw_pool = await _await_on_loop(
                _create_and_record,
                instance._loop,
                **instance._dispatch_kwargs(),
            )
            instance._startup_pool = None
        except BaseException:
            await instance._abort_startup()
            raise
        return instance

    def _run_loop(self) -> None:
        self._ensure_dispatch_state()
        asyncio.set_event_loop(self._loop)

        def _mark_ready() -> None:
            with self._dispatch_lock:
                if not self._closed_flag:
                    self._loop_accepting = True
            self._loop_ready.set()

        # Signal readiness from a callback executed by the loop, not before
        # run_forever() starts.  Callers may schedule work as soon as this
        # event is set, so setting it in the thread prologue leaves a race in
        # which loop.is_running() is still false.
        self._loop.call_soon(_mark_ready)
        try:
            self._loop.run_forever()
        except BaseException as exc:
            # Uncaught exception in the executor loop thread. Daemon threads
            # die silently when the parent process exits, so without this
            # emit a structural failure here would only surface as missing
            # behavior elsewhere. Re-raise so the thread dies visibly.
            _emit_executor_loop_died("uncaught", error_class=type(exc).__name__)
            raise
        else:
            # `run_forever()` returned normally. If the operator initiated
            # shutdown via `close()`, `_closed_flag` is True and this is
            # expected teardown. Otherwise the loop exited unexpectedly —
            # that's a structural bug worth flagging.
            if not self._closed_flag:
                _emit_executor_loop_died("premature_return", error_class=None)
        finally:
            with self._dispatch_lock:
                self._closing = True
                self._loop_accepting = False
                pending_entries = list(self._inflight_futures)
                self._inflight_futures.clear()
            for fut, coro in pending_entries:
                if not fut.done():
                    try:
                        fut.set_exception(
                            ConnectionError("Database executor loop stopped")
                        )
                    except concurrent.futures.InvalidStateError:
                        pass
                if inspect.iscoroutine(coro) and inspect.getcoroutinestate(coro) == inspect.CORO_CREATED:
                    try:
                        coro.close()
                    except Exception:
                        pass
            if self._closed_flag and not self._loop.is_running():
                if isinstance(self._loop, asyncio.AbstractEventLoop):
                    try:
                        for task in asyncio.all_tasks(self._loop):
                            if not task.done():
                                task.cancel()
                    except Exception:
                        pass
                try:
                    self._loop.close()
                except Exception:
                    pass

    def acquire(self, timeout: Any = None) -> _AcquireContext:
        return _AcquireContext(
            self._raw_pool,
            self._loop,
            timeout=timeout,
            **self._dispatch_kwargs(),
            acquire_is_accepting=self._acquire_dispatch_kwargs()["is_accepting"],
        )

    async def release(self, conn: _Connection) -> Any:
        # Pair to `await pool.acquire()`. Forwards to raw pool with the
        # underlying asyncpg connection (postgres_backend.py:206).
        return await _await_on_loop(
            lambda: self._raw_pool.release(conn._raw),
            self._loop,
            **self._dispatch_kwargs(),
        )

    @property
    def _closed(self) -> Any:
        # DialecticDB._pool_is_alive reads this to decide whether its cached
        # pool reference is still usable. The wrapper stops dispatching as
        # soon as close() begins or the executor loop exits, while asyncpg
        # sets its own `_closed` only when its close() finishes. A close that
        # times out (the backend then orphans this pool and creates another)
        # never reaches that point, so the raw flag alone would call a pool
        # that refuses every operation alive.
        if getattr(self, "_closed_flag", False) or getattr(self, "_closing", False):
            return True
        return self._raw_pool._closed

    def get_size(self) -> Any:
        return self._raw_pool.get_size()

    def get_idle_size(self) -> Any:
        return self._raw_pool.get_idle_size()

    def get_max_size(self) -> Any:
        return self._raw_pool.get_max_size()

    async def close(self) -> None:
        # Concurrent close() callers must serialize, not race the
        # check-then-set on _closed_flag. Recovery path is gated by
        # postgres_backend._init_lock, but daemon-shutdown can call
        # close() concurrently with recovery — that's the race the
        # lock guards against. Second caller awaits the done-event so
        # they see a fully-closed pool, not a half-closed one (council).
        self._ensure_dispatch_state()
        async with self._close_lock:
            if self._closed_flag:
                # Already closed (or close in progress and done). Wait
                # for completion before returning so caller sees a
                # consistent state.
                await self._close_done.wait()
                return
            self._closed_flag = True
            with self._dispatch_lock:
                self._closing = True

        # Teardown order matters (architect): close the raw pool ON
        # the executor loop (asyncpg connections are loop-bound),
        # THEN stop the loop, THEN join the thread.
        #
        # Only new acquires are refused while raw_pool.close() waits for
        # checked-out connections to commit/release; _loop_accepting stays
        # True until shutdown stops the loop below.
        #
        # Bounded wait: if the executor loop is wedged (asyncpg
        # released connections but PG-side responses unread —
        # observed 2026-04-27), _await_on_loop hangs. wait_for
        # guarantees the caller (postgres_backend recovery path
        # holding _init_lock) returns within CLOSE_TIMEOUT_SECONDS.
        # If the loop never drains we cancel the orphaned task on
        # the executor loop (CPython #105836: wait_for cancellation
        # does NOT propagate across run_coroutine_threadsafe), then
        # force-stop and abandon. Daemon thread dies with process.
        _to_reraise: BaseException | None = None
        _clean_close = False
        try:
            await asyncio.wait_for(
                _await_on_loop(
                    lambda: self._raw_pool.close(),
                    self._loop,
                    **self._dispatch_kwargs(),
                ),
                timeout=CLOSE_TIMEOUT_SECONDS,
            )
            _clean_close = True
        except asyncio.TimeoutError:
            logger.warning(
                "ExecutorPool.close() timed out — executor loop "
                "wedged or connections busy; terminating raw pool and cancelling orphan tasks."
            )
            self._cancel_orphan_tasks_on_executor_loop()
            self._terminate_raw_pool_on_executor_loop()
        except BaseException as e:
            # BaseException (CancelledError, KeyboardInterrupt,
            # GeneratorExit, Exception subclasses) must NOT bypass
            # teardown — the loop thread would keep running and checked-out
            # connections would retain session-scoped advisory locks. Log,
            # terminate raw sockets, capture, and fall through to finally.
            logger.warning(
                f"ExecutorPool.close() interrupted: "
                f"{type(e).__name__}: {e}"
            )
            self._cancel_orphan_tasks_on_executor_loop()
            self._terminate_raw_pool_on_executor_loop()
            _to_reraise = e
        finally:
            if not _clean_close:
                # Defensive guard if exited try without setting _clean_close.
                pass
            with self._dispatch_lock:
                self._loop_accepting = False
            try:
                self._loop.call_soon_threadsafe(self._loop.stop)
            except Exception:
                pass
            # Set the done event BEFORE the thread-join await. If this task is
            # cancelled at that await, _close_done.set() would be skipped, and
            # any concurrent close() caller blocked on _close_done.wait() would
            # hold _close_lock forever — reintroducing the same "hold forever"
            # failure mode this whole change was meant to fix.
            self._close_done.set()
            try:
                await asyncio.get_event_loop().run_in_executor(
                    None, self._thread.join, THREAD_JOIN_TIMEOUT_SECONDS,
                )
            except BaseException:
                # CancelledError is a BaseException since 3.8; catch widely
                # so the thread-join best-effort doesn't strand callers.
                pass

        if _to_reraise is not None:
            raise _to_reraise

    def _cancel_orphan_tasks_on_executor_loop(self) -> None:
        """Cancel any pending tasks on the executor loop without awaiting.

        Called when wait_for(close()) timed out — wait_for cancels its
        own outer awaitable but the run_coroutine_threadsafe-scheduled
        coroutine on the executor loop keeps running (CPython #105836).
        Without this, raw_pool.close() runs to completion (or hangs
        forever) on a thread whose Python-side caller already moved on,
        producing "Task was destroyed but it is pending" warnings on
        eventual GC and tying up the executor thread.

        Best-effort: posts cancel() calls; doesn't await them. The
        finally block's loop.stop() will exit the loop after the
        cancellations land or after the next iteration.
        """
        def _cancel_all():
            for task in asyncio.all_tasks(self._loop):
                task.cancel()
        try:
            self._loop.call_soon_threadsafe(_cancel_all)
        except Exception:
            pass

    def _terminate_raw_pool_on_executor_loop(self) -> None:
        """Forcibly close all raw asyncpg pool connections before stopping the loop.

        When ``_raw_pool.close()`` times out or is cancelled, checked-out
        connections would otherwise remain open at the OS socket layer until GC,
        leaving PostgreSQL backends alive and holding session-scoped
        ``pg_advisory_lock`` locks indefinitely. Scheduling ``terminate()`` on
        ``self._loop`` before ``self._loop.stop()`` aborts every transport in
        FIFO order on the loop that owns them.
        """
        terminate = getattr(self._raw_pool, "terminate", None)
        if not callable(terminate):
            return

        def _do_terminate():
            try:
                terminate()
            except Exception:
                pass

        try:
            if self._loop.is_running():
                self._loop.call_soon_threadsafe(_do_terminate)
            else:
                _do_terminate()
        except Exception:
            _do_terminate()
