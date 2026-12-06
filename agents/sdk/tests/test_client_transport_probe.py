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


@pytest.fixture
def clean_proxies(monkeypatch):
    """No inherited proxy settings, upper or lower case, and no macOS system proxies."""
    import urllib.request

    # urllib reads every *_proxy variable (ftp_proxy too), in either case.
    for var in list(os.environ):
        if var.lower().endswith("_proxy"):
            monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(urllib.request, "getproxies", urllib.request.getproxies_environment)
    # httpx binds getproxies at import, so also blank the system lookups it falls back to.
    for name in ("getproxies_macosx_sysconf", "getproxies_registry"):
        if hasattr(urllib.request, name):
            monkeypatch.setattr(urllib.request, name, lambda: {})
    return monkeypatch


@pytest.mark.asyncio
async def test_refused_tcp_port_raises_retryable_connection_error(real_probe, clean_proxies):
    c = GovernanceClient(mcp_url=f"http://127.0.0.1:{_closed_port()}/mcp/", uds_path="")
    with pytest.raises(ConnectionError, match="not reachable"):
        await c._probe_transport()


@pytest.mark.asyncio
async def test_probe_timeout_stays_a_timeout(real_probe, clean_proxies):
    """TimeoutError subclasses OSError; it must not be relabelled ConnectionError."""

    async def never_connects(host, port, **kwargs):
        await asyncio.sleep(10)

    clean_proxies.setattr(asyncio, "open_connection", never_connects)
    c = GovernanceClient(mcp_url="http://governance.example:8767/mcp/", uds_path="")
    with pytest.raises(TimeoutError, match="did not accept a connection") as exc:
        await c._probe_transport(timeout=0.05)
    assert not isinstance(exc.value, ConnectionError)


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
async def test_probe_skipped_when_an_http_proxy_applies(real_probe, clean_proxies):
    clean_proxies.setenv("HTTP_PROXY", "http://proxy.invalid:3128")
    c = GovernanceClient(mcp_url="http://governance.example:8767/mcp/", uds_path="")
    await c._probe_transport()  # would fail to resolve if it probed directly


@pytest.mark.asyncio
async def test_probe_skipped_when_only_all_proxy_is_set(real_probe, clean_proxies):
    clean_proxies.setenv("ALL_PROXY", "http://proxy.invalid:3128")
    c = GovernanceClient(mcp_url="http://governance.example:8767/mcp/", uds_path="")
    await c._probe_transport()  # httpx would use ALL_PROXY, so no direct probe


@pytest.mark.asyncio
@pytest.mark.parametrize("no_proxy", ["*", "127.0.0.1", "127.0.0.1:{port}"])
async def test_probe_runs_when_httpx_would_bypass_the_proxy(real_probe, clean_proxies, no_proxy):
    """NO_PROXY as httpx reads it: a bypassed host is connected directly, so it is probed
    and a refused connection stays retryable."""
    port = _closed_port()
    clean_proxies.setenv("HTTP_PROXY", "http://proxy.invalid:3128")
    clean_proxies.setenv("NO_PROXY", no_proxy.format(port=port))
    c = GovernanceClient(mcp_url=f"http://127.0.0.1:{port}/mcp/", uds_path="")
    with pytest.raises(ConnectionError, match="not reachable"):
        await c._probe_transport()


@pytest.mark.asyncio
async def test_leading_dot_no_proxy_follows_httpx_not_urllib(real_probe, clean_proxies):
    """httpx matches '.example.com' against subdomains only, so the bare domain is
    proxied and must not be probed directly (urllib would say it is bypassed)."""
    clean_proxies.setenv("HTTP_PROXY", "http://proxy.invalid:3128")
    clean_proxies.setenv("NO_PROXY", ".example.com")
    c = GovernanceClient(mcp_url="http://example.com:8767/mcp/", uds_path="")
    assert await c._http_routes_direct("http") is False


