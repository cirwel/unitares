"""file_claim: src/agent_file_claims.py and its handlers."""

from __future__ import annotations

import asyncio
import json
import uuid

import pytest
import pytest_asyncio

from src import agent_file_claims as claims
from src.mcp_handlers.support import file_claim as tool
from tests.no_live_redis import no_live_redis  # noqa: F401

FILE = "/srv/project/login.py"
OTHER = "/srv/project/other.py"
AMY, BO = str(uuid.UUID(int=11)), str(uuid.UUID(int=12))


# --- names --------------------------------------------------------------------


@pytest.mark.parametrize("given, name", [
    ("/srv/project/login.py", FILE),
    ("//srv/project/./x/../login.py", FILE),
    ("/srv/Project/login.py", "/srv/Project/login.py"),
    ("C:/Work/App.py", "c:\\work\\app.py"),
])
def test_one_name_for_one_spelling(given, name):
    assert claims.normalize_path(given) == name


@pytest.mark.parametrize("given", [
    "", "  ", None, 3, "login.py", "../login.py", "~/login.py", "/", "/srv/project/", "C:\\", "C:login.py",
    "/srv/a\nb.py", "/srv/a\x00.py", "/srv/\udcff.py", "/" + "a" * claims.MAX_PATH_BYTES,
])
def test_what_is_not_a_file_path_is_refused(given):
    with pytest.raises(ValueError):
        claims.normalize_path(given)


def test_a_list_is_required_and_bounded():
    for given in (None, [], FILE, [f"/srv/{n}" for n in range(claims.MAX_PATHS + 1)]):
        with pytest.raises(ValueError):
            claims.normalize_paths(given)
    assert claims.normalize_paths([OTHER, FILE, FILE]) == [FILE, OTHER]


# --- the tool, against PostgreSQL ---------------------------------------------


@pytest_asyncio.fixture
async def database(live_postgres_backend, monkeypatch):
    async with live_postgres_backend.acquire() as conn:
        await conn.execute("TRUNCATE core.file_claims")
    monkeypatch.setattr("src.db.get_db", lambda: live_postgres_backend)
    existing = asyncio.all_tasks()
    yield live_postgres_backend
    # HTTP dispatch schedules audit.tool_usage writes on this test's loop.
    # Let them commit before backend teardown, or the next fixture's
    # TRUNCATE can block on a connection left holding a row-exclusive lock.
    await asyncio.gather(*(task for task in asyncio.all_tasks() - existing
                           if task.get_name() == "persist_tool_usage"))


@pytest.fixture
def call(monkeypatch):
    """Call an action as an agent, in a session, with or without proof."""
    async def _call(action, agent=AMY, *, session="one", proof="caller_asserted", **arguments):
        monkeypatch.setattr(tool, "get_context_agent_id", lambda: agent)
        monkeypatch.setattr(tool, "get_session_proof_origin", lambda: proof)
        monkeypatch.setattr(tool, "get_context_client_session_id", lambda: session)
        handler = {
            "claim": tool.handle_claim_files, "check": tool.handle_check_file_claims,
            "release": tool.handle_release_file_claims,
        }[action]
        return json.loads((await handler(arguments))[0].text)
    return _call


async def _claim(call, agent=AMY, paths=(FILE,), **changes):
    return await call("claim", agent, paths=list(paths), reason=changes.pop("reason", "fixing login"), **changes)


async def _expire(database, path):
    async with database.acquire() as conn:
        await conn.execute(
            "UPDATE core.file_claims SET expires_at = clock_timestamp() - interval '1 second' WHERE path = $1", path)


