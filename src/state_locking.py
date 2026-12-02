"""
State Locking Manager for Multi-Process Coordination

Ensures only one process can modify agent state at a time using file-based locking.
Prevents race conditions and state corruption in multi-process MCP environments.

Features:
- Removal of lock files no process holds (held-ness is the only staleness test)
- Exponential backoff retry
- Async support for non-blocking lock acquisition in async contexts
"""

import asyncio
import fcntl
import os
import time
import json
from pathlib import Path
from contextlib import contextmanager, asynccontextmanager
from typing import Optional
from weakref import WeakValueDictionary


# Per-(event_loop_id, agent_id) in-process lock table so concurrent coroutines
# contending on the same agent serialize in memory before checking out a DB pool
# connection to poll pg_try_advisory_lock. Entries drop automatically via GC once
# the last holder/waiter releases its stack reference.
_INPROC_ADVISORY_LOCKS: WeakValueDictionary[tuple[int, str], asyncio.Lock] = WeakValueDictionary()


def _get_inproc_advisory_lock(agent_id: str) -> asyncio.Lock:
    loop_id = id(asyncio.get_running_loop())
    key = (loop_id, agent_id)
    lock = _INPROC_ADVISORY_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _INPROC_ADVISORY_LOCKS[key] = lock
    return lock


# Fixed namespace for agent-state advisory locks. Using the TWO-argument
# advisory-lock form (key1=namespace, key2=hashtext(agent_id)) keeps these locks
# in a Postgres lock space that is disjoint from the SINGLE-argument form used by
# scripts/dev/lease_plane_deprecate.py — two-arg and one-arg advisory locks never
# collide even on equal key values. Value is a positive int4 ('AGNT').
_AGENT_LOCK_NAMESPACE = 0x41474E54


class LockTimeoutError(TimeoutError):
    """The agent lock could not be acquired in time.

    Distinct from a TimeoutError raised by the work done while holding the
    lock (a slow query, a Redis wait): callers catch this to report lock
    contention without mislabelling a timeout from inside the locked body.
    Subclasses TimeoutError so existing ``except TimeoutError`` still works.
    """


def is_process_alive(pid: int) -> bool:
    """Check if a process with given PID is still running"""
    try:
        os.kill(pid, 0)  # Signal 0 doesn't kill, just checks if process exists
        return True
    except (OSError, ProcessLookupError):
        return False


# Module-level so the test suite can redirect it (tests/conftest.py); the
# env var does the same for subprocess-spawned servers.
DEFAULT_LOCK_DIR = Path(os.environ.get("UNITARES_LOCK_DIR") or Path(__file__).parent.parent / "data" / "locks")


def lock_backend() -> str:
    """Select the agent-lock backend: Postgres advisory locks or fcntl file locks.

    ``UNITARES_AGENT_LOCK_BACKEND=advisory`` (the default) uses a session-scoped
    Postgres advisory lock; any other value uses fcntl lock files under
    DEFAULT_LOCK_DIR. Returns "advisory" or "fcntl"; the dispatcher and the
    admin report both read it here so they cannot disagree.
    """
    raw = os.environ.get("UNITARES_AGENT_LOCK_BACKEND", "advisory").strip().lower()
    return "advisory" if raw == "advisory" else "fcntl"


def holds_current_inode(fd: int, lock_file: Path) -> bool:
    """True if ``fd`` is the file currently at ``lock_file``'s path.

    flock locks an inode, not a path. If a cleaner unlinks the path between
    our open() and our flock(), we end up holding a lock on an orphaned inode
    while a newcomer creates and locks a fresh file at the same path, so both
    believe they hold the lock. Acquirers call this after flock() succeeds and
    reopen on a mismatch.
    """
    try:
        held = os.fstat(fd)
        current = os.stat(lock_file)
    except FileNotFoundError:
        return False
    return (held.st_dev, held.st_ino) == (current.st_dev, current.st_ino)