@pytest.mark.asyncio
async def test_without_the_routing_hook_any_proxy_skips_the_probe(real_probe, clean_proxies):
    """If the HTTP library cannot say how it routes, fall back to the safe direction."""
    import urllib.request

    from unitares_sdk import client as client_mod

    class _NoHook:
        def __init__(self, *a, **k):
            pass

    clean_proxies.setattr(client_mod._httpx, "AsyncClient", _NoHook)
    clean_proxies.setattr(urllib.request, "getproxies", lambda: {"http": "http://sys.invalid:3128"})
    c = GovernanceClient(mcp_url="http://governance.example:8767/mcp/", uds_path="")
    assert await c._http_routes_direct("http") is False
    await c._probe_transport()


@pytest.mark.asyncio
async def test_tcp_probe_uses_happy_eyeballs(real_probe, clean_proxies):
    """httpx falls back across a host's addresses; the probe must not be stricter."""
    seen = {}

    async def fake_open_connection(host, port, **kwargs):
        seen.update(kwargs)
        raise ConnectionRefusedError("refused")

    clean_proxies.setattr(asyncio, "open_connection", fake_open_connection)
    c = GovernanceClient(mcp_url="http://governance.example:8767/mcp/", uds_path="")
    with pytest.raises(ConnectionError):
        await c._probe_transport()
    assert seen.get("happy_eyeballs_delay") is not None


@pytest.mark.asyncio
async def test_probe_and_handshake_share_one_connect_timeout(monkeypatch):
    """A slow probe leaves the handshake only what is left of connect_timeout."""
    import time as _time
    from unittest.mock import AsyncMock, MagicMock

    c = GovernanceClient(connect_timeout=0.3)

    async def slow_probe(self, timeout=None):
        await asyncio.sleep(0.25)

    monkeypatch.setattr(GovernanceClient, "_probe_transport", slow_probe)
    fake_cm = MagicMock()
    fake_cm.__aenter__ = AsyncMock(return_value=(MagicMock(), MagicMock(), None))
    fake_cm.__aexit__ = AsyncMock(return_value=None)
    monkeypatch.setattr("unitares_sdk.client.streamable_http_client", lambda *a, **k: fake_cm)
    hanging = MagicMock()

    async def hang():
        await asyncio.sleep(10)

    hanging.initialize = hang
    session_cm = MagicMock()
    session_cm.__aenter__ = AsyncMock(return_value=hanging)
    session_cm.__aexit__ = AsyncMock(return_value=None)
    monkeypatch.setattr("unitares_sdk.client.ClientSession", lambda *a, **k: session_cm)

    t0 = _time.monotonic()
    with pytest.raises(TimeoutError):
        await c._open_session()
    assert _time.monotonic() - t0 < 0.5, "probe and handshake each got a full connect_timeout"
    await c.disconnect()


@pytest.mark.asyncio
async def test_connect_retries_a_missing_socket_then_raises_connection_error(real_probe, short_tmp):
    """End to end through connect(): every attempt is used, and the error is not a CancelledError."""
    c = GovernanceClient(
        uds_path=os.path.join(short_tmp, "absent.sock"), connect_retries=2, retry_delay=0,
    )
    calls = {"n": 0}
    real = GovernanceClient._probe_transport

    async def counting(self, timeout=None):
        calls["n"] += 1
        await real(self, timeout=timeout)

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

    async def probe_then_start(self, timeout=None):
        attempts["n"] += 1
        try:
            await real(self, timeout=timeout)
        except ConnectionError:
            if not servers:
                servers.append(await asyncio.start_unix_server(lambda r, w: w.close(), path=path))
            raise

    c._probe_transport = probe_then_start.__get__(c)

    async def open_session_probe_only(self):
        await self._probe_transport(timeout=self.connect_timeout)

    monkeypatch.setattr(GovernanceClient, "_open_session", open_session_probe_only)
    try:
        await c.connect()
        assert attempts["n"] == 2
    finally:
        for s in servers:
            s.close()
            await s.wait_closed()
