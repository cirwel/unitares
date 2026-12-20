"""disconnect() must leave the calling task usable for the next client.

The transport and the MCP ``ClientSession`` each enter an anyio task group in
the caller's task during connect(). Their cancel scopes have to exit in the
reverse order they were entered. Wrapping each ``__aexit__`` in a fresh
``CancelScope(shield=True)`` put a newer scope on top of them, so they exited
out of order and their cancellation stayed pending on the caller's task: the
next client in that task died with ``CancelledError`` on its first await. That
is every second cycle of ``GovernanceAgent.run_forever()`` and every second
``run_once()`` in one process (found against Core v5.0.0, 2026-12-20).
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

import anyio
import pytest
from mcp import ClientSession

from unitares_sdk.client import GovernanceClient


class _Transport:
    """Stands in for streamable_http_client: one task group, one live child."""

    def __init__(self) -> None:
        self.closed = 0

    @asynccontextmanager
    async def __call__(self, *args, **kwargs):
        to_client, client_reads = anyio.create_memory_object_stream(16)
        client_writes, from_client = anyio.create_memory_object_stream(16)
        async with anyio.create_task_group() as tg:
            tg.start_soon(anyio.sleep_forever)  # like the transport's GET stream
            try:
                yield client_reads, client_writes, None
            finally:
                tg.cancel_scope.cancel()
                for stream in (to_client, client_reads, client_writes, from_client):
                    await stream.aclose()
                self.closed += 1


async def _connect_like_open_session(client: GovernanceClient, transport: _Transport):
    """Enter the same context managers, in the same order, as _open_session()."""
    cm = transport()
    read, write, _ = await cm.__aenter__()
    client._cm_stack.append(cm)
    session_cm = ClientSession(read, write)
    client._session = await session_cm.__aenter__()
    client._cm_stack.append(session_cm)


@pytest.mark.asyncio
async def test_sequential_clients_in_one_task_are_not_cancelled():
    transport = _Transport()
    for _ in range(3):
        client = GovernanceClient()
        await _connect_like_open_session(client, transport)
        await client.disconnect()
        # The next client's first await. A leaked cancel scope raises here.
        await asyncio.sleep(0)
        assert asyncio.current_task().cancelling() == 0
    assert transport.closed == 3


@pytest.mark.asyncio
async def test_cancelled_disconnect_still_closes_everything_then_propagates():
    """An outer timeout during cleanup must not strand a transport task group."""
    transport = _Transport()
    client = GovernanceClient()
    await _connect_like_open_session(client, transport)

    session_cm = client._cm_stack[-1]
    real_exit = session_cm.__aexit__

    async def slow_session_exit(*exc):
        await real_exit(*exc)
        await asyncio.sleep(10)  # cleanup still running when the timeout fires

    session_cm.__aexit__ = slow_session_exit  # type: ignore[method-assign]
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(client.disconnect(), 0.05)

    assert transport.closed == 1
    assert client._cm_stack == [] and client._session is None
    await asyncio.sleep(0)  # the task stays usable afterwards
