"""Deterministic registry ordering. No sleeps or background load timing."""
import asyncio
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from src import agent_metadata_persistence as registry, agent_storage
from src.agent_metadata_model import AgentMetadata
from tests.helpers import make_mock_server, parse_result, patch_lifecycle_server


def row(key, version=7, status="active"):
    meta = AgentMetadata(key, status, "created", "updated")
    meta._registry_version = version
    return meta


@pytest.fixture
def key(monkeypatch):
    key = str(uuid4())
    monkeypatch.setattr(registry, "agent_metadata", {})
    return key


@pytest.mark.asyncio
@pytest.mark.parametrize("single", [True, False])
@pytest.mark.parametrize("delete", [False, True])
async def test_inflight_read_cannot_install_into_evicted_slot(monkeypatch, key, single, delete):
    cache = registry.agent_metadata
    cache[key] = row(key)
    db = AsyncMock()
    monkeypatch.setattr(agent_storage, "get_db", lambda: db)

    async def snapshot(*args):
        stale = row(key)
        if delete:
            assert await agent_storage.delete_agent(key)
        else:
            assert await agent_storage.archive_agent(key)
        assert key not in cache
        return stale if single else {key: stale}

    if single:
        monkeypatch.setattr(registry, "_read_agent_metadata", snapshot)
        await registry.fill_registry(key, force=True)
    else:
        monkeypatch.setattr(registry, "_load_metadata_from_postgres_async", snapshot)
        await registry.load_metadata_async(force=True)
    assert key not in cache


@pytest.mark.asyncio
@pytest.mark.parametrize("deletion_first", [False, True])
@pytest.mark.parametrize("single", [False, True])
async def test_confirmed_deletion_fences_either_read_order(monkeypatch, key, deletion_first, single):
    cache = registry.agent_metadata
    cache[key] = row(key)
    ready, finish, reading = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def deleted():
        if deletion_first:
            ready.set()
            await finish.wait()
        return {key: row(key, 8, "deleted")}

    async def stale(*args):
        reading.set()
        if not deletion_first:
            ready.set()
        await release.wait()
        return row(key) if single else {key: row(key)}

    async def read_stale():
        if single:
            monkeypatch.setattr(registry, "_read_agent_metadata", stale)
            return await registry.fill_registry(key, force=True)
        monkeypatch.setattr(registry, "_load_metadata_from_postgres_async", stale)
        await registry.load_metadata_async(force=True)

    async def read_delete():
        monkeypatch.setattr(registry, "_load_metadata_from_postgres_async", deleted)
        await registry.load_metadata_async(force=True)

    release = asyncio.Event()
    if deletion_first:
        removal = asyncio.create_task(read_delete())
        await ready.wait()
        reader = asyncio.create_task(read_stale())
        await reading.wait()
        finish.set()
        await removal
    else:
        reader = asyncio.create_task(read_stale())
        await ready.wait()
        await read_delete()
    release.set()
    await reader
    assert key not in cache
    from src.mcp_handlers.support.agent_auth import require_registered_agent
    server = make_mock_server()
    server.agent_metadata = cache
    monkeypatch.setattr("src.mcp_handlers.shared.get_mcp_server", lambda: server)
    monkeypatch.setattr("src.mcp_handlers.context.get_context_agent_id", lambda: key)
    monkeypatch.setattr("src.mcp_handlers.context.get_session_context", lambda: {
        "identity_result": {"agent_uuid": key, "agent_id": key, "status": "active"},
    })
    resolved, error = require_registered_agent({"agent_id": key})
    assert resolved is None and error


@pytest.mark.asyncio
async def test_get_agent_fills_postgres_miss(monkeypatch, key):
    from src.mcp_handlers.lifecycle.query import handle_get_agent_metadata
    server = make_mock_server()
    server.agent_metadata = registry.agent_metadata
    fresh = row(key)
    read = AsyncMock(return_value=fresh)
    monkeypatch.setattr(registry, "_read_agent_metadata", read)
    with patch_lifecycle_server(server):
        data = parse_result(await handle_get_agent_metadata({"target_agent": key}))
    assert data["success"] and server.agent_metadata[key] is fresh
    read.assert_awaited_once_with(key)


