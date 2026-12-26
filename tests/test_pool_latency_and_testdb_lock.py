"""
Regression tests for MCP tail-latency fixes, pool recovery/termination safety,
advisory lock coalescing, and cross-process live-DB pytest flock serialization.
"""

from __future__ import annotations

import asyncio
import gc
import json
import os
import subprocess
import sys
import threading
import time
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent


# ============================================================================
# 1. Live-DB test_db_lock re-entrancy & cross-process flock contention
# ============================================================================


def test_test_db_lock_reentrant_and_cleans_holder_state(tmp_path):
    from tests import test_db_utils

    custom_url = f"postgresql://postgres:postgres@localhost:5432/governance_test_reentrant_{os.getpid()}"
    lock_key = str(test_db_utils._lock_path_for_db_url(custom_url))

    assert lock_key not in test_db_utils._LOCK_HOLDERS
    with test_db_utils.test_db_lock(custom_url, timeout_s=2.0):
        assert test_db_utils._LOCK_HOLDERS[lock_key][0] == os.getpid()
        assert test_db_utils._LOCK_HOLDERS[lock_key][2] == 1
        with test_db_utils.test_db_lock(custom_url, timeout_s=2.0):
            assert test_db_utils._LOCK_HOLDERS[lock_key][2] == 2
        assert test_db_utils._LOCK_HOLDERS[lock_key][2] == 1
    assert lock_key not in test_db_utils._LOCK_HOLDERS


def test_test_db_lock_cross_process_contention_and_release(tmp_path):
    from tests.test_db_utils import test_db_lock

    db_name = f"governance_test_flock_{os.getpid()}"
    custom_url = f"postgresql://postgres:postgres@localhost:5432/{db_name}"
    ready_file = tmp_path / "holder_ready"
    release_file = tmp_path / "holder_release"

    holder_code = (
        "import sys, time\n"
        "from pathlib import Path\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "from tests.test_db_utils import test_db_lock\n"
        "url, ready, release = sys.argv[2], Path(sys.argv[3]), Path(sys.argv[4])\n"
        "with test_db_lock(url, timeout_s=5.0):\n"
        "    ready.write_text('locked')\n"
        "    deadline = time.monotonic() + 10.0\n"
        "    while not release.exists() and time.monotonic() < deadline:\n"
        "        time.sleep(0.05)\n"
    )

    holder = subprocess.Popen(
        [sys.executable, "-c", holder_code, str(PROJECT_ROOT), custom_url, str(ready_file), str(release_file)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 5.0
        while not ready_file.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ready_file.exists(), "holder process failed to acquire lock"

        # Contending process must time out when holder keeps the lock
        with pytest.raises(TimeoutError, match="Timed out"):
            with test_db_lock(custom_url, timeout_s=0.35):
                pytest.fail("contender acquired lock while holder still owned it")

        # Signal from contender right before entering test_db_lock so the 1.0s
        # contention diagnostic fires deterministically regardless of import time.
        contender_entering = tmp_path / "contender_entering"

        def _delayed_release():
            wait_deadline = time.monotonic() + 5.0
            while not contender_entering.exists() and time.monotonic() < wait_deadline:
                time.sleep(0.02)
            time.sleep(1.25)
            release_file.write_text("release")

        releaser = threading.Thread(target=_delayed_release, daemon=True)
        releaser.start()

        contender_code = (
            "import sys\n"
            "from pathlib import Path\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "from tests.test_db_utils import test_db_lock\n"
            "Path(sys.argv[3]).write_text('entering')\n"
            "with test_db_lock(sys.argv[2], timeout_s=5.0):\n"
            "    print('acquired')\n"
        )
        contender = subprocess.run(
            [
                sys.executable,
                "-c",
                contender_code,
                str(PROJECT_ROOT),
                custom_url,
                str(contender_entering),
            ],
            capture_output=True,
            text=True,
            timeout=10.0,
        )
        assert contender.returncode == 0, contender.stderr
        assert "acquired" in contender.stdout
        assert "[test-db-lock]" in contender.stderr
    finally:
        release_file.write_text("release")
        holder.wait(timeout=5.0)


def test_request_touches_live_postgres_skips_pure_unit_tests():
    from tests import test_audit_volume_route
    from tests.conftest import _request_touches_live_postgres

    def _pure_unit():
        """Pure unit test whose docstring mentions governance_test."""
        return 42

    fake_request = SimpleNamespace(
        fixturenames=["monkeypatch", "tmp_path"],
        node=SimpleNamespace(
            nodeid="tests/test_pure_unit.py::test_fast",
            path=PROJECT_ROOT / "tests" / "test_pure_unit.py",
            obj=_pure_unit,
        ),
        module=types.ModuleType("fake_unit_mod"),
    )
    assert _request_touches_live_postgres(fake_request) is False

    # Pure unit test inside test_audit_volume_route must remain False
    audit_unit_req = SimpleNamespace(
        fixturenames=["monkeypatch"],
        node=SimpleNamespace(
            nodeid="tests/test_audit_volume_route.py::test_audit_volume_route_strict_auth_and_floor_validation",
            path=PROJECT_ROOT / "tests" / "test_audit_volume_route.py",
            obj=test_audit_volume_route.test_audit_volume_route_strict_auth_and_floor_validation,
        ),
        module=test_audit_volume_route,
    )
    assert _request_touches_live_postgres(audit_unit_req) is False

    # Live test inside test_audit_volume_route uses central TEST_DB_URL and returns True
    audit_src = (PROJECT_ROOT / "tests" / "test_audit_volume_route.py").read_text()
    assert "from tests.test_db_utils import TEST_DB_URL" in audit_src
    assert "5432/governance_test" not in audit_src
    audit_live_req = SimpleNamespace(
        fixturenames=[],
        node=SimpleNamespace(
            nodeid="tests/test_audit_volume_route.py::test_fetch_audit_volume_summary_sql_parity_with_elixir",
            path=PROJECT_ROOT / "tests" / "test_audit_volume_route.py",
            obj=test_audit_volume_route.test_fetch_audit_volume_summary_sql_parity_with_elixir,
        ),
        module=test_audit_volume_route,
    )
    assert _request_touches_live_postgres(audit_live_req) is True

    # Any test with an inline literal governance_test DSN constant also returns True
    def _inline_literal_dsn():
        return "postgresql://postgres:postgres@localhost:5432/governance_test"

    literal_dsn_req = SimpleNamespace(
        fixturenames=[],
        node=SimpleNamespace(
            nodeid="tests/test_inline_dsn.py::test_literal",
            path=PROJECT_ROOT / "tests" / "test_inline_dsn.py",
            obj=_inline_literal_dsn,
        ),
        module=types.ModuleType("fake_inline_dsn_mod"),
    )
    assert _request_touches_live_postgres(literal_dsn_req) is True

    live_request = SimpleNamespace(
        fixturenames=["live_postgres_backend"],
        node=SimpleNamespace(
            nodeid="tests/test_some_db.py::test_live",
            path=PROJECT_ROOT / "tests" / "test_some_db.py",
            obj=_pure_unit,
        ),
        module=types.ModuleType("fake_live_mod"),
    )
    assert _request_touches_live_postgres(live_request) is True


@pytest.mark.asyncio
async def test_safe_test_db_allowlist_rejects_production_or_governance(monkeypatch):
    from tests import test_db_utils

    for bad in (
        "governance",
        "production",
        "postgresql://postgres:postgres@localhost:5432/governance",
        "postgresql://postgres:postgres@localhost:5432/production",
        "",
    ):
        with pytest.raises(RuntimeError, match="Refusing live-DB test operation"):
            test_db_utils._assert_safe_test_db_name(bad)

    assert test_db_utils._assert_safe_test_db_name("governance_test") == "governance_test"
    assert (
        test_db_utils._assert_safe_test_db_name(
            "postgresql://postgres:postgres@localhost:5432/governance_test_custom"
        )
        == "governance_test_custom"
    )

    # PYTEST_XDIST_WORKER must NOT synthesize a non-existent governance_test_gw0 DB
    xdist_env = dict(os.environ)
    xdist_env.pop("UNITARES_TEST_DB_URL", None)
    xdist_env.pop("POSTGRES_TEST_DB", None)
    xdist_env["PYTEST_XDIST_WORKER"] = "gw0"
    xdist_proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; sys.path.insert(0, sys.argv[1]); import tests.test_db_utils as u; print(u.TEST_DB_URL)",
            str(PROJECT_ROOT),
        ],
        env=xdist_env,
        capture_output=True,
        text=True,
        timeout=10.0,
    )
    assert xdist_proc.returncode == 0, xdist_proc.stderr
    assert xdist_proc.stdout.strip().endswith("/governance_test")

    # Module import itself fails closed when POSTGRES_TEST_DB=governance or
    # UNITARES_TEST_DB_URL points at a non-test database.
    for env_override in (
        {"POSTGRES_TEST_DB": "governance"},
        {"UNITARES_TEST_DB_URL": "postgresql://postgres:postgres@localhost:5432/production"},
    ):
        env = dict(os.environ)
        env.pop("UNITARES_TEST_DB_URL", None)
        env.pop("POSTGRES_TEST_DB", None)
        env.update(env_override)
        proc = subprocess.run(
            [sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); import tests.test_db_utils", str(PROJECT_ROOT)],
            env=env,
            capture_output=True,
            text=True,
            timeout=10.0,
        )
        assert proc.returncode != 0
        assert "Refusing live-DB test operation" in proc.stderr

    # truncate_test_tables also verifies current_database() on the live conn
    unsafe_conn = AsyncMock()
    unsafe_conn.fetchval = AsyncMock(return_value="governance")
    unsafe_conn.execute = AsyncMock()
    with pytest.raises(RuntimeError, match="Refusing live-DB test operation"):
        await test_db_utils.truncate_test_tables(unsafe_conn)
    unsafe_conn.execute.assert_not_awaited()