def remove_lock_file_if_free(lock_file: Path, min_age_seconds: float = 0.0) -> tuple[bool, str]:
    """Remove ``lock_file`` only if no process holds it. Returns (removed, reason).

    flock locks are released by the kernel when the holder's descriptors close,
    including when the holder dies, so "can we take LOCK_EX without blocking"
    is the whole staleness test. The recorded pid and timestamp are debugging
    info and never justify removing a held lock: that is how a second writer
    gets admitted. A lock held by a live but stuck process stays held until
    that process exits.

    The unlink happens while we still hold the probe lock, on the inode we
    probed, so no acquirer can own that inode when it disappears; one that
    opened it earlier fails holds_current_inode() and reopens. A free lock
    file blocks nobody, so removing one is housekeeping, not recovery.
    ``min_age_seconds`` only narrows removal (skip files touched recently).
    """
    try:
        # Read-only is enough: flock needs no write access, and whether the
        # unlink is allowed depends on the directory, not the file. Never create.
        fd = os.open(str(lock_file), os.O_RDONLY)
    except FileNotFoundError:
        return False, "lock file doesn't exist"
    except OSError as exc:
        return False, f"cannot open lock file: {exc}"
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False, "held by a live process"
        if not holds_current_inode(fd, lock_file):
            return False, "replaced while probing"
        age = time.time() - os.fstat(fd).st_mtime
        if age < min_age_seconds:
            return False, f"free, but touched {age:.0f}s ago (< {min_age_seconds:.0f}s)"
        lock_file.unlink(missing_ok=True)
        return True, "not held by any process"
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(fd)


