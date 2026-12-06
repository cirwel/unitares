"""connect() must retry when nothing is listening yet.

Under mcp 2.x a refused connection never reaches connect() as a ConnectError:
the transport's task group cancels the pending initialize(), so connect() saw a
CancelledError within milliseconds and gave up without using connect_retries
(seen 2026-12-05: a daily job started at login before the governance socket
existed). GovernanceClient._probe_transport turns "nothing listening" into a
retryable ConnectionError before the handshake starts.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import socket
import tempfile

import pytest

from unitares_sdk.client import GovernanceClient


def _closed_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.fixture
def short_tmp():
    # AF_UNIX paths are limited to ~104 bytes on macOS; pytest's tmp_path is often longer.
    d = tempfile.mkdtemp(prefix="sdkp", dir="/tmp")
    yield d
    shutil.rmtree(d, ignore_errors=True)


@pytest.mark.asyncio
async def test_missing_uds_socket_raises_retryable_connection_error(real_probe, short_tmp):
    c = GovernanceClient(uds_path=os.path.join(short_tmp, "absent.sock"))
    with pytest.raises(ConnectionError, match="not reachable"):
        await c._probe_transport()


@pytest.mark.asyncio
async def test_refused_tcp_port_raises_retryable_connection_error(real_probe, monkeypatch):
    for var in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(var, raising=False)
    c = GovernanceClient(mcp_url=f"http://127.0.0.1:{_closed_port()}/mcp/", uds_path="")
    with pytest.raises(ConnectionError, match="not reachable"):
        await c._probe_transport()


@pytest.mark.asyncio
async def test_listening_uds_socket_passes_probe(real_probe, short_tmp):
    path = os.path.join(short_tmp, "gov.sock")
    accepted = asyncio.Event()

    async def on_conn(reader, writer):
        accepted.set()
        writer.close()

    server = await asyncio.start_unix_server(on_conn, path=path)
    try:
        await GovernanceClient(uds_path=path)._probe_transport()
        await asyncio.wait_for(accepted.wait(), 2)
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_probe_skipped_when_an_http_proxy_applies(real_probe, monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid:3128")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    c = GovernanceClient(mcp_url="http://governance.example:8767/mcp/", uds_path="")
    await c._probe_transport()  # would fail to resolve if it probed directly


@pytest.mark.asyncio
async def test_probe_skipped_when_only_all_proxy_is_set(real_probe, monkeypatch):
    for var in ("HTTP_PROXY", "http_proxy", "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("ALL_PROXY", "socks5://proxy.invalid:1080")
    c = GovernanceClient(mcp_url="http://governance.example:8767/mcp/", uds_path="")
    await c._probe_transport()  # httpx would use ALL_PROXY, so no direct probe


@pytest.mark.asyncio
async def test_probe_runs_when_no_proxy_bypasses_the_host(real_probe, monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid:3128")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    c = GovernanceClient(mcp_url=f"http://127.0.0.1:{_closed_port()}/mcp/", uds_path="")
    with pytest.raises(ConnectionError, match="not reachable"):
        await c._probe_transport()


@pytest.mark.asyncio
async def test_connect_retries_a_missing_socket_then_raises_connection_error(real_probe, short_tmp):
    """End to end through connect(): every attempt is used, and the error is not a CancelledError."""
    c = GovernanceClient(
        uds_path=os.path.join(short_tmp, "absent.sock"), connect_retries=2, retry_delay=0,
    )
    calls = {"n": 0}
    real = GovernanceClient._probe_transport

    async def counting(self):
        calls["n"] += 1
        await real(self)

    c._probe_transport = counting.__get__(c)
    with pytest.raises(ConnectionError):
        await c.connect()
    assert calls["n"] == 3


@pytest.mark.asyncio
async def test_connect_succeeds_once_the_socket_appears(real_probe, short_tmp, monkeypatch):
    """A server that comes up between attempts is reached on the retry."""
    path = os.path.join(short_tmp, "late.sock")
    c = GovernanceClient(uds_path=path, connect_retries=3, retry_delay=0)
    servers = []
    attempts = {"n": 0}
    real = GovernanceClient._probe_transport

    async def probe_then_start(self):
        attempts["n"] += 1
        try:
            await real(self)
        except ConnectionError:
            if not servers:
                servers.append(await asyncio.start_unix_server(lambda r, w: w.close(), path=path))
            raise

    c._probe_transport = probe_then_start.__get__(c)

    async def open_session_probe_only(self):
        await self._probe_transport()

    monkeypatch.setattr(GovernanceClient, "_open_session", open_session_probe_only)
    try:
        await c.connect()
        assert attempts["n"] == 2
    finally:
        for s in servers:
            s.close()
            await s.wait_closed()