# ============================================================================
# 2. PostgresBackend._ensure_pool busy-pool guard & timeout hierarchy
# ============================================================================


def test_pool_close_timeout_exceeds_executor_pool_close_timeout():
    from src.db import executor_pool, postgres_backend

    assert postgres_backend.POOL_CLOSE_TIMEOUT_SECONDS > executor_pool.CLOSE_TIMEOUT_SECONDS


@pytest.mark.asyncio
async def test_ensure_pool_skips_active_probe_when_pool_is_busy():
    from src.db.postgres_backend import PostgresBackend

    backend = PostgresBackend()
    busy_pool = MagicMock()
    busy_pool._closed = False
    busy_pool.get_size = MagicMock(return_value=25)
    busy_pool.get_idle_size = MagicMock(return_value=0)
    busy_pool.get_max_size = MagicMock(return_value=25)
    busy_pool.acquire = MagicMock(side_effect=AssertionError("probe must be skipped when idle == 0"))
    busy_pool.close = AsyncMock()

    backend._pool = busy_pool
    backend._last_pool_check = 0.0  # Expired (>60s)

    result = await backend._ensure_pool()
    assert result is busy_pool
    assert backend._pool is busy_pool
    assert backend._last_pool_check > 0.0
    busy_pool.acquire.assert_not_called()
    busy_pool.close.assert_not_awaited()


@pytest.mark.asyncio
async def test_ensure_pool_keeps_pool_on_probe_timeout_when_saturated():
    from src.db.postgres_backend import PostgresBackend

    backend = PostgresBackend()
    saturated_pool = MagicMock()
    saturated_pool._closed = False
    saturated_pool.get_size = MagicMock(return_value=25)
    # 1 idle before probe starts, 0 idle by the time acquire times out
    idle_values = iter([1, 0])
    saturated_pool.get_idle_size = MagicMock(side_effect=lambda: next(idle_values, 0))
    saturated_pool.get_max_size = MagicMock(return_value=25)
    saturated_pool.close = AsyncMock()

    class _TimedOutAcquire:
        async def __aenter__(self):
            raise asyncio.TimeoutError()

        async def __aexit__(self, *exc):
            return False

    saturated_pool.acquire = MagicMock(return_value=_TimedOutAcquire())

    backend._pool = saturated_pool
    backend._last_pool_check = 0.0

    with patch("asyncpg.create_pool", new_callable=AsyncMock) as create_pool:
        result = await backend._ensure_pool()
        create_pool.assert_not_called()

    assert result is saturated_pool
    assert backend._pool is saturated_pool
    saturated_pool.close.assert_not_awaited()