class StateLockManager:
    """Ensures only one process can modify agent state at a time"""
    
    def __init__(
        self, 
        lock_dir: Optional[Path] = None, 
        auto_cleanup_stale: bool = True, 
        stale_threshold: float = 60.0
    ) -> None:
        if lock_dir is None:
            # Use project data directory for locks
            lock_dir = DEFAULT_LOCK_DIR
        self.lock_dir = lock_dir
        self._ensure_lock_dir()
        self.auto_cleanup_stale = auto_cleanup_stale
        # Retained for API compatibility; no longer decides removal (a lock is
        # stale only when no process holds it; see remove_lock_file_if_free).
        self.stale_threshold = stale_threshold

    def _ensure_lock_dir(self) -> None:
        """Ensure the lock directory exists.

        Called at construction AND at the start of every acquisition. The lock
        directory is gitignored and can be removed out from under a long-running
        process (deploy cleanup, ``git clean -fdx``, manual ``rm``). When that
        happens, a manager that only created the directory in ``__init__`` keeps
        a stale path and every subsequent ``os.open(lock_file, O_CREAT)`` raises
        ENOENT — which surfaced as fleet-wide check-in failures until the server
        was restarted. Re-creating here makes acquisition self-healing without a
        restart; ``exist_ok=True`` keeps it a cheap stat in the common case.
        """
        self.lock_dir.mkdir(parents=True, exist_ok=True)

    def _check_and_clean_stale_lock(self, lock_file: Path) -> bool:
        """Remove ``lock_file`` if no process holds it. Returns True if removed.

        Held-ness is the only test; see remove_lock_file_if_free for why the
        recorded pid and timestamp are not consulted.
        """
        removed, _reason = remove_lock_file_if_free(lock_file)
        return removed

    @contextmanager
    def acquire_agent_lock(self, agent_id: str, timeout: float = 5.0, max_retries: int = 3):
        """
        Acquire exclusive lock for agent state updates with automatic recovery.
        
        Args:
            agent_id: Agent identifier
            timeout: Timeout per retry attempt in seconds
            max_retries: Maximum number of retry attempts with cleanup
        """
        # Re-create the lock dir if it was removed since construction.
        self._ensure_lock_dir()
        lock_file = self.lock_dir / f"{agent_id}.lock"
        lock_fd = None

        # Automatic stale lock cleanup before attempting acquisition
        if self.auto_cleanup_stale:
            try:
                self._check_and_clean_stale_lock(lock_file)
            except Exception:
                # Non-critical, continue with lock acquisition
                pass
        
        # Retry loop with exponential backoff and automatic cleanup
        last_error = None
        lock_fd = None  # Initialize outside loop to ensure cleanup on final failure
        
        try:
            for attempt in range(max_retries):
                start_time = time.time()
                lock_fd = None

                # Create lock file if doesn't exist
                lock_fd = os.open(str(lock_file), os.O_CREAT | os.O_RDWR)

                # Try to acquire lock with timeout
                while time.time() - start_time < timeout:
                    if lock_fd is None:
                        # Reopen after an orphaned-inode miss (below). Outside
                        # the try, so a failed open surfaces instead of being
                        # read as contention; re-create the dir in case it went.
                        self._ensure_lock_dir()
                        lock_fd = os.open(str(lock_file), os.O_CREAT | os.O_RDWR)
                    try:
                        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except OSError:
                        # Lock is held by another process, wait and retry
                        time.sleep(0.1)
                        continue
                    if not holds_current_inode(lock_fd, lock_file):
                        # A cleaner unlinked the path after our open();
                        # this lock guards nothing. Reopen and try again.
                        fcntl.flock(lock_fd, fcntl.LOCK_UN)
                        os.close(lock_fd)
                        lock_fd = None
                        continue
                    # Write PID and timestamp to lock file for debugging
                    lock_info = {
                        "pid": os.getpid(),
                        "timestamp": time.time(),
                        "agent_id": agent_id
                    }
                    os.ftruncate(lock_fd, 0)  # Clear file
                    os.write(lock_fd, json.dumps(lock_info).encode())
                    os.fsync(lock_fd)  # Ensure written to disk
                    
                    # Lock acquired - yield control. The body runs outside the
                    # contention handler above, so an OSError it raises (e.g.
                    # TimeoutError, ConnectionError) reaches the caller instead
                    # of being read as contention and re-acquiring the lock.
                    try:
                        yield  # Lock acquired, allow operation
                    finally:
                        # Always release lock when exiting context
                        try:
                            fcntl.flock(lock_fd, fcntl.LOCK_UN)
                        except (IOError, OSError):
                            pass
                        try:
                            os.close(lock_fd)
                        except (OSError, ValueError):
                            # File descriptor already closed or invalid
                            pass
                        lock_fd = None  # Mark as closed
                    return  # Success, exit retry loop
                
                # Timeout reached - close file descriptor before retry
                if lock_fd:
                    try:
                        fcntl.flock(lock_fd, fcntl.LOCK_UN)
                    except (IOError, OSError):
                        pass
                    try:
                        os.close(lock_fd)
                    except (OSError, ValueError):
                        # File descriptor already closed or invalid
                        pass
                    lock_fd = None
                
                # Before retrying, check if lock is stale and clean it
                if attempt < max_retries - 1:  # Don't clean on last attempt
                    if self.auto_cleanup_stale:
                        try:
                            cleaned = self._check_and_clean_stale_lock(lock_file)
                            if cleaned:
                                # Wait a bit before retrying after cleanup
                                time.sleep(0.2)
                        except Exception:
                            pass
                    
                    # Exponential backoff: wait longer on each retry
                    wait_time = 0.2 * (2 ** attempt)
                    time.sleep(wait_time)

        except Exception as e:
            # Close file descriptor on error (only if not already closed)
            if lock_fd is not None:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                except (IOError, OSError):
                    pass
                try:
                    os.close(lock_fd)
                except (OSError, ValueError):
                    # File descriptor already closed or invalid - this is OK
                    pass
                lock_fd = None

            last_error = e
        finally:
            # Ensure lock_fd is closed even if we exit the loop early
            if lock_fd is not None:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                except (IOError, OSError):
                    pass
                try:
                    os.close(lock_fd)
                except (IOError, OSError):
                    pass
        
        # All retries exhausted - raise appropriate error
        if last_error:
            raise last_error
        else:
            raise LockTimeoutError(
                f"Lock timeout for agent '{agent_id}' after {max_retries} attempts. "
                f"Another live process holds this agent's lock; it is released when that process finishes or exits. Wait and retry."
            )
    
    @asynccontextmanager
    async def acquire_agent_lock_async(self, agent_id: str, timeout: float = 5.0, max_retries: int = 3):
        """
        Async exclusive lock for agent state updates.

        Backend is selectable via ``UNITARES_AGENT_LOCK_BACKEND`` so the deploy is
        instantly reversible without a code change:

        - ``advisory`` (default): a PostgreSQL session-scoped advisory lock
          (``pg_try_advisory_lock(hashtext(agent_id))``). No file-lock spin-wait,
          so the ~15s ``fcntl`` ``LOCK_NB`` + ``sleep(0.1)`` ceiling that dominated
          the ``process_agent_update`` p99 tail disappears. Different agents never
          contend (distinct keys); the connection is held only across the critical
          section and the lock auto-releases if the connection drops. This path is
          the RFC (A.2) disconfirmer: if it collapses p99 < 2.0s, the tail was the
          file lock, not the substrate.
        - ``fcntl``: the file-based lock, kept as a supported fallback. Only
          ``flock()`` counts as contention, acquirers re-check after locking
          that they hold the file at the path, and a timeout raises
          LockTimeoutError.

        Args:
            agent_id: Agent identifier
            timeout: Timeout per retry attempt in seconds
            max_retries: Maximum number of retry attempts with cleanup
        """
        if lock_backend() == "advisory":
            async with self._acquire_agent_lock_async_advisory(
                agent_id, timeout=timeout, max_retries=max_retries
            ):
                yield
        else:
            async with self._acquire_agent_lock_async_fcntl(
                agent_id, timeout=timeout, max_retries=max_retries
            ):
                yield

    @asynccontextmanager
    async def _acquire_agent_lock_async_advisory(
        self, agent_id: str, timeout: float = 5.0, max_retries: int = 3
    ):
        """PostgreSQL advisory-lock implementation of the async agent lock.

        The advisory lock is session-scoped, so it MUST be released on the same
        connection that acquired it — hence the connection is held open across the
        ``yield``. Per-agent contention is rare (each agent hashes to a distinct
        key), so in the common path ``pg_try_advisory_lock`` succeeds on the first
        poll and the connection is held only for the duration of the critical
        section, the same window the file lock covered.
        """
        import asyncio
        from src.db import get_db

        # Mirror the fcntl ceiling (timeout per attempt × attempts) as a single
        # total budget so the worst-case wait is unchanged, minus the spin tax.
        total_budget = float(timeout) * max(1, int(max_retries))
        poll_interval = 0.05
        deadline = time.monotonic() + total_budget

        # Two-argument advisory form (namespace, hashtext(agent_id)) — disjoint
        # lock space from the single-arg form used elsewhere (lease_plane_deprecate).
        acquire_sql = f"SELECT pg_try_advisory_lock({_AGENT_LOCK_NAMESPACE}, hashtext($1))"
        release_sql = f"SELECT pg_advisory_unlock({_AGENT_LOCK_NAMESPACE}, hashtext($1))"

        # Coalesce same-process contenders per agent_id before checking out a
        # pooled DB connection so N concurrent coroutines for one agent hold 1
        # connection rather than N connections spinning on pg_try_advisory_lock.
        inproc_lock = _get_inproc_advisory_lock(agent_id)
        remaining = max(0.0, deadline - time.monotonic())
        try:
            await asyncio.wait_for(inproc_lock.acquire(), timeout=remaining)
        except asyncio.TimeoutError:
            raise LockTimeoutError(
                f"Lock timeout for agent '{agent_id}' after {total_budget:.1f}s (advisory backend). "
                f"Another process may be updating this agent."
            ) from None

        try:
            db = get_db()
            async with db.acquire() as conn:
                acquired = False
                acquire_in_flight = False
                body_completed = False
                try:
                    while True:
                        acquire_in_flight = True
                        acquired = bool(await conn.fetchval(acquire_sql, agent_id))
                        acquire_in_flight = False
                        if acquired or time.monotonic() >= deadline:
                            break
                        await asyncio.sleep(poll_interval)

                    if not acquired:
                        # A lock timeout means a live holder on any backend, so the
                        # caller never sweeps lock files in response (see
                        # update_workflow_service, which catches only LockTimeoutError).
                        raise LockTimeoutError(
                            f"Lock timeout for agent '{agent_id}' after {total_budget:.1f}s (advisory backend). "
                            f"Another process may be updating this agent."
                        )

                    yield
                    body_completed = True
                finally:
                    if acquired or acquire_in_flight:
                        # Shield the unlock from anyio cancellation: if the handler is
                        # cancelled (e.g. client disconnect) during fetchval or yield,
                        # shield() lets the release SQL complete on the executor loop
                        # before returning the connection to the pool.
                        try:
                            await asyncio.shield(conn.fetchval(release_sql, agent_id))
                        except Exception:
                            # Never let an unlock failure mask the real in-context error.
                            pass
                        except asyncio.CancelledError:
                            if body_completed:
                                raise
        finally:
            inproc_lock.release()

    @asynccontextmanager
    async def _acquire_agent_lock_async_fcntl(self, agent_id: str, timeout: float = 5.0, max_retries: int = 3):
        """
        Legacy file-based async lock - uses asyncio.sleep() instead of time.sleep()
        to avoid blocking the event loop.

        Use this in async handlers (like MCP handlers) to prevent blocking.

        Args:
            agent_id: Agent identifier
            timeout: Timeout per retry attempt in seconds
            max_retries: Maximum number of retry attempts with cleanup
        """
        # Re-create the lock dir if it was removed since construction.
        self._ensure_lock_dir()
        lock_file = self.lock_dir / f"{agent_id}.lock"
        lock_fd = None

        # Automatic stale lock cleanup before attempting acquisition
        # Run in executor to avoid blocking event loop (file I/O operations)
        if self.auto_cleanup_stale:
            try:
                loop = asyncio.get_running_loop()
                await loop.run_in_executor(None, self._check_and_clean_stale_lock, lock_file)
            except Exception:
                # Non-critical, continue with lock acquisition
                pass
        
        # Retry loop with exponential backoff and automatic cleanup
        last_error = None
        lock_fd = None
        
        try:
            for attempt in range(max_retries):
                start_time = time.time()
                lock_fd = None

                # Create lock file if doesn't exist
                lock_fd = os.open(str(lock_file), os.O_CREAT | os.O_RDWR)

                # Try to acquire lock with timeout
                while time.time() - start_time < timeout:
                    if lock_fd is None:
                        # Reopen after an orphaned-inode miss (below). Outside
                        # the try, so a failed open surfaces instead of being
                        # read as contention; re-create the dir in case it went.
                        self._ensure_lock_dir()
                        lock_fd = os.open(str(lock_file), os.O_CREAT | os.O_RDWR)
                    try:
                        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except OSError:
                        # Lock is held by another process, wait and retry (NON-BLOCKING)
                        await asyncio.sleep(0.1)  # Use asyncio.sleep instead of time.sleep
                        continue
                    if not holds_current_inode(lock_fd, lock_file):
                        # A cleaner unlinked the path after our open();
                        # this lock guards nothing. Reopen and try again.
                        fcntl.flock(lock_fd, fcntl.LOCK_UN)
                        os.close(lock_fd)
                        lock_fd = None
                        await asyncio.sleep(0)  # yield; still bounded by timeout
                        continue
                    # Write PID and timestamp to lock file for debugging
                    lock_info = {
                        "pid": os.getpid(),
                        "timestamp": time.time(),
                        "agent_id": agent_id
                    }
                    os.ftruncate(lock_fd, 0)  # Clear file
                    os.write(lock_fd, json.dumps(lock_info).encode())
                    os.fsync(lock_fd)  # Ensure written to disk
                    
                    # Lock acquired - yield control. The body runs outside the
                    # contention handler above, so an OSError it raises (e.g.
                    # TimeoutError, ConnectionError) reaches the caller instead
                    # of being read as contention and re-acquiring the lock.
                    try:
                        yield  # Lock acquired, allow operation
                    finally:
                        # Always release lock when exiting context
                        try:
                            fcntl.flock(lock_fd, fcntl.LOCK_UN)
                        except (IOError, OSError):
                            pass
                        try:
                            os.close(lock_fd)
                        except (OSError, ValueError):
                            # File descriptor already closed or invalid
                            pass
                        lock_fd = None  # Mark as closed
                    return  # Success, exit retry loop
                
                # Timeout reached - close file descriptor before retry
                if lock_fd:
                    try:
                        fcntl.flock(lock_fd, fcntl.LOCK_UN)
                    except (IOError, OSError):
                        pass
                    try:
                        os.close(lock_fd)
                    except (OSError, ValueError):
                        # File descriptor already closed or invalid
                        pass
                    lock_fd = None
                
                # Before retrying, check if lock is stale and clean it
                # Run in executor to avoid blocking event loop (file I/O operations)
                if attempt < max_retries - 1:  # Don't clean on last attempt
                    if self.auto_cleanup_stale:
                        try:
                            loop = asyncio.get_running_loop()
                            cleaned = await loop.run_in_executor(None, self._check_and_clean_stale_lock, lock_file)
                            if cleaned:
                                # Wait a bit before retrying after cleanup (NON-BLOCKING)
                                await asyncio.sleep(0.2)  # Use asyncio.sleep instead of time.sleep
                        except Exception:
                            pass
                    
                    # Exponential backoff: wait longer on each retry (NON-BLOCKING)
                    wait_time = 0.2 * (2 ** attempt)
                    await asyncio.sleep(wait_time)  # Use asyncio.sleep instead of time.sleep

        except Exception as e:
            # Close file descriptor on error (only if not already closed)
            if lock_fd is not None:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                except (IOError, OSError):
                    pass
                try:
                    os.close(lock_fd)
                except (OSError, ValueError):
                    # File descriptor already closed or invalid - this is OK
                    pass
                lock_fd = None

            last_error = e
        finally:
            # Ensure lock_fd is closed even if we exit the loop early
            if lock_fd is not None:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                except (IOError, OSError):
                    pass
                try:
                    os.close(lock_fd)
                except (IOError, OSError):
                    pass
        
        # All retries exhausted - raise appropriate error
        if last_error:
            raise last_error
        else:
            raise LockTimeoutError(
                f"Lock timeout for agent '{agent_id}' after {max_retries} attempts. "
                f"Another live process holds this agent's lock; it is released when that process finishes or exits. Wait and retry."
            )