@pytest.mark.asyncio
async def test_others_see_who_has_a_file_and_why(database, call):
    assert (await _claim(call, work="#12"))["claimed"] is True
    seen = (await call("check", BO, paths=[FILE]))["claims"]
    assert [(c["path"], c["holder"]["uuid"], c["reason"], c["work"], c["yours"]) for c in seen] == [
        (FILE, AMY, "fixing login", "#12", False)]
    assert (await call("check", AMY))["claims"][0]["yours"] is True
    assert len((await call("check", BO, work="#12"))["claims"]) == 1
    assert (await call("check", BO, work="#13"))["claims"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("work", ["demo/project#42", "demo/project//login.py"])
async def test_other_checkout_is_advisory_and_never_overridden(database, call, work):
    third = "/checkout-b/login.py"
    assert (await _claim(call, paths=[FILE, OTHER], work=work))["claimed"]
    assert (await call("check", BO, paths=[third]))["claims"] == []
    related = await _claim(call, BO, [third], work=work, override=True)
    assert related["claimed"] and related["overridden"] == []
    assert not related["has_more_related"]
    match, = related["related_claims"]
    assert match["holder"]["uuid"] == AMY and not match["yours"]
    assert match["work"] == work and match["reason"] == "fixing login"
    assert len((await call("check", BO, work=work))["claims"]) == 3
    assert "related_claims" not in await _claim(call, BO, [third], work="different/project#42")
    await _expire(database, FILE)
    await call("release", AMY, paths=[OTHER])
    assert "related_claims" not in await _claim(call, BO, [third], work=work)


@pytest.mark.asyncio
async def test_simultaneous_work_label_claims_both_succeed_and_one_sees_the_other(database):
    async def attempt(agent, path):
        async with database.acquire() as conn:
            return await claims.claim(conn, paths=[path], holder=agent, session=None, reason="r",
                                      work="demo/project#42", ttl_minutes=30, override=False)

    results = await asyncio.gather(attempt(AMY, FILE), attempt(BO, OTHER))
    assert all(r["claimed"] for r in results)
    assert sorted(len(r["related"]) for r in results) == [0, 1]


@pytest.mark.asyncio
async def test_advice_is_bounded_and_exact_check_can_expand_it(database, call):
    for i in range(5):
        result = await _claim(call, str(uuid.UUID(int=100+i)), [f"/{i}/file"], work="demo/project#42")
    assert len(result["related_claims"]) == 3 and result["has_more_related"]
    assert len((await call("check", AMY, work="demo/project#42"))["claims"]) == 5


@pytest.mark.asyncio
async def test_a_conflict_claims_nothing_and_says_who(database, call):
    await _claim(call)
    refused = await _claim(call, BO, [OTHER, FILE])
    assert refused["claimed"] is False
    assert [c["holder"]["uuid"] for c in refused["conflicts"]] == [AMY]
    assert (await call("check", BO, paths=[OTHER]))["claims"] == []


@pytest.mark.asyncio
async def test_two_agents_at_once_one_succeeds(live_postgres_backend, database):
    async def attempt(agent, paths):
        async with database.acquire() as conn:
            return await claims.claim(conn, paths=paths, holder=agent, session=None, reason="r",
                                      work=None, ttl_minutes=30, override=False)

    for turn in range(15):
        paths = claims.normalize_paths([f"/srv/{turn}/{n}.py" for n in range(4)])
        results = await asyncio.gather(attempt(AMY, paths), attempt(BO, paths[1:]))
        assert sorted(r["claimed"] for r in results) == [False, True]


@pytest.mark.asyncio
async def test_claiming_again_extends_only_your_own(database, call):
    first = await _claim(call, ttl_minutes=10)
    again = await _claim(call, ttl_minutes=60, reason="still on it")
    assert again["expires_at"] > first["expires_at"]
    shown = (await call("check", AMY))["claims"]
    assert len(shown) == 1 and shown[0]["reason"] == "still on it"


@pytest.mark.asyncio
async def test_an_expired_claim_stops_nobody(database, call):
    await _claim(call)
    await _expire(database, FILE)
    assert (await call("check", BO, paths=[FILE]))["claims"] == []
    assert (await call("release", AMY, paths=[FILE]))["not_held"] == [FILE]
    result = await _claim(call, BO)
    assert result["claimed"] is True and result["overridden"] == []


@pytest.mark.asyncio
async def test_override_is_recorded(database, call):
    await _claim(call)
    result = await _claim(call, BO, override=True)
    assert result["claimed"] and [c["holder"]["uuid"] for c in result["overridden"]] == [AMY]
    async with database.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM core.file_claims WHERE holder_id = $1", AMY)
    assert (row["release_reason"], row["overridden_by"]) == ("overridden", BO)


@pytest.mark.asyncio
async def test_release_ends_only_your_own(database, call):
    await _claim(call)
    assert (await call("release", BO, paths=[FILE]))["not_held"] == [FILE]
    assert (await call("release", BO, all=True))["released"] == []
    assert (await call("release", AMY, paths=[FILE]))["released"] == [FILE]
    assert (await _claim(call, BO))["claimed"] is True


@pytest.mark.asyncio
async def test_release_all_keeps_another_sessions_claims(database, call):
    await _claim(call, session="one")
    await _claim(call, paths=[OTHER], session="two")
    assert (await call("release", AMY, session="one", all=True))["released"] == [FILE]
    assert [c["path"] for c in (await call("check", AMY))["claims"]] == [OTHER]


@pytest.mark.asyncio
async def test_release_all_needs_a_session(database, call):
    await _claim(call, session=None)
    assert (await call("release", AMY, session=None, all=True))["error_code"] == "SESSION_REQUIRED"
    assert (await call("release", AMY, session="one", all=True))["released"] == []
    assert (await call("release", AMY, session=None, paths=[FILE]))["released"] == [FILE]


@pytest.mark.asyncio
@pytest.mark.parametrize("proof", ["server_inferred", None])
async def test_without_proof_only_a_named_path_is_answered(database, call, proof):
    await _claim(call)
    for action, arguments in (
        ("claim", {"paths": [OTHER], "reason": "r"}), ("release", {"all": True}),
        ("check", {}), ("check", {"work": "#12"}), ("check", {"paths": [FILE], "work": "#12"}),
    ):
        reply = await call(action, BO, proof=proof, **arguments)
        assert reply["success"] is False and AMY not in json.dumps(reply)
    reply = await call("check", BO, proof=proof, paths=[FILE])
    assert set(reply["claims"][0]) == {"path", "expires_at"}
    assert "fixing login" not in json.dumps(reply) and AMY not in json.dumps(reply)


@pytest.mark.asyncio
async def test_the_session_id_is_not_stored_or_shown(database, call):
    await _claim(call, session="secret-session")
    async with database.acquire() as conn:
        assert "secret-session" not in str(dict(await conn.fetchrow("SELECT * FROM core.file_claims")))
    assert "session" not in (await call("check", BO, paths=[FILE]))["claims"][0]


@pytest.mark.asyncio
async def test_missing_arguments_are_explained(call):
    for action, arguments in (
        ("claim", {"paths": [FILE]}), ("claim", {"paths": [FILE], "reason": " "}),
        ("claim", {"reason": "r"}), ("claim", {"paths": ["login.py"], "reason": "r"}),
        ("release", {}), ("release", {"paths": [FILE], "all": True}), ("check", {"paths": []}),
    ):
        assert (await call(action, AMY, **arguments))["success"] is False


class _Broken:
    def __init__(self, error):
        self.error = error

    def acquire(self):
        raise self.error


@pytest.mark.asyncio
async def test_a_failure_never_reads_as_unclaimed(call, monkeypatch):
    class UndefinedTableError(Exception):
        pass

    for error, code in ((UndefinedTableError(), "FILE_CLAIMS_UNAVAILABLE"), (OSError("down"), "FILE_CLAIMS_ERROR")):
        monkeypatch.setattr("src.db.get_db", lambda error=error: _Broken(error))
        for action, arguments in (("check", {}), ("claim", {"paths": [FILE], "reason": "r"}), ("release", {"all": True})):
            reply = await call(action, AMY, **arguments)
            assert reply["success"] is False and reply["error_code"] == code and "claims" not in reply


# --- through the server's dispatch --------------------------------------------


@pytest.fixture
def send(database, monkeypatch, no_live_redis):
    """Call the registered tool through the real identity and validation steps.

    Only the lookup of which agent a session belongs to is replaced.
    """
    from unittest.mock import AsyncMock

    import src.mcp_handlers as handlers
    from src.mcp_handlers.context import SessionSignals, reset_session_signals, set_session_signals
    from src.mcp_handlers.middleware import identity_step

    monkeypatch.setenv("STRICT_IDENTITY_REQUIRED", "true")
    monkeypatch.setattr(identity_step, "_transport_identity_cache", {})
    monkeypatch.setattr(identity_step, "_load_binding_from_redis", AsyncMock(return_value=None))
    monkeypatch.setattr("src.mcp_handlers.identity.session.lookup_onboard_pin", AsyncMock(return_value=None))
    monkeypatch.setattr(
        "src.mcp_handlers.identity.handlers.resolve_session_identity",
        AsyncMock(return_value={"agent_uuid": AMY, "created": False, "persisted": False, "source": "session_binding"}),
    )

    # A background audit write that outlives its test breaks whichever file runs next.
    monkeypatch.setattr("src.audit_log._spawn_pg_audit_task", lambda loop, coro: coro.close())

    async def _send(arguments, *, tool_name="file_claim", **headers):
        token = set_session_signals(SessionSignals(
            ip_ua_fingerprint="127.0.0.1:abc", user_agent="x", transport="mcp", **headers))
        try:
            return json.loads((await handlers.dispatch_tool(tool_name, dict(arguments)))[0].text)
        finally:
            reset_session_signals(token)
    return _send


SESSION = {"client_session_id": "agent-00000000-000"}


@pytest.mark.asyncio
@pytest.mark.usefixtures("first_party_tool_surface")
async def test_two_mcp_clients_discover_work_before_editing(send, monkeypatch):
    from tests.test_mcp_full_mount import _mounted_mcp_app, _open_mcp_session

    async def resolve(key, **kwargs):
        return {"agent_uuid": BO if "second" in key else AMY, "created": False,
                "persisted": False, "source": "session_binding"}

    monkeypatch.setattr("src.mcp_handlers.identity.handlers.resolve_session_identity", resolve)
    monkeypatch.delenv("UNITARES_MCP_BEARER_TOKENS", raising=False)
    async with _mounted_mcp_app() as app, _open_mcp_session(app, "/mcp/") as a, _open_mcp_session(app, "/mcp/") as b:
        await a.initialize()
        await b.initialize()
        listed = {t.name: t for t in (await b.list_tools()).tools}
        assert "without paths" in listed["file_claim"].description

        async def invoke(client, **args):
            sid = "agent-second-002" if client is b else "agent-first-001"
            reply = await client.call_tool("file_claim", {"client_session_id": sid, **args})
            return json.loads(reply.content[0].text)

        assert (await invoke(a, action="claim", paths=[FILE], reason="fix login"))["claimed"]
        assert not (await invoke(b, paths=["/elsewhere/login.py"]))["claims"]
        match, = (await invoke(b))["claims"]
        assert not match["yours"] and match["reason"] == "fix login"
        label = "demo/project//login.py"
        await invoke(a, action="claim", paths=[FILE], reason="fix login", work=label)
        reply = await invoke(b, action="claim", paths=["/elsewhere/login.py"], reason="test login", work=label)
        assert reply["claimed"] and reply["related_claims"][0]["path"] == FILE
        assert (await invoke(a, action="release", all=True))["released"] == [FILE]


@pytest.mark.asyncio
async def test_dispatch_holder_is_the_proven_agent(send):
    made = await send({"action": "claim", "paths": [FILE], "reason": "r", "ttl_minutes": "45", **SESSION})
    assert made["success"] is True and made["claimed"] is True, made
    seen = await send({**SESSION})
    assert [c["holder"]["uuid"] for c in seen["claims"]] == [AMY]
    ended = await send({"action": "release", "all": "true", **SESSION})
    assert ended["released"] == [FILE]


def _assert_centralized_identity_refusal(reply: dict) -> None:
    """Assert the canonical #425 strict refusal emitted by the centralized gate."""
    from src.mcp_handlers.identity_bootstrap import identity_refusal_status

    assert reply.get("refused") is True, reply
    assert identity_refusal_status(reply) == "identity_required", reply
    assert "claimed" not in reply and "released" not in reply and "claims" not in reply


@pytest.mark.asyncio
async def test_dispatch_without_proof(database, send):
    await send({"action": "claim", "paths": [FILE], "reason": "private words", **SESSION})
    for arguments in ({"action": "claim", "paths": [OTHER], "reason": "r"}, {"action": "release", "all": True}):
        reply = await send(arguments)
        _assert_centralized_identity_refusal(reply)
        assert "private words" not in json.dumps(reply)
    unfiltered = await send({})
    assert unfiltered.get("success") is False and unfiltered.get("error_code") == "IDENTITY_REQUIRED", unfiltered
    assert "private words" not in json.dumps(unfiltered)
    async with database.acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM core.file_claims WHERE path = $1", OTHER) == 0
        assert await conn.fetchval(
            "SELECT count(*) FROM core.file_claims WHERE path = $1 AND released_at IS NULL", FILE
        ) == 1
    named = await send({"paths": [FILE]})
    assert named["success"] is True and set(named["claims"][0]) == {"path", "expires_at"}
    assert "private words" not in json.dumps(named)


@pytest.mark.asyncio
async def test_dispatch_reads_false_as_false(send, database):
    async with database.acquire() as conn:
        await claims.claim(conn, paths=[FILE], holder=BO, session=None, reason="r", work=None,
                           ttl_minutes=30, override=False)
    reply = await send({"action": "claim", "paths": [FILE], "reason": "r", "override": "false", **SESSION})
    assert reply["claimed"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [{"ttl_minutes": 0}, {"ttl_minutes": 241}, {"reason": "x" * 301}])
async def test_dispatch_enforces_the_limits(send, bad):
    reply = await send({"action": "claim", "paths": [FILE], "reason": "r", **SESSION, **bad})
    assert reply.get("success") is not True and "claimed" not in reply


@pytest.mark.asyncio
async def test_dispatch_before_the_migration(send, database):
    async with database.acquire() as conn:
        await conn.execute("ALTER TABLE core.file_claims RENAME TO file_claims_away")
    try:
        reply = await send({"action": "claim", "paths": [FILE], "reason": "r", **SESSION})
    finally:
        async with database.acquire() as conn:
            await conn.execute("ALTER TABLE core.file_claims_away RENAME TO file_claims")
    assert reply["error_code"] == "FILE_CLAIMS_UNAVAILABLE", reply


# --- the read an edit hook makes ----------------------------------------------


@pytest.fixture
def hook_read(send, monkeypatch):
    import httpx
    from starlette.applications import Starlette
    from starlette.routing import Route

    from src.http_routes import access, file_claims
    from src.services import http_tool_service

    recorded = []
    monkeypatch.setattr(http_tool_service, "record_tool_usage", lambda **row: recorded.append(row))
    monkeypatch.setattr("src.pattern_tracker.get_pattern_tracker", lambda: recorded.append("activity"))
    monkeypatch.setattr(access, "_check_http_auth", lambda *a, **k: True)
    app = Starlette(routes=[Route("/v1/file-claims/check", file_claims.http_check_file_claims, methods=["POST"])])

    async def _read(body):
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            answer = await client.post("/v1/file-claims/check", json=body)
        assert recorded == [], "a hook's read is not the agent's choice"
        return answer.status_code, answer.json()
    return _read


async def _bo_claims(database):
    async with database.acquire() as conn:
        await claims.claim(conn, paths=[FILE], holder=BO, session=None, reason="fixing login",
                           work=None, ttl_minutes=30, override=False)


@pytest.mark.asyncio
async def test_dashboard_counts_and_protected_details(database, monkeypatch):
    from starlette.requests import Request
    from src.http_routes import access, file_claims

    async def get():
        response = await file_claims.http_active_file_claims(request)
        assert response.headers["cache-control"] == "no-store"
        return json.loads(response.body)

    await _bo_claims(database)
    request = Request({"type": "http", "method": "GET", "headers": []})
    monkeypatch.setattr(access, "_check_http_auth", lambda *a, **k: False)
    assert (await file_claims.http_active_file_claims(request)).status_code == 401
    monkeypatch.setattr(access, "_check_http_auth", lambda *a, **k: True)
    assert await get() == {"totals": {"files": 1, "holders": 1}}
    monkeypatch.setenv("UNITARES_OPERATOR_TOKENS", "test-operator")
    request = Request({**request.scope, "headers": [(b"x-unitares-operator", b"invalid")]})
    assert await get() == {"totals": {"files": 1, "holders": 1}}
    request = Request({**request.scope, "headers": [(b"x-unitares-operator", b"test-operator")]})
    details = await get()
    assert details["has_more"] is False
    row, = details["claims"]
    assert set(row) == {"holder", "path", "reason", "work", "expires_at"}
    assert row["holder"] == BO and row["path"] == FILE
    request = Request({"type": "http", "method": "GET", "headers": []})
    request.state.dashboard_session = {"session_hash": b"test"}
    assert await get() == details
    async with database.acquire() as conn:
        rows, _ = await claims.active(conn)

    async def same_name(_conn):
        return [dict(rows[0], holder_name="Dev", holder_id=f"{prefix}-0000-4000-8000-000000000000")
                for prefix in ("aaaaaaaa", "bbbbbbbb")], True

    with monkeypatch.context() as patch:
        patch.setattr(claims, "active", same_name)
        page = await get()
        assert page["has_more"] is True
        assert [r["holder"] for r in page["claims"]] == ["Dev (aaaaaaaa)", "Dev (bbbbbbbb)"]
    await _expire(database, FILE)
    assert (await get())["claims"] == []
    monkeypatch.setattr("src.db.get_db", lambda: _Broken(OSError("outage")))
    assert (await file_claims.http_active_file_claims(request)).status_code == 503


@pytest.mark.asyncio
async def test_a_hook_with_its_session_sees_holder_and_reason(database, hook_read):
    await _bo_claims(database)
    status, body = await hook_read({"paths": [FILE], **SESSION})
    (shown,) = body["result"]["claims"]
    assert status == 200 and body["success"]
    assert (shown["holder"]["uuid"], shown["yours"], shown["reason"]) == (BO, False, "fixing login")


@pytest.mark.asyncio
async def test_a_hook_without_a_session_sees_only_that_it_is_claimed(database, hook_read):
    await _bo_claims(database)
    _, body = await hook_read({"paths": [FILE]})
    assert [set(claim) for claim in body["result"]["claims"]] == [{"path", "expires_at"}]


@pytest.mark.asyncio
async def test_a_hook_read_can_only_read(database, hook_read):
    await hook_read({"paths": [FILE], "action": "claim", "reason": "x", **SESSION})
    async with database.acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM core.file_claims") == 0


@pytest.mark.asyncio
async def test_a_hook_read_refuses_what_is_not_a_file_path(hook_read):
    for paths in ([], [3], ["x.py"], [f"/srv/{n}" for n in range(claims.MAX_PATHS + 1)]):
        assert (await hook_read({"paths": paths, **SESSION}))[1]["result"]["error_code"] == "INVALID_PATHS"


@pytest.mark.parametrize("body", [[], {}, {"paths": FILE}, {"paths": None}])
@pytest.mark.asyncio
async def test_a_hook_read_without_paths_is_refused(hook_read, body):
    assert (await hook_read(body))[0] == 422


@pytest.mark.asyncio
async def test_a_hook_read_needs_the_servers_credential(hook_read, monkeypatch):
    from src.http_routes import access

    monkeypatch.setattr(access, "_check_http_auth", lambda *a, **k: False)
    assert (await hook_read({"paths": [FILE]}))[0] == 401


def test_health_and_the_app_agree_on_the_route():
    """The plugin suggests claims at session start only if /health lists this."""
    import inspect

    from src import http_api
    from src.http_routes import health

    assert '"check_file_claims": "POST /v1/file-claims/check"' in inspect.getsource(health)
    assert 'Route("/v1/file-claims/check", http_check_file_claims, methods=["POST"])' in inspect.getsource(http_api)


# --- found in review ----------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("everything", [True, False])
async def test_a_release_waits_for_a_claim_in_progress(live_postgres_backend, database, everything):
    """Without the lock, a release could land inside another agent's override."""
    async with live_postgres_backend.acquire() as conn:
        await claims.claim(conn, paths=[FILE], holder=AMY, session="s", reason="r", work=None,
                           ttl_minutes=30, override=False)

    async def _release():
        async with live_postgres_backend.acquire() as conn:
            return await claims.release(conn, holder=AMY, paths=None if everything else [FILE], session="s")

    async with live_postgres_backend.acquire() as conn:
        async with conn.transaction():
            await claims._lock(conn, [FILE])
            waiting = asyncio.create_task(_release())
            await asyncio.sleep(0.3)
            assert not waiting.done()
            await conn.execute(
                """UPDATE core.file_claims SET released_at = clock_timestamp(), release_reason = 'overridden',
                   overridden_by = $1 WHERE released_at IS NULL""", BO)
    assert await waiting == [], "the override stands"


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", [{}, {"agent_id": AMY}, {"client_session_id": None}])
async def test_a_header_that_names_a_client_is_not_proof(database, send, monkeypatch, extra):
    """X-Client-Id names an application, which several agents may share."""
    import httpx
    from starlette.applications import Starlette
    from starlette.routing import Route

    from src.http_routes import access, tools

    monkeypatch.setattr(access, "_check_http_auth", lambda *a, **k: True)
    await _bo_claims(database)
    app = Starlette(routes=[Route("/v1/tools/call", tools.http_call_tool, methods=["POST"])])

    async def _post(arguments):
        async def with_name(scope, receive, send_):
            scope.setdefault("state", {})["_http_api_mcp_server_name"] = "unitares"
            await app(scope, receive, send_)
        transport = httpx.ASGITransport(app=with_name, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            answer = await client.post("/v1/tools/call", headers={"X-Client-Id": "some-app"},
                                       json={"name": "file_claim", "arguments": arguments})
        assert answer.status_code == 200, answer.text
        return answer.json()["result"]

    assert (await _post({"action": "check", **extra}))["error_code"] == "IDENTITY_REQUIRED"
    (shown,) = (await _post({"action": "check", "paths": [FILE], **extra}))["claims"]
    assert set(shown) == {"path", "expires_at"}
    refused = await _post({"action": "claim", "paths": [OTHER], "reason": "r", **extra})
    assert refused["success"] is False and "claimed" not in refused
    async with database.acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM core.file_claims WHERE path = $1", OTHER) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("header", ["mcp_session_id", "x_client_id"])
async def test_a_shared_connection_is_not_proof_over_mcp(database, send, header):
    """Agents on one connection share it: each must send its own session."""
    await _bo_claims(database)
    shared = {header: "shared"}
    claim_reply = await send({"action": "claim", "paths": [OTHER], "reason": "r"}, **shared)
    release_reply = await send({"action": "release", "paths": [FILE]}, **shared)
    if header == "mcp_session_id":
        _assert_centralized_identity_refusal(claim_reply)
        _assert_centralized_identity_refusal(release_reply)
        assert (claim_reply.get("surface_context") or {}).get("proof_origin") == "connection_scoped"
        assert (release_reply.get("surface_context") or {}).get("proof_origin") == "connection_scoped"
    else:
        assert claim_reply["success"] is False and claim_reply["error_code"] == "IDENTITY_REQUIRED", claim_reply
        assert release_reply["success"] is False and release_reply["error_code"] == "IDENTITY_REQUIRED", release_reply
    async with database.acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM core.file_claims WHERE path = $1", OTHER) == 0
        assert await conn.fetchval(
            "SELECT count(*) FROM core.file_claims WHERE path = $1 AND released_at IS NULL", FILE
        ) == 1
    checked = await send({"action": "check", "paths": [FILE]}, **shared)
    assert BO not in json.dumps(checked) and "fixing login" not in json.dumps(checked)
    assert [set(claim) for claim in checked["claims"]] == [{"path", "expires_at"}]
    own = await send({"action": "claim", "paths": [OTHER], "reason": "r", **SESSION}, **shared)
    assert own["claimed"] is True


@pytest.mark.asyncio
async def test_a_per_process_session_header_is_proof_over_mcp(database, send):
    answer = await send({"action": "claim", "paths": [FILE], "reason": "r"}, x_session_id="agent-00000000-000")
    assert answer["claimed"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("outer", [True, False])
async def test_proof_reaches_the_tool_through_use_tool(database, send, outer):
    arguments = {"action": "claim", "paths": [FILE], "reason": "r", **({} if outer else SESSION)}
    given = {"tool_name": "file_claim", "arguments": arguments, **(SESSION if outer else {})}
    assert "Other agents can see this claim" in json.dumps(await send(given, tool_name="use_tool", mcp_session_id="shared"))