@pytest.mark.asyncio
async def test_ensure_pool_bounds_busy_skips_and_recreates_on_third_consecutive_wedge():
    from src.db.executor_pool import ExecutorPool
    from src.db.postgres_backend import MAX_BUSY_POOL_CHECK_SKIPS, PostgresBackend

    assert MAX_BUSY_POOL_CHECK_SKIPS == 2

    backend = PostgresBackend()
    wedged_pool = MagicMock()
    wedged_pool._closed = False
    wedged_pool.get_size = MagicMock(return_value=25)
    wedged_pool.get_idle_size = MagicMock(return_value=0)
    wedged_pool.get_max_size = MagicMock(return_value=25)
    wedged_pool.close = AsyncMock()

    class _TimedOutAcquire:
        async def __aenter__(self):
            raise asyncio.TimeoutError()

        async def __aexit__(self, *exc):
            return False

    wedged_pool.acquire = MagicMock(return_value=_TimedOutAcquire())
    backend._pool = wedged_pool

    # 1st and 2nd consecutive 60s busy intervals skip destruction
    backend._last_pool_check = 0.0
    assert await backend._ensure_pool() is wedged_pool
    assert backend._consecutive_busy_pool_checks == 1
    wedged_pool.acquire.assert_not_called()

    backend._last_pool_check = 0.0
    assert await backend._ensure_pool() is wedged_pool
    assert backend._consecutive_busy_pool_checks == 2
    wedged_pool.acquire.assert_not_called()

    # 3rd consecutive busy interval (~180s continuous 0-idle wedge) forces the
    # active probe and destroys/recreates the wedged pool on TimeoutError!
    backend._last_pool_check = 0.0
    fresh_raw = MagicMock()
    fresh_raw._closed = False
    fresh_raw.close = AsyncMock()
    replacement = None
    try:
        with patch("asyncpg.create_pool", new_callable=AsyncMock, return_value=fresh_raw) as create_pool:
            replacement = await backend._ensure_pool()
            create_pool.assert_awaited_once()
        assert wedged_pool.acquire.call_count == 1
        wedged_pool.close.assert_awaited_once()
        assert isinstance(replacement, ExecutorPool)
        assert replacement is not wedged_pool
        assert backend._consecutive_busy_pool_checks == 0
    finally:
        if replacement is not None:
            await replacement.close()


@pytest.mark.asyncio
async def test_concurrent_ensure_pool_callers_at_60s_boundary_increment_busy_counter_once():
    from src.db.postgres_backend import PostgresBackend

    backend = PostgresBackend()
    busy_pool = MagicMock()
    busy_pool._closed = False
    busy_pool.get_size = MagicMock(return_value=25)
    # 1 idle when Caller #1 enters the probe, then 0 idle while in-flight / on timeout
    idle_seq = iter([1, 0, 0, 0, 0, 0])
    busy_pool.get_idle_size = MagicMock(side_effect=lambda: next(idle_seq, 0))
    busy_pool.get_max_size = MagicMock(return_value=25)
    busy_pool.close = AsyncMock()

    class _SlowTimedOutAcquire:
        async def __aenter__(self):
            await asyncio.sleep(0.05)
            raise asyncio.TimeoutError()

        async def __aexit__(self, *exc):
            return False

    busy_pool.acquire = MagicMock(side_effect=lambda **kw: _SlowTimedOutAcquire())
    backend._pool = busy_pool
    backend._last_pool_check = 0.0

    with patch("asyncpg.create_pool", new_callable=AsyncMock) as create_pool:
        results = await asyncio.gather(*(backend._ensure_pool() for _ in range(5)))
        create_pool.assert_not_called()

    assert all(r is busy_pool for r in results)
    assert backend._pool is busy_pool
    assert busy_pool.acquire.call_count == 1
    assert backend._consecutive_busy_pool_checks == 1
    assert backend._pool_check_in_progress is False
    busy_pool.close.assert_not_awaited()


# ============================================================================
# 3. ExecutorPool.close() terminates raw sockets on timeout / cancellation
# ============================================================================


@pytest.mark.asyncio
async def test_executor_pool_close_invokes_terminate_on_timeout():
    import src.db.executor_pool as ep_mod
    from src.db.executor_pool import ExecutorPool

    caller_tid = threading.get_ident()
    terminate_tids: list[int] = []

    async def hung_close():
        await asyncio.sleep(3600)

    raw_pool = MagicMock()
    raw_pool._closed = False
    raw_pool.close = hung_close
    raw_pool.terminate = MagicMock(side_effect=lambda: terminate_tids.append(threading.get_ident()))

    wrapped = ExecutorPool(raw_pool)
    orig_timeout = ep_mod.CLOSE_TIMEOUT_SECONDS
    orig_join = ep_mod.THREAD_JOIN_TIMEOUT_SECONDS
    ep_mod.CLOSE_TIMEOUT_SECONDS = 0.15
    ep_mod.THREAD_JOIN_TIMEOUT_SECONDS = 1.0
    try:
        await asyncio.wait_for(wrapped.close(), timeout=3.0)
    finally:
        ep_mod.CLOSE_TIMEOUT_SECONDS = orig_timeout
        ep_mod.THREAD_JOIN_TIMEOUT_SECONDS = orig_join

    raw_pool.terminate.assert_called_once()
    assert terminate_tids and terminate_tids[0] != caller_tid


@pytest.mark.asyncio
async def test_executor_pool_close_invokes_terminate_on_outer_cancellation():
    from src.db.executor_pool import ExecutorPool

    close_entered = asyncio.Event()
    caller_loop = asyncio.get_running_loop()

    async def hung_close():
        caller_loop.call_soon_threadsafe(close_entered.set)
        await asyncio.sleep(3600)

    raw_pool = MagicMock()
    raw_pool._closed = False
    raw_pool.close = hung_close
    raw_pool.terminate = MagicMock()

    wrapped = ExecutorPool(raw_pool)
    close_task = asyncio.create_task(wrapped.close())
    await asyncio.wait_for(close_entered.wait(), timeout=2.0)
    close_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await close_task

    raw_pool.terminate.assert_called_once()
    assert wrapped._closed is True


# ============================================================================
# 4. StateLockManager advisory lock coalescing & cancellation race safety
# ============================================================================