@pytest.mark.asyncio
@pytest.mark.parametrize("overlap", [True, False])
async def test_counter_is_in_place_unless_lifecycle_overlaps(monkeypatch, key, overlap):
    meta = registry.agent_metadata[key] = row(key)
    read = AsyncMock()
    monkeypatch.setattr(registry, "_read_agent_metadata", read)
    start = registry.generation(key)
    if overlap:
        registry.evict(key)
        registry.agent_metadata[key] = row(key, 8, "paused")
    update = registry.CommittedUpdate(2, "2026-01-01T00:00:00Z", (), ())
    update.publish(key, start)
    assert registry.agent_metadata[key].total_updates == (0 if overlap else 2)
    if not overlap:
        assert registry.agent_metadata[key] is meta
    read.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_pause_survives_eviction_and_refresh_until_recovery(monkeypatch, key):
    from src.mcp_handlers.support.agent_auth import check_agent_can_operate

    server = make_mock_server()
    server.agent_metadata = registry.agent_metadata
    monkeypatch.setattr("src.mcp_handlers.shared.get_mcp_server", lambda: server)
    registry.hold_pause(key, "local")
    registry.evict(key)
    monkeypatch.setattr(registry, "_load_metadata_from_postgres_async", AsyncMock(return_value={key: row(key)}))
    await registry.load_metadata_async(force=True)
    with patch_lifecycle_server(server):
        assert check_agent_can_operate(key)
        assert server.agent_metadata[key].status == "active"
        db = AsyncMock()
        monkeypatch.setattr(agent_storage, "get_db", lambda: db)
        db.transition_response_state.return_value = "active"
        await agent_storage.transition_response_state(key, transition="recover", lifecycle_event={})
        assert key not in server.agent_metadata
        await registry.load_metadata_async(force=True)
        assert check_agent_can_operate(key) is None


@pytest.mark.asyncio
async def test_storage_round_trip_preserves_ownership(monkeypatch, key, caplog):
    from src import agent_identity_auth, agent_loop_detection as ald
    from tests.test_agent_storage import _make_identity

    db = AsyncMock()
    db.get_identity.return_value = None
    db.get_latest_agent_state.return_value = None
    monkeypatch.setattr(agent_storage, "get_db", lambda: db)
    monkeypatch.setattr(agent_identity_auth, "agent_metadata", registry.agent_metadata)
    created = await agent_storage.create_agent(key, "fixture-key")
    db.get_identity.return_value = _make_identity(**db.upsert_identity.await_args.kwargs)
    stored = await agent_storage.get_agent(key)
    meta = registry._metadata_from_agent_record(stored, "2027-01-01T00:00:00Z")
    registry.agent_metadata[key] = meta
    assert not meta.api_key and meta.api_key_hash == created.api_key_hash
    assert agent_identity_auth.verify_agent_ownership(key, created.api_key)[0]
    assert not agent_identity_auth.verify_agent_ownership(key, None)[0]

    # A stored hash verifies ownership but cannot authorize a background request.
    load = AsyncMock()
    monkeypatch.setattr(ald, "load_metadata_async", load)
    await ald._auto_initiate_dialectic_recovery(key, "pause", api_key=meta.api_key)
    load.assert_not_called()
    assert "no credential" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("transition", ["complete", "resume", "unstick", "recover", "resume_paused"])
