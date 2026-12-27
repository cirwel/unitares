"""File claims in the single install: src/lease_plane/file_claims.py."""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path
import shutil
import socket
import tempfile
import uuid

import httpx
import pytest
import pytest_asyncio

from src import local_install
from src.lease_plane import file_claims
from unitares_sdk.lease_plane.canonicalize import canonicalize

pytestmark = pytest.mark.asyncio

SQL = Path(__file__).resolve().parent.parent / "db" / "postgres"
BEARER = {"Authorization": f"Bearer {file_claims.DEFAULT_BEARER}"}
FILE = "file:///srv/project/login.py"
FIRST, SECOND = str(uuid.UUID(int=1)), str(uuid.UUID(int=2))


@pytest.fixture(autouse=True)
def _none_of_this_machines_settings(monkeypatch):
    for name in ("LEASE_PLANE_BEARER_TOKEN", "UNITARES_FILE_LEASES_ENABLED", "UNITARES_LEASE_PLANE_HTTP_PORT"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(scope="module")
def database_url():
    pgserver = pytest.importorskip("pixeltable_pgserver")
    # pytest's own paths are too long for a socket address.
    home = Path(tempfile.mkdtemp(prefix="uni", dir="/tmp"))
    server = pgserver.get_server(home / "database")
    try:
        local_install.prepare_database(server, SQL, home)
        yield server.get_uri(local_install.DATABASE)
    finally:
        server.cleanup()
        shutil.rmtree(home, ignore_errors=True)


@pytest_asyncio.fixture
async def pool(database_url):
    import asyncpg

    async with asyncpg.create_pool(database_url, min_size=1, max_size=8) as pool:
        await pool.execute("TRUNCATE lease_plane.surface_leases, lease_plane.lease_plane_events")
        yield pool


@pytest_asyncio.fixture
async def plugin(pool, monkeypatch):
    """The plugin's side of the conversation."""
    monkeypatch.setattr("src.db.get_db", lambda: pool)
    transport = httpx.ASGITransport(app=file_claims.build_app(file_claims.DEFAULT_BEARER))
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8788", headers=BEARER) as client:
        yield client


def _request(holder: str, **changes) -> dict:
    """What the plugin sends (scripts/file_lease_hook.py)."""
    return {
        "surface_id": FILE, "holder_agent_uuid": holder, "holder_class": "process_instance",
        "holder_kind": "remote_heartbeat", "ttl_s": 30, "holder_pid": "7",
        "intent": "claude plugin Edit", "audit_session": "s", **changes,
    }


async def _events(pool) -> list[str]:
    return [row["event_type"] for row in await pool.fetch("SELECT event_type FROM lease_plane.lease_plane_events ORDER BY ts, event_id")]


async def test_a_second_edit_of_the_same_file_waits_until_the_first_lets_go(plugin, pool):
    mine = await plugin.post("/v1/lease/acquire", json=_request(FIRST))
    assert mine.status_code == 200 and mine.json()["idempotent"] is False
    lease = mine.json()["lease"]
    assert lease["surface_id"] == file_claims.file_key(FILE) and lease["expires_at"]

    again = (await plugin.post("/v1/lease/acquire", json=_request(FIRST))).json()
    assert again["idempotent"] is True and again["lease"]["lease_id"] == lease["lease_id"]

    refused = await plugin.post("/v1/lease/acquire", json=_request(SECOND))
    assert refused.status_code == 409
    assert refused.json() | {"ok": False, "error": "held_by_other", "held_by_uuid": FIRST,
                             "blocking_lease_id": lease["lease_id"], "expires_at": lease["expires_at"]} == refused.json()
    other_file = await plugin.post("/v1/lease/acquire", json=_request(SECOND, surface_id=FILE + "x"))
    assert other_file.status_code == 200

    shown = (await plugin.get("/v1/lease/status", params={"surface_id": FILE})).json()["lease"]
    assert (shown["holder_agent_uuid"], shown["lease_id"]) == (FIRST, lease["lease_id"])
    assert (await plugin.post("/v1/lease/heartbeat", json={"lease_id": lease["lease_id"]})).json()["ok"] is True
    done = {"lease_id": lease["lease_id"], "release_reason": "normal"}
    assert (await plugin.post("/v1/lease/release", json=done)).json()["ok"] is True

    assert (await plugin.get("/v1/lease/status", params={"surface_id": FILE})).json()["lease"] is None
    for request in ("heartbeat", "release"):
        ended = await plugin.post(f"/v1/lease/{request}", json={"lease_id": lease["lease_id"]})
        assert (ended.status_code, ended.json()["error"]) == (404, "not_found")
    assert (await plugin.post("/v1/lease/acquire", json=_request(SECOND))).status_code == 200
    assert sorted(await _events(pool)) == ["acquire", "acquire", "acquire", "conflict_held_by_other", "release", "renew"]


async def test_an_edit_that_never_let_go_stops_blocking_when_its_time_is_up(plugin, pool):
    lease = (await plugin.post("/v1/lease/acquire", json=_request(FIRST))).json()["lease"]
    await pool.execute("UPDATE lease_plane.surface_leases SET expires_at = now() - interval '1 second'")
    assert (await plugin.get("/v1/lease/status", params={"surface_id": FILE})).json()["lease"] is None
    # Over is over, also before someone else takes the file.
    for request in ("heartbeat", "release"):
        assert (await plugin.post(f"/v1/lease/{request}", json={"lease_id": lease["lease_id"]})).status_code == 404
    assert (await plugin.get("/v1/lease/status", params={"surface_id": FILE})).json()["lease"] is None
    taken = await plugin.post("/v1/lease/acquire", json=_request(SECOND))
    assert taken.status_code == 200 and taken.json()["idempotent"] is False
    # The first edit comes back late: it must not touch the second one's claim.
    late = await plugin.post("/v1/lease/release", json={"lease_id": lease["lease_id"]})
    assert late.status_code == 404
    assert (await plugin.get("/v1/lease/status", params={"surface_id": FILE})).json()["lease"]["holder_agent_uuid"] == SECOND
    assert "reaped_remote_ttl" in await _events(pool)


async def test_of_many_edits_at_the_same_moment_one_gets_the_file(plugin):
    for _ in range(5):
        replies = await asyncio.gather(*(
            plugin.post("/v1/lease/acquire", json=_request(str(uuid.uuid4()))) for _ in range(12)
        ))
        assert sorted(reply.status_code for reply in replies) == [200] + [409] * 11
        winner = next(reply for reply in replies if reply.status_code == 200).json()["lease"]["lease_id"]
        assert {reply.json()["blocking_lease_id"] for reply in replies if reply.status_code == 409} == {winner}
        await plugin.post("/v1/lease/release", json={"lease_id": winner})


@pytest.mark.parametrize("change", [
    {"surface_id": None}, {"surface_id": "resident:/someone"}, {"surface_id": "file://relative.py"},
    {"surface_id": "file:///a\x00b"}, {"surface_id": "file:///" + "a" * 5000}, {"holder_agent_uuid": "me"},
    {"holder_agent_uuid": 5}, {"ttl_s": 0}, {"ttl_s": 3601}, {"ttl_s": True}, {"ttl_s": "30"},
    {"intent": 5}, {"audit_session": "a\x00"},
])
async def test_a_malformed_claim_is_refused_with_a_reason(plugin, pool, change):
    reply = await plugin.post("/v1/lease/acquire", json=_request(FIRST, **change))
    assert (reply.status_code, reply.json()["error"]) == (422, "schema_invalid") and reply.json()["detail"]
    assert await pool.fetchval("SELECT count(*) FROM lease_plane.surface_leases") == 0


async def test_what_is_not_a_request_is_refused(plugin):
    for body in (b"", b"[]", b"{", b'"x"'):
        assert (await plugin.post("/v1/lease/release", content=body)).status_code == 422
    assert (await plugin.post("/v1/lease/release", json={"lease_id": FIRST, "release_reason": "forced"})).status_code == 422
    assert (await plugin.post("/v1/lease/acquire", content=b" " * 70_000)).status_code == 413


async def test_the_plugin_sees_claims_as_on_and_strangers_are_refused(plugin):
    health = await plugin.get("/v1/health")
    # file_lease_hook.lease_status needs exactly these two to report "on".
    assert health.json()["ok"] is True and health.json()["protocol_version"].startswith("v1.")
    for headers in ({"Authorization": ""}, {"Authorization": "Bearer wrong"}, {"Authorization": "Bearer é".encode()}):
        for path in ("/v1/health", "/v1/lease/status?surface_id=" + FILE):
            reply = await plugin.get(path, headers=headers)
            assert reply.status_code == 401 and "lease" not in reply.json()


async def test_a_database_problem_says_unavailable_and_nothing_more(plugin, monkeypatch):
    def broken():
        raise RuntimeError("password=hunter2")

    monkeypatch.setattr("src.db.get_db", broken)
    transport = httpx.ASGITransport(app=file_claims.build_app("b"))
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        reply = await client.post("/v1/lease/acquire", json=_request(FIRST), headers={"Authorization": "Bearer b"})
    assert (reply.status_code, reply.json()["error"]) == (503, "service_unavailable")
    assert "hunter2" not in reply.text


async def test_one_file_has_one_name_and_it_is_the_lease_planes(tmp_path):
    (tmp_path / "Real.py").write_text("")
    (tmp_path / "link.py").symlink_to(tmp_path / "Real.py")
    names = [f"file://{tmp_path}/{name}" for name in ("Real.py", "link.py", "x/../Real.py", "not yet.py", "a?b#c.py")]
    assert [file_claims.file_key(name) for name in names] == [canonicalize(name) for name in names]
    assert len({file_claims.file_key(name) for name in names[:3]}) == 1


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


async def _health(port: int) -> int | None:
    async with httpx.AsyncClient() as client:
        with contextlib.suppress(httpx.TransportError):
            return (await client.get(f"http://127.0.0.1:{port}/v1/health", headers=BEARER)).status_code
    return None


async def _answers(port: int) -> bool:
    async with file_claims.answering():
        for _ in range(100):
            if await _health(port) == 200:
                return True
            await asyncio.sleep(0.01)
    return False


async def test_it_answers_while_the_server_runs_and_stops_with_it(monkeypatch):
    port = _free_port()
    monkeypatch.setenv("UNITARES_EMBEDDED_DATABASE", "1")
    monkeypatch.setenv("UNITARES_LEASE_PLANE_HTTP_PORT", str(port))
    assert await _answers(port)
    assert await _health(port) is None


@pytest.mark.parametrize("settings", [
    {"UNITARES_EMBEDDED_DATABASE": ""},  # Every other install has the lease plane for this.
    {"UNITARES_FILE_LEASES_ENABLED": "0"},
    {"UNITARES_LEASE_PLANE_HTTP_PORT": "not a port"},
    {"UNITARES_LEASE_PLANE_HTTP_PORT": "99999"},
    {"UNITARES_LEASE_PLANE_HTTP_PORT": "0"},
])
async def test_it_stays_silent_when_it_is_not_wanted(monkeypatch, settings):
    port = _free_port()
    for name, value in {"UNITARES_EMBEDDED_DATABASE": "1", "UNITARES_LEASE_PLANE_HTTP_PORT": str(port), **settings}.items():
        monkeypatch.setenv(name, value)
    tasks = {task.get_name() for task in asyncio.all_tasks()}
    async with file_claims.answering():
        await asyncio.sleep(0.05)
        assert await _health(port) is None
        assert {task.get_name() for task in asyncio.all_tasks()} == tasks  # Nor on any other port.


async def test_a_listener_that_cannot_be_set_up_leaves_the_server_running_and_the_port_free(monkeypatch):
    port = _free_port()
    monkeypatch.setenv("UNITARES_EMBEDDED_DATABASE", "1")
    monkeypatch.setenv("UNITARES_LEASE_PLANE_HTTP_PORT", str(port))

    def broken(bearer):
        raise RuntimeError("no app")

    monkeypatch.setattr(file_claims, "build_app", broken)
    async with file_claims.answering():
        pass
    with socket.socket() as again:
        again.bind(("127.0.0.1", port))


async def test_a_server_that_stops_at_once_leaves_the_port_free(monkeypatch):
    port = _free_port()
    monkeypatch.setenv("UNITARES_EMBEDDED_DATABASE", "1")
    monkeypatch.setenv("UNITARES_LEASE_PLANE_HTTP_PORT", str(port))
    async with file_claims.answering():
        pass
    with socket.socket() as again:
        again.bind(("127.0.0.1", port))


async def test_the_main_servers_port_is_never_taken(monkeypatch):
    port = _free_port()
    monkeypatch.setenv("UNITARES_EMBEDDED_DATABASE", "1")
    monkeypatch.setenv("UNITARES_LEASE_PLANE_HTTP_PORT", str(port))
    async with file_claims.answering(main_port=port):
        with socket.socket() as main:
            main.bind(("127.0.0.1", port))


@pytest.mark.parametrize("address", ["127.0.0.1", "0.0.0.0"])
async def test_a_port_that_something_else_has_is_left_alone(monkeypatch, address, caplog):
    monkeypatch.setenv("UNITARES_EMBEDDED_DATABASE", "1")
    with socket.socket() as other:
        other.bind((address, 0))
        other.listen()
        taken = other.getsockname()[1]
        monkeypatch.setenv("UNITARES_LEASE_PLANE_HTTP_PORT", str(taken))
        with caplog.at_level("WARNING", logger=file_claims.logger.name):
            async with file_claims.answering():
                other.settimeout(2)
                with socket.create_connection(("127.0.0.1", taken), timeout=2) as caller:
                    # The look at whether the port is free may be waiting there as well.
                    reached = [other.accept()[1] for _ in range(2)]
                    assert caller.getsockname() in reached
    assert f"port {taken} is already in use" in caplog.text
    assert "UNITARES_LEASE_PLANE_HTTP_PORT" in caplog.text


async def test_disabled_port_warnings_name_the_specific_cause(monkeypatch, caplog):
    monkeypatch.setenv("UNITARES_EMBEDDED_DATABASE", "1")

    monkeypatch.setenv("UNITARES_LEASE_PLANE_HTTP_PORT", "not-a-port")
    with caplog.at_level("WARNING", logger=file_claims.logger.name):
        async with file_claims.answering():
            pass
    assert "UNITARES_LEASE_PLANE_HTTP_PORT must be a port number (1-65535); got 'not-a-port'" in caplog.text

    caplog.clear()
    port = _free_port()
    monkeypatch.setenv("UNITARES_LEASE_PLANE_HTTP_PORT", str(port))
    with caplog.at_level("WARNING", logger=file_claims.logger.name):
        async with file_claims.answering(main_port=port):
            pass
    assert f"port {port} is used by the main server" in caplog.text

    caplog.clear()
    import errno as _errno

    class _DeniedSocket:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def settimeout(self, timeout):
            pass

        def connect_ex(self, addr):
            return _errno.ECONNREFUSED

        def setsockopt(self, *args):
            pass

        def bind(self, addr):
            raise PermissionError(_errno.EACCES, "Permission denied")

        def close(self):
            pass

    monkeypatch.setattr(file_claims.socket, "socket", _DeniedSocket)
    with caplog.at_level("WARNING", logger=file_claims.logger.name):
        async with file_claims.answering():
            pass
    assert f"could not bind port {port} (Permission denied)" in caplog.text
    assert "already in use" not in caplog.text
