"""A database that is slow to accept connections must cost time, not the server.

2026-12-24: under heavy host load Postgres stalled up to 20s before accepting
some connections. Every attempt was cancelled at 5s or 10s and started again,
so the server sat with no connections while /health said "ok".
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from src.db import postgres_backend as pb


class SlowPool:
    """An empty pool whose next connection opens once ``accepting`` is set."""

    def __init__(self, *, size: int = 0, maximum: int = 5):
        self.size, self.maximum = size, maximum
        self.accepting = asyncio.Event()
        self.timeouts: list[float] = []
        self.released: list[object] = []

    def get_size(self):
        return self.size

    def get_idle_size(self):
        return 0

    def get_max_size(self):
        return self.maximum

    async def acquire(self, timeout=None):
        self.timeouts.append(timeout)
        await asyncio.wait_for(self.accepting.wait(), timeout)
        return object()

    async def release(self, conn):
        self.released.append(conn)


@pytest.fixture
def backend(monkeypatch):
    monkeypatch.setattr(pb, "_emit_runtime_coord_failure", lambda **kw: None)
    monkeypatch.setattr(pb, "POOL_WAIT_TIMEOUT_SECONDS", 0.02)
    return pb.PostgresBackend()


@pytest.mark.asyncio
async def test_pool_creation_outlives_the_callers_that_gave_up(backend):
    pool, calls, accepting = SlowPool(), 0, asyncio.Event()

    async def slow_create():
        nonlocal calls
        calls += 1
        await accepting.wait()
        return pool

    with patch.object(backend, "_create_pool", slow_create):
        results = await asyncio.gather(
            *(backend._ensure_pool() for _ in range(5)), return_exceptions=True
        )
        assert all(isinstance(r, ConnectionError) for r in results)
        assert backend.connect_failing_since is not None
        accepting.set()
        await backend._pool_creation
        assert await backend._ensure_pool() is pool
    assert calls == 1
    assert backend.connect_failing_since is None


@pytest.mark.asyncio
async def test_startup_waits_out_a_slow_first_connection(backend):
    """Startup exits if init() raises, so it cannot use the short caller wait."""
    class Reached(Exception):
        pass

    async def slow_create():
        await asyncio.sleep(10 * pb.POOL_WAIT_TIMEOUT_SECONDS)
        return SlowPool()

    with patch.object(backend, "_create_pool", slow_create), patch.object(
        backend, "acquire", side_effect=Reached
    ):
        with pytest.raises(Reached):
            await backend.init()
    assert backend._pool is not None


@pytest.mark.asyncio
async def test_refused_connection_marks_the_outage(backend):
    pool = backend._pool = SlowPool()

    async def refused(timeout=None):
        raise ConnectionRefusedError("stopped")

    pool.acquire = refused
    with pytest.raises(ConnectionRefusedError):
        async with backend.acquire():
            pass
    assert backend.connect_failing_since is not None
    await asyncio.gather(*backend._late_acquires)


@pytest.mark.asyncio
async def test_failed_creation_is_retried_by_the_next_caller(backend, monkeypatch):
    monkeypatch.setattr(pb, "POOL_WAIT_TIMEOUT_SECONDS", 30.0)
    pool, outcomes = SlowPool(), [ConnectionError("refused"), None]

    async def create():
        error = outcomes.pop(0)
        if error:
            raise error
        return pool

    with patch.object(backend, "_create_pool", create):
        with pytest.raises(ConnectionError, match="refused"):
            await backend._ensure_pool()
        assert await backend._ensure_pool() is pool


@pytest.mark.asyncio
async def test_close_stops_a_creation_in_progress(backend):
    async def never():
        await asyncio.sleep(60)

    with patch.object(backend, "_create_pool", never):
        with pytest.raises(ConnectionError, match="still connecting"):
            await backend._ensure_pool()
        creation = backend._pool_creation
        await backend.close()
        await asyncio.wait([creation], timeout=1)
    assert creation.cancelled()
    assert backend._pool is None


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["timeout", "cancelled"])
async def test_connection_that_arrives_late_joins_the_pool(backend, how):
    pool = backend._pool = SlowPool()

    async def use():
        async with backend.acquire(timeout=0.02 if how == "timeout" else 30):
            pytest.fail("the connection cannot be ready yet")

    task = asyncio.create_task(use())
    if how == "timeout":
        with pytest.raises(ConnectionError):
            await task
        assert backend.connect_failing_since is not None
    else:
        await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert pool.released == []
    pool.accepting.set()
    await asyncio.gather(*backend._late_acquires)
    assert len(pool.released) == 1
    assert pool.timeouts == [pb.CONNECT_ATTEMPT_TIMEOUT_SECONDS]
    assert backend.connect_failing_since is None


@pytest.mark.asyncio
async def test_full_pool_still_times_out_at_the_callers_limit(backend):
    pool = backend._pool = SlowPool(size=5, maximum=5)
    with pytest.raises(ConnectionError, match="exhausted"):
        async with backend.acquire(timeout=0.02):
            pass
    assert pool.timeouts == [0.02]
    assert not backend._late_acquires
    assert backend.connect_failing_since is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "db, overall, database",
    [
        (SimpleNamespace(_pool=SlowPool(), connect_failing_since=None), "ok", "connected"),
        (SimpleNamespace(_pool=SlowPool(), connect_failing_since=1.0), "degraded", "connect_failing"),
        (SimpleNamespace(_pool=None, connect_failing_since=None), "degraded", "no_pool"),
    ],
)
async def test_health_does_not_say_ok_without_a_database(db, overall, database):
    from src.http_routes.health import http_health

    state = SimpleNamespace(
        _http_api_server_ready_fn=lambda: True,
        _http_api_server_start_time=1.0,
        _http_api_server_version="t",
        _http_api_server_build_sha="t",
        _http_api_has_streamable_http=True,
    )
    with patch("src.db.get_db", return_value=db):
        response = await http_health(SimpleNamespace(state=state, headers={}))
    body = json.loads(response.body)
    assert response.status_code == 200
    assert (body["status"], body["database"]["status"]) == (overall, database)