@pytest.mark.asyncio
async def test_advisory_lock_coalesces_same_process_contenders_and_gcs_weak_locks(
    tmp_path, monkeypatch
):
    from src import state_locking
    from src.state_locking import StateLockManager

    monkeypatch.setenv("UNITARES_AGENT_LOCK_BACKEND", "advisory")

    active_db_acquires = 0
    peak_db_acquires = 0
    sql_calls: list[str] = []

    class _Conn:
        async def fetchval(self, sql, *args):
            sql_calls.append(sql)
            await asyncio.sleep(0.01)
            return True

    class _DB:
        def acquire(self):
            class _Ctx:
                async def __aenter__(self_inner):
                    nonlocal active_db_acquires, peak_db_acquires
                    active_db_acquires += 1
                    peak_db_acquires = max(peak_db_acquires, active_db_acquires)
                    return _Conn()

                async def __aexit__(self_inner, *exc):
                    nonlocal active_db_acquires
                    active_db_acquires -= 1
                    return False

            return _Ctx()

    monkeypatch.setattr("src.db.get_db", lambda: _DB())
    mgr = StateLockManager(lock_dir=tmp_path)
    agent_id = f"coalesce-agent-{os.getpid()}"

    async def _worker():
        async with mgr.acquire_agent_lock_async(agent_id, timeout=2.0, max_retries=1):
            await asyncio.sleep(0.02)

    await asyncio.gather(*(_worker() for _ in range(5)))

    assert peak_db_acquires == 1, f"expected 1 DB connection checked out at a time, got {peak_db_acquires}"
    assert sum(1 for s in sql_calls if "pg_try_advisory_lock" in s) == 5
    assert sum(1 for s in sql_calls if "pg_advisory_unlock" in s) == 5

    gc.collect()
    loop_id = id(asyncio.get_running_loop())
    assert (loop_id, agent_id) not in state_locking._INPROC_ADVISORY_LOCKS