async def test_response_transition_evicts_and_next_read_fills(monkeypatch, key, transition):
    from src.mcp_handlers import core
    previous = registry.agent_metadata[key] = row(key)
    db = AsyncMock()
    db.transition_response_state.return_value = "active"
    monkeypatch.setattr(agent_storage, "get_db", lambda: db)
    server = make_mock_server()
    server.agent_metadata = registry.agent_metadata
    monkeypatch.setattr(core, "mcp_server", server)
    monkeypatch.setattr("src.agent_state.load_metadata_async", AsyncMock())
    status = "waiting_input" if transition == "complete" else "active"
    latest = row(key, 8, status)
    lookup = AsyncMock(return_value=latest)
    monkeypatch.setattr(registry, "_read_agent_metadata", lookup)

    async def snapshot():
        await agent_storage.transition_response_state(
            key, transition=transition, lifecycle_event={"event": transition},
        )
        return {key: previous}

    monkeypatch.setattr(registry, "_load_metadata_from_postgres_async", snapshot)
    await registry.load_metadata_async(force=True)
    assert key not in registry.agent_metadata
    assert await core.metrics_agent_is_known(key)
    assert registry.agent_metadata[key] is latest
    assert await core.metrics_agent_is_known(key)
    lookup.assert_awaited_once_with(key)


@pytest.mark.asyncio
async def test_late_recovery_preserves_subsequent_hold(monkeypatch, key):
    db = AsyncMock()
    monkeypatch.setattr(agent_storage, "get_db", lambda: db)
    registry.hold_pause(key, "initial")

    async def recovery(*args, **kwargs):
        registry.hold_pause(key, "later")
        return "active"

    db.transition_response_state.side_effect = recovery
    await agent_storage.transition_response_state(key, transition="recover", lifecycle_event={"event": "resumed"})
    assert registry.local_hold(key).pause == "later"


@pytest.mark.asyncio
async def test_refusal_cooldown_and_attempt_survive_reload(monkeypatch, key):
    until = "2032-01-01T00:00:00Z"
    attempt = "2031-12-31T23:59:59Z"
    registry.hold_cooldown(key, until)
    registry.record_attempt(key, attempt)
    registry.evict(key)
    monkeypatch.setattr(registry, "_read_agent_metadata", AsyncMock(return_value=row(key)))
    live = await registry.fill_registry(key)
    effective = registry.effective_metadata(key, live)
    assert effective.loop_cooldown_until == until and effective.recovery_attempt_at == attempt
    assert live.loop_cooldown_until is live.recovery_attempt_at is None


@pytest.mark.asyncio
@pytest.mark.parametrize("single", [False, True])
async def test_later_read_cannot_replace_a_higher_version(monkeypatch, key, single):
    newest = registry.agent_metadata[key] = row(key, 9, "paused")
    if single:
        monkeypatch.setattr(registry, "_read_agent_metadata", AsyncMock(return_value=row(key)))
        await registry.fill_registry(key, force=True)
    else:
        monkeypatch.setattr(registry, "_load_metadata_from_postgres_async", AsyncMock(return_value={key: row(key)}))
        await registry.load_metadata_async(force=True)
    assert registry.agent_metadata[key] is newest


@pytest.mark.asyncio
async def test_closed_slot_refuses_after_deletion_even_on_new_read(monkeypatch, key):
    from src.mcp_handlers.support.agent_auth import require_registered_agent_async

    server = make_mock_server()
    server.agent_metadata = registry.agent_metadata
    monkeypatch.setattr("src.mcp_handlers.shared.get_mcp_server", lambda: server)
    monkeypatch.setattr("src.mcp_handlers.context.get_context_agent_id", lambda: key)
    request = {"agent_id": key, "_middleware_identity_result": {"agent_uuid": key, "core_agent_row_status": "active"}}
    lookup = AsyncMock(return_value=row(key, 8, "deleted"))
    monkeypatch.setattr(registry, "_read_agent_metadata", lookup)
    resolved, error = await require_registered_agent_async(request)
    assert resolved is None and error
    lookup.assert_awaited_once_with(key)
    monkeypatch.setattr(registry, "_load_metadata_from_postgres_async", AsyncMock(return_value={key: row(key)}))
    await registry.load_metadata_async(force=True)
    assert key not in registry.agent_metadata and registry.deleted(key)