@pytest.mark.asyncio
async def test_advisory_lock_unlocks_when_cancelled_during_acquire_fetchval(
    tmp_path, monkeypatch
):
    from src.state_locking import StateLockManager

    monkeypatch.setenv("UNITARES_AGENT_LOCK_BACKEND", "advisory")
    acquire_started = asyncio.Event()
    unlock_completed = asyncio.Event()
    calls: list[str] = []

    class _Conn:
        async def fetchval(self, sql, *args):
            calls.append(sql)
            if "pg_try_advisory_lock" in sql:
                acquire_started.set()
                await asyncio.sleep(0.2)
                return True
            if "pg_advisory_unlock" in sql:
                unlock_completed.set()
                return True
            return None

    class _DB:
        def acquire(self):
            class _Ctx:
                async def __aenter__(self_inner):
                    return _Conn()

                async def __aexit__(self_inner, *exc):
                    return False

            return _Ctx()

    monkeypatch.setattr("src.db.get_db", lambda: _DB())
    mgr = StateLockManager(lock_dir=tmp_path)

    async def _victim():
        async with mgr.acquire_agent_lock_async("cancel-race-agent", timeout=2.0, max_retries=1):
            await asyncio.sleep(10)

    task = asyncio.create_task(_victim())
    await asyncio.wait_for(acquire_started.wait(), timeout=2.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    await asyncio.wait_for(unlock_completed.wait(), timeout=1.0)
    assert any("pg_advisory_unlock" in s for s in calls)


# ============================================================================
# 5. _load_presence_profiles >200 fast path & _list_agents_full metrics parity
# ============================================================================


@pytest.mark.asyncio
async def test_load_presence_profiles_over_200_uses_live_only_sql():
    from src.mcp_handlers.lifecycle.query import _load_presence_profiles

    seen = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
    expires = datetime(2026, 11, 28, 12, 10, tzinfo=timezone.utc)

    conn = MagicMock()
    conn.fetch = AsyncMock(
        return_value=[
            {
                "agent_id": "agent-005",
                "binding_last_seen": seen,
                "lease_expires_at": None,
                "has_agent_lease": False,
                "has_resident_lease": False,
            },
            {
                "agent_id": "agent-199",
                "binding_last_seen": None,
                "lease_expires_at": expires,
                "has_agent_lease": True,
                "has_resident_lease": False,
            },
            {
                "agent_id": "not-requested-agent",
                "binding_last_seen": seen,
                "lease_expires_at": expires,
                "has_agent_lease": True,
                "has_resident_lease": True,
            },
        ]
    )

    class _Acquire:
        async def __aenter__(self):
            return conn

        async def __aexit__(self, *exc):
            return False

    db = MagicMock()
    db.acquire.return_value = _Acquire()

    ids = [f"agent-{i:03d}" for i in range(250)]
    with patch("src.db.get_db", return_value=db):
        profiles = await _load_presence_profiles(ids)

    sql_sent = conn.fetch.await_args.args[0]
    assert "unnest" not in sql_sent.lower()
    assert isinstance(conn.fetch.await_args.args[1], float)
    assert len(profiles) == 250
    assert "not-requested-agent" not in profiles
    assert profiles["agent-005"] == {
        "status": "live",
        "signals": ["process_binding"],
        "binding_last_seen": seen.isoformat(),
        "lease_expires_at": None,
    }
    assert profiles["agent-199"]["signals"] == ["agent_presence_lease"]
    assert profiles["agent-000"] == {
        "status": "unknown",
        "signals": [],
        "binding_last_seen": None,
        "lease_expires_at": None,
    }


@pytest.mark.asyncio
async def test_state_list_summaries_and_list_agents_full_metrics_parity():
    from src.db.base import AgentStateRecord
    from src.db.mixins.state import StateMixin
    from src.mcp_handlers.lifecycle import query as query_mod
    from src.mcp_handlers.lifecycle.handlers import handle_list_agents
    from src.mcp_handlers.lifecycle.query import _persisted_state_metrics

    now = datetime.now(timezone.utc)
    full_state_json = {
        "E": 0.72,
        "risk_score": 0.14,
        "risk_score_source": "resolved",
        "health_status": "healthy",
        "void_active": False,
        "coherence_source": "legacy_tanh_v",
        "coherence_role": "ode_control_feedback",
        "phi": 0.31,
        "verdict": "safe",
        "lambda1": 0.19,
        # Large history payloads that summary SQL strips out
        "E_history": [0.7] * 2000,
        "I_history": [0.8] * 2000,
        "updates_log": [{"step": i} for i in range(500)],
    }
    scalar_only_json = {
        k: full_state_json[k]
        for k in (
            "E",
            "risk_score",
            "risk_score_source",
            "health_status",
            "void_active",
            "coherence_source",
            "coherence_role",
            "phi",
            "verdict",
            "lambda1",
        )
    }

    full_record = AgentStateRecord(
        state_id=1,
        identity_id=10,
        agent_id="page-agent",
        recorded_at=now,
        energy=0.72,
        integrity=0.81,
        entropy=0.22,
        void=-0.02,
        regime="nominal",
        coherence=0.55,
        epistemic_class="agent_report",
        state_json=full_state_json,
    )

    fetched_calls = []

    class _StubStateDB(StateMixin):
        def acquire(self):
            class _Acquire:
                async def __aenter__(self_inner):
                    conn = AsyncMock()

                    async def _fetch(sql, *args):
                        fetched_calls.append((sql, args))
                        return [
                            {
                                "state_id": 1,
                                "identity_id": 10,
                                "agent_id": "page-agent",
                                "recorded_at": now,
                                "entropy": 0.22,
                                "integrity": 0.81,
                                "volatility": -0.02,
                                "regime": "nominal",
                                "coherence": 0.55,
                                "state_json": scalar_only_json,
                                "epistemic_class": "agent_report",
                            }
                        ]

                    conn.fetch = _fetch
                    return conn

                async def __aexit__(self_inner, *exc):
                    return False

            return _Acquire()

    summary_records = await _StubStateDB().get_latest_agent_list_summaries(["page-agent"])
    assert len(summary_records) == 1
    assert "jsonb_each" in fetched_calls[0][0]
    assert "jsonb_object_agg" in fetched_calls[0][0]
    assert _persisted_state_metrics(summary_records[0]) == _persisted_state_metrics(full_record)

    # Verify exact pre-pagination by_health parity (including off-page rows and
    # summary_only=True) when meta.health_status is stale "healthy" while
    # persisted state_json.health_status is "critical".
    def _meta(label, updates, last_delta_min, health):
        ts = (now - timedelta(minutes=last_delta_min)).isoformat()
        return SimpleNamespace(
            status="active",
            label=label,
            purpose="work",
            created_at=ts,
            last_update=ts,
            total_updates=updates,
            tags=[],
            notes="",
            parent_agent_id=None,
            spawn_reason=None,
            health_status=health,
            trust_tier="established",
            agent_uuid=None,
            public_agent_id=label,
            structured_id=None,
            paused_at=None,
        )

    offpage_critical_record = AgentStateRecord(
        state_id=2,
        identity_id=11,
        agent_id="offpage-stale",
        recorded_at=now,
        energy=0.40,
        integrity=0.45,
        entropy=0.68,
        void=0.18,
        regime="critical",
        coherence=0.35,
        epistemic_class="agent_report",
        state_json={
            "E": 0.40,
            "risk_score": 0.78,
            "risk_score_source": "resolved",
            "health_status": "critical",
            "void_active": True,
            "verdict": "pause",
        },
    )

    fake_server = MagicMock()
    fake_server.monitors = {}
    fake_server.health_checker.get_health_status.return_value = (
        SimpleNamespace(value="healthy"),
        {},
    )
    fake_server.agent_metadata = {
        "page-agent": _meta("PageAgent", 20, 1, "unknown"),
        # Stale meta.health_status="healthy", durable state is "critical"
        "offpage-stale": _meta("OffpageStale", 10, 5, "healthy"),
        "offpage-ghost": _meta("Ghost", 0, 2, "unknown"),
    }

    mock_db = AsyncMock()
    mock_db.get_latest_agent_list_summaries = AsyncMock(
        return_value=[summary_records[0], offpage_critical_record]
    )
    mock_conn = AsyncMock()
    mock_conn.fetch = AsyncMock(return_value=[])
    mock_db.acquire = MagicMock(
        return_value=AsyncMock(
            __aenter__=AsyncMock(return_value=mock_conn),
            __aexit__=AsyncMock(return_value=False),
        )
    )

    with patch.object(query_mod, "mcp_server", fake_server), patch(
        "src.db.get_db", return_value=mock_db
    ):
        resp = await handle_list_agents(
            {
                "lite": False,
                "grouped": False,
                "include_metrics": True,
                "include_test_agents": True,
                "limit": 1,
                "offset": 0,
            }
        )
        summary_only_resp = await handle_list_agents(
            {
                "lite": False,
                "summary_only": True,
                "include_metrics": True,
                "include_test_agents": True,
            }
        )

    payload = json.loads(resp[0].text)
    summary_only_payload = json.loads(summary_only_resp[0].text)
    requested_ids = mock_db.get_latest_agent_list_summaries.await_args_list[0].args[0]
    assert "page-agent" in requested_ids
    assert "offpage-stale" in requested_ids
    assert payload["summary"]["by_health"]["healthy"] == 1
    assert payload["summary"]["by_health"]["critical"] == 1
    assert payload["summary"]["by_health"]["unknown"] == 1
    assert summary_only_payload["by_health"] == payload["summary"]["by_health"]
    assert payload["agents"][0]["metrics"]["E"] == pytest.approx(0.72)


# ============================================================================
# 6. GraphMixin prep caching, embeddings flags, & ensure_metadata_loaded loop safety
# ============================================================================


@pytest.mark.asyncio
async def test_graph_mixin_caches_conn_prep_and_handles_non_weakref_conn():
    from src.db.mixins.graph import GraphMixin

    class _Backend(GraphMixin):
        def __init__(self):
            self._age_graph = "governance_graph"

    backend = _Backend()
    backend._graph_exists_confirmed = True

    conn = AsyncMock()
    conn._txn_rollback_seq = 0
    conn.fetchval = AsyncMock(return_value=False)  # superuser enabled -> LOAD 'age'
    conn.fetch = AsyncMock(return_value=[{"result": "1"}])

    await backend.graph_query("RETURN 1", conn=conn)
    await backend.graph_query("RETURN 1", conn=conn)
    await backend.graph_query("RETURN 1", conn=conn)

    # Prepared only once for all 3 queries on the same instrumented connection
    conn.fetchval.assert_awaited_once()
    assert conn.execute.await_count == 2  # LOAD 'age' + SET search_path once

    # Discarding on pool release forces SET search_path on next checkout without
    # re-querying current_setting('is_superuser').
    backend._discard_age_prepared_conn(conn)
    await backend.graph_query("RETURN 1", conn=conn)
    conn.fetchval.assert_awaited_once()
    assert conn.execute.await_count == 4

    # Uninstrumented raw connections (lacking integer _txn_rollback_seq) are NEVER
    # cached so raw savepoint rollbacks cannot leave stale search_path state inside
    # an outer transaction.
    raw_uninstrumented = AsyncMock()
    raw_uninstrumented.fetchval = AsyncMock(return_value=False)
    raw_uninstrumented.fetch = AsyncMock(return_value=[{"result": "1"}])
    await backend.graph_query("RETURN 1", conn=raw_uninstrumented)
    assert backend._is_age_conn_prepared(raw_uninstrumented) is False
    await backend.graph_query("RETURN 1", conn=raw_uninstrumented)
    assert raw_uninstrumented.execute.await_count == 4

    # Non-weakrefable slotted connection object must not raise TypeError
    class _SlottedConn:
        __slots__ = ("executes", "_txn_rollback_seq")

        def __init__(self):
            self.executes = 0
            self._txn_rollback_seq = 0

        async def fetchval(self, sql, *args):
            return False

        async def execute(self, sql, *args):
            self.executes += 1

        async def fetch(self, sql, *args):
            return [{"result": "1"}]

    slotted = _SlottedConn()
    assert await backend.graph_query("RETURN 1", conn=slotted) == [1]
    assert slotted.executes == 2


@pytest.mark.asyncio
async def test_transaction_rollback_and_subtransaction_evict_age_prepared_conn():
    from src.db.executor_pool import _Connection
    from src.db.postgres_backend import PostgresBackend

    backend = PostgresBackend()
    backend._graph_exists_confirmed = True

    conn = AsyncMock()
    conn._txn_rollback_seq = 0
    conn.fetchval = AsyncMock(return_value=False)
    conn.fetch = AsyncMock(return_value=[{"result": "1"}])
    raw_txn = MagicMock()
    raw_txn.start = AsyncMock()
    raw_txn.commit = AsyncMock()
    raw_txn.rollback = AsyncMock()
    conn.transaction = MagicMock(return_value=raw_txn)

    # Stub acquire() without _AcquireContext's release-time eviction so we prove
    # PostgresBackend.transaction() itself evicts _age_prepared_conns on rollback.
    class _NoEvictAcquire:
        async def __aenter__(self):
            return conn

        async def __aexit__(self, exc_type, exc_val, exc_tb):
            return False

    backend.acquire = lambda timeout=None: _NoEvictAcquire()

    with pytest.raises(RuntimeError, match="boom"):
        async with backend.transaction() as tx_conn:
            await backend.graph_query("RETURN 1", conn=tx_conn)
            assert backend._is_age_conn_prepared(tx_conn) is True
            raise RuntimeError("boom")

    raw_txn.rollback.assert_awaited_once()
    assert backend._is_age_conn_prepared(conn) is False

    # Nested savepoint rollback on ExecutorPool._Connection invalidates prep state
    # while the outer connection remains checked out.
    loop = asyncio.get_running_loop()
    raw_inner_txn = MagicMock()
    raw_inner_txn.__aenter__ = AsyncMock(return_value=raw_inner_txn)
    raw_inner_txn.__aexit__ = AsyncMock(return_value=False)
    raw_conn = MagicMock()
    raw_conn.fetchval = AsyncMock(return_value=False)
    raw_conn.execute = AsyncMock()
    raw_conn.fetch = AsyncMock(return_value=[{"result": "1"}])
    raw_conn.transaction = MagicMock(return_value=raw_inner_txn)

    exec_conn = _Connection(raw_conn, loop)
    with pytest.raises(ValueError, match="abort-savepoint"):
        async with exec_conn.transaction():
            await backend.graph_query("RETURN 1", conn=exec_conn)
            assert backend._is_age_conn_prepared(exec_conn) is True
            raise ValueError("abort-savepoint")

    assert backend._is_age_conn_prepared(exec_conn) is False
    await backend.graph_query("RETURN 1", conn=exec_conn)
    assert raw_conn.execute.await_count == 4  # Re-ran LOAD 'age' + SET search_path

    # Uninstrumented raw connections are never marked prepared
    uninstrumented = AsyncMock()
    backend._mark_age_conn_prepared(uninstrumented)
    assert backend._is_age_conn_prepared(uninstrumented) is False

    # Instrumented connection whose search_path was manually reset self-heals on cypher/agtype error
    backend._mark_age_conn_prepared(conn)
    conn.execute.reset_mock()
    conn.fetch = AsyncMock(
        side_effect=[
            RuntimeError('type "agtype" does not exist'),
            [{"result": "1"}],
        ]
    )
    assert await backend.graph_query("RETURN 1", conn=conn) == [1]
    assert conn.execute.await_count == 2
    assert backend._is_age_conn_prepared(conn) is True


@pytest.mark.asyncio
async def test_pgvector_available_caches_true_and_recovers_from_false_after_ttl():
    from src.storage.knowledge_graph_age import KnowledgeGraphAGE

    kg = KnowledgeGraphAGE()
    mock_conn = AsyncMock()
    # 1st check: vector extension absent -> False; after TTL expires: ext=True, table=True -> True
    mock_conn.fetchval = AsyncMock(side_effect=[False, True, True])
    mock_db = MagicMock()
    mock_db._pool = object()
    mock_db.acquire = MagicMock(
        return_value=AsyncMock(
            __aenter__=AsyncMock(return_value=mock_conn),
            __aexit__=AsyncMock(return_value=False),
        )
    )
    kg._db = mock_db
    kg._indexes_created = True

    assert await kg._pgvector_available() is False
    # Within negative TTL window, returns False without hitting DB again
    assert await kg._pgvector_available() is False
    assert mock_conn.fetchval.await_count == 1

    # Expire negative TTL window -> self-recovers to True and caches True permanently
    kg._pgvector_unavailable_until = 0.0
    assert await kg._pgvector_available() is True
    assert await kg._pgvector_available() is True
    assert mock_conn.fetchval.await_count == 3


@pytest.mark.asyncio
async def test_embeddings_device_env_and_no_progress_bar(monkeypatch):
    import src.embeddings as emb_mod

    mock_model = MagicMock()
    mock_model.encode.return_value = np.zeros((2, 384), dtype=np.float32)
    ctor = MagicMock(return_value=mock_model)

    fake_st = types.ModuleType("sentence_transformers")
    fake_st.SentenceTransformer = ctor
    monkeypatch.setitem(sys.modules, "sentence_transformers", fake_st)
    monkeypatch.setattr(emb_mod, "SENTENCE_TRANSFORMERS_AVAILABLE", True)
    monkeypatch.setenv("UNITARES_EMBEDDING_DEVICE", "cpu")

    svc = emb_mod.EmbeddingsService()
    await svc.embed_batch(["a", "b"])

    ctor.assert_called_once_with(svc.model_name, device="cpu")
    mock_model.encode.assert_called_once_with(
        ["a", "b"],
        batch_size=32,
        normalize_embeddings=True,
        show_progress_bar=False,
    )


@pytest.mark.asyncio
async def test_ensure_metadata_loaded_does_not_block_running_event_loop(monkeypatch):
    import src.agent_metadata_model as amm
    import src.agent_metadata_persistence as amp

    load_ran = asyncio.Event()

    async def _fake_load():
        amm._metadata_loaded = True
        amm._metadata_loading = False
        amm._metadata_loaded_event.set()
        load_ran.set()

    monkeypatch.setattr(amp, "load_metadata_async", _fake_load)
    monkeypatch.setattr(amm, "_metadata_loaded", False)
    monkeypatch.setattr(amm, "_metadata_loading", False)
    amm._metadata_loaded_event.clear()

    start = time.monotonic()
    amp.ensure_metadata_loaded()
    elapsed = time.monotonic() - start

    # Must return immediately on the event loop instead of blocking for 5.0s!
    assert elapsed < 0.5, f"ensure_metadata_loaded blocked event loop for {elapsed:.2f}s"
    await asyncio.wait_for(load_ran.wait(), timeout=1.0)
    assert amm._metadata_loaded is True


@pytest.mark.asyncio
async def test_schedule_embedding_refresh_discards_stale_initial_discovery_when_update_queued(
    monkeypatch,
):
    import src.embeddings as emb_mod
    from src.knowledge_graph import DiscoveryNode
    from src.storage.knowledge_graph_age import KnowledgeGraphAGE

    embedded_texts: list[str] = []

    class _FakeEmbedService:
        async def embed(self, text: str):
            embedded_texts.append(text)
            return [0.1, 0.2, 0.3]

    monkeypatch.setattr(emb_mod, "embeddings_available", lambda: True)
    monkeypatch.setattr(
        emb_mod, "get_embeddings_service", AsyncMock(return_value=_FakeEmbedService())
    )

    kg = KnowledgeGraphAGE()
    kg._pgvector_available = AsyncMock(return_value=True)
    kg._store_embedding = AsyncMock()

    stale_initial = DiscoveryNode(
        id="disc-race-1",
        agent_id="agent-1",
        type="note",
        summary="initial summary",
        details="stale initial details",
    )
    updated_node = DiscoveryNode(
        id="disc-race-1",
        agent_id="agent-1",
        type="note",
        summary="updated summary",
        details="fresh updated details",
    )
    kg.get_discovery = AsyncMock(return_value=updated_node)

    # 1. add_discovery schedules initial refresh with stale_initial snapshot
    kg._schedule_embedding_refresh(
        "disc-race-1", initial_discovery=stale_initial, op="store"
    )
    # 2. Before the scheduled task starts its first pass, update_discovery
    #    commits and queues _embedding_refresh_again for the same discovery!
    kg._schedule_embedding_refresh("disc-race-1")
    assert "disc-race-1" in kg._embedding_refresh_again

    for _ in range(30):
        if not kg._embedding_refresh_running:
            break
        await asyncio.sleep(0)

    kg.get_discovery.assert_awaited_once_with("disc-race-1")
    assert embedded_texts == ["updated summary\nfresh updated details"]
    kg._store_embedding.assert_awaited_once()


@pytest.mark.asyncio
async def test_run_stuck_agent_sweep_passes_copied_snapshots_to_real_detector():
    import functools
    from src.mcp_handlers.lifecycle import stuck as stuck_mod

    now_iso = (datetime.now(timezone.utc) - timedelta(minutes=20)).isoformat()

    def _make_meta(aid: str):
        return SimpleNamespace(
            status="active",
            label=f"Worker-{aid}",
            display_name=f"Worker-{aid}",
            public_agent_id=f"Worker-{aid}",
            structured_id=None,
            agent_uuid=aid,
            agent_id=aid,
            parent_agent_id=None,
            spawn_reason=None,
            tags=[],
            total_updates=10,
            last_update=now_iso,
            created_at=now_iso,
        )

    fake_server = MagicMock()
    fake_server.load_metadata_async = AsyncMock()
    fake_server.agent_metadata = {
        "agent-snap-1": _make_meta("agent-snap-1"),
        "agent-snap-2": _make_meta("agent-snap-2"),
    }

    fake_monitor = MagicMock()
    fake_monitor.state = SimpleNamespace(void_active=False, S=0.2)

    def _mutating_get_metrics():
        # Mutate the live server dicts MID-ITERATION (between agent-snap-1 and
        # agent-snap-2) to prove run_stuck_agent_sweep passed detached event-loop
        # copies (list(agent_metadata.items()) and dict(monitors)) and never
        # raises "RuntimeError: dictionary changed size during iteration".
        fake_server.agent_metadata[f"concurrent-{len(fake_server.agent_metadata)}"] = (
            _make_meta("concurrent")
        )
        fake_server.monitors[f"concurrent-{len(fake_server.monitors)}"] = fake_monitor
        return {
            "risk_score": 0.80,
            "risk_score_source": "resolved",
            "verdict": "pause",
        }

    fake_monitor.get_metrics.side_effect = _mutating_get_metrics
    fake_server.monitors = {
        "agent-snap-1": fake_monitor,
        "agent-snap-2": fake_monitor,
    }

    real_detect = stuck_mod._detect_stuck_agents
    captured: dict = {}

    @functools.wraps(real_detect)
    def _observing_detect(*args, **kwargs):
        captured["metadata_items"] = kwargs.get("metadata_items")
        captured["monitors_map"] = kwargs.get("monitors_map")
        return real_detect(*args, **kwargs)

    with patch.object(stuck_mod, "mcp_server", fake_server), patch.object(
        stuck_mod, "_load_agent_report_cadences", AsyncMock(return_value={})
    ), patch.object(
        stuck_mod, "_detect_stuck_agents", _observing_detect
    ), patch("src.audit_log.audit_logger._write_entry"):
        resp = await stuck_mod.run_stuck_agent_sweep(
            {"include_pattern_detection": False},
            auto_recover=False,
        )

    payload = json.loads(resp[0].text)
    assert payload["success"] is True
    assert isinstance(captured["metadata_items"], list)
    assert len(captured["metadata_items"]) == 2
    assert isinstance(captured["monitors_map"], dict)
    assert captured["monitors_map"] is not fake_server.monitors
    assert {s["agent_id"] for s in payload["stuck_agents"]} == {
        "agent-snap-1",
        "agent-snap-2",
    }


@pytest.mark.asyncio
async def test_live_postgres_get_latest_agent_list_summaries_sql_parity(
    live_postgres_backend,
):
    import uuid
    from src.mcp_handlers.lifecycle.query import _persisted_state_metrics

    agent_id = f"summary-live-{uuid.uuid4()}"
    await live_postgres_backend.upsert_agent(agent_id, api_key="test-key")
    identity_id = await live_postgres_backend.upsert_identity(
        agent_id, api_key_hash="test-hash"
    )

    large_state_json = {
        "E": 0.68,
        "risk_score": 0.19,
        "risk_score_source": "resolved",
        "health_status": "moderate",
        "void_active": False,
        "coherence_source": "legacy_tanh_v",
        "coherence_role": "ode_control_feedback",
        "phi": 0.29,
        "verdict": "caution",
        "lambda1": 0.14,
        "E_history": [0.68] * 4000,
        "I_history": [0.79] * 4000,
        "updates_log": [{"idx": i, "note": "x" * 64} for i in range(200)],
    }
    await live_postgres_backend.record_agent_state(
        identity_id=identity_id,
        entropy=0.26,
        integrity=0.79,
        void=-0.02,
        regime="warning",
        coherence=0.52,
        state_json=large_state_json,
        risk_score=0.19,
        epistemic_class="agent_report",
    )

    full_states = await live_postgres_backend.get_all_latest_agent_states()
    scoped_summaries = await live_postgres_backend.get_latest_agent_list_summaries(
        [agent_id]
    )
    unscoped_summaries = await live_postgres_backend.get_latest_agent_list_summaries(
        None
    )

    full_by_id = {s.agent_id: s for s in full_states}
    scoped_by_id = {s.agent_id: s for s in scoped_summaries}
    unscoped_by_id = {s.agent_id: s for s in unscoped_summaries}

    assert agent_id in full_by_id
    assert agent_id in scoped_by_id
    assert agent_id in unscoped_by_id

    assert "E_history" in full_by_id[agent_id].state_json
    assert "E_history" not in scoped_by_id[agent_id].state_json
    assert "updates_log" not in scoped_by_id[agent_id].state_json
    assert "E_history" not in unscoped_by_id[agent_id].state_json

    expected = _persisted_state_metrics(full_by_id[agent_id])
    assert _persisted_state_metrics(scoped_by_id[agent_id]) == expected
    assert _persisted_state_metrics(unscoped_by_id[agent_id]) == expected

    # Verify SH1 row carrying behavioral_eisv (never-read I=0.50) and
    # eisv_telemetry.measurement.{primary,ode} + heavy derivation preserves
    # exact _persisted_state_metrics parity while stripping derivation bloat.
    from src.behavioral_state import BehavioralEISV

    sh1_agent_id = f"summary-sh1-{uuid.uuid4()}"
    await live_postgres_backend.upsert_agent(sh1_agent_id, api_key="test-key")
    sh1_identity_id = await live_postgres_backend.upsert_identity(
        sh1_agent_id, api_key_hash="test-hash-sh1"
    )
    beh = BehavioralEISV()
    beh.hold_unread = True
    for _ in range(6):
        beh.update(0.80, None, 0.16)
    sh1_state_json = {
        "E": beh.E,
        "risk_score": 0.12,
        "risk_score_source": "resolved",
        "health_status": "healthy",
        "void_active": False,
        "coherence_source": "legacy_tanh_v",
        "coherence_role": "ode_control_feedback",
        "phi": 0.30,
        "verdict": "safe",
        "lambda1": 0.15,
        "behavioral_eisv": beh.to_dict_for_persistence(),
        "eisv_telemetry": {
            "measurement": {
                "primary": {"source": "behavioral", "values": {"E": beh.E, "I": beh.I, "S": beh.S, "V": beh.V}},
                "ode": {"source": "ode_diagnostic", "values": {"E": 0.76, "I": 0.81, "S": 0.15, "V": -0.02}},
            },
            "derivation": {"inputs": {"big_window": list(range(1000))}},
        },
    }
    await live_postgres_backend.record_agent_state(
        identity_id=sh1_identity_id,
        entropy=beh.S,
        integrity=beh.I,
        void=beh.V,
        regime="STABLE",
        coherence=0.52,
        state_json=sh1_state_json,
        risk_score=0.12,
        epistemic_class="agent_report",
    )

    sh1_full = {s.agent_id: s for s in await live_postgres_backend.get_all_latest_agent_states()}[sh1_agent_id]
    sh1_scoped = (await live_postgres_backend.get_latest_agent_list_summaries([sh1_agent_id]))[0]
    assert "derivation" in sh1_full.state_json["eisv_telemetry"]
    assert "derivation" not in sh1_scoped.state_json["eisv_telemetry"]
    sh1_expected = _persisted_state_metrics(sh1_full)
    assert _persisted_state_metrics(sh1_scoped) == sh1_expected
    assert sh1_expected[1]["eisv_source"] == "behavioral"
    assert sh1_expected[1]["basin"] == "high"
    assert sh1_expected[1]["axis_readings"]["axes"]["I"]["status"] == "never_read"
