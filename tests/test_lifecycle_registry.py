"""Deterministic registry ordering. No sleeps or background load timing."""
import asyncio
from datetime import datetime, timedelta, timezone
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

    fresh = row(key, 8, "archived")
    reads = 0

    async def snapshot(*args):
        nonlocal reads
        reads += 1
        if reads > 1:
            return fresh
        stale = row(key)
        if delete:
            assert await agent_storage.delete_agent(key)
        else:
            assert await agent_storage.archive_agent(key)
        assert key not in cache
        return stale if single else {key: stale}

    if single:
        monkeypatch.setattr(registry, "_read_agent_metadata", snapshot)
        result = await registry.fill_registry(key, force=True)
        if not delete:
            assert result is cache[key] is fresh
            assert reads == 2
            return
        assert result is None and reads == 1
    else:
        monkeypatch.setattr(registry, "_load_metadata_from_postgres_async", snapshot)
        await registry.load_metadata_async(force=True)
    assert key not in cache


@pytest.mark.asyncio
async def test_repeated_eviction_is_not_absence(monkeypatch, key):
    async def interrupted(key):
        registry.evict(key)
        return row(key)

    read = AsyncMock(side_effect=interrupted)
    monkeypatch.setattr(registry, "_read_agent_metadata", read)
    with pytest.raises(RuntimeError, match="changed"):
        await registry.fill_registry(key)
    assert read.await_count == 2
    assert key not in registry.agent_metadata and not registry.deleted(key)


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


@pytest.mark.asyncio
@pytest.mark.parametrize("have_history", [True, False])
async def test_review_after_attempt_eviction_never_promotes_lost_risk(monkeypatch, key, have_history):
    from src import agent_lifecycle
    from src.mcp_handlers.lifecycle.operations import handle_self_recovery_review
    from tests.test_agent_storage import _make_identity
    from tests.test_monitor_hydration import _FakeStateRow

    meta = registry.agent_metadata[key] = row(key, status="paused")
    meta.paused_at, meta.total_updates = "pause", 12
    db = AsyncMock()
    db.get_identity.return_value = _make_identity(key, status="paused")
    db.get_agent_state_history.return_value = [
        _FakeStateRow(E=0.7, I=0.8, S=0.1, V=0.0, coherence=0.55,
                      regime="DIVERGENCE", state_json={"risk_score": 0.91, "verdict": "high-risk"})
    ] if have_history else []
    db.get_latest_agent_state.return_value = None
    db.transition_response_state.return_value = "paused"
    monkeypatch.setattr(agent_storage, "get_db", lambda: db)
    monkeypatch.setattr("src.db.get_db", lambda: db)
    monkeypatch.setattr(agent_lifecycle, "agent_metadata", registry.agent_metadata)
    monkeypatch.setattr(agent_lifecycle, "monitors", {})
    monkeypatch.setattr(agent_lifecycle, "load_monitor_state", lambda _: None)
    monkeypatch.setattr(registry, "_read_agent_metadata", AsyncMock(return_value=meta))
    monkeypatch.setattr("src.mcp_handlers.utils.verify_agent_ownership", lambda *a: True)
    monkeypatch.setattr("src.mcp_handlers.knowledge.handlers.store_discovery_internal", AsyncMock())
    server = make_mock_server(agent_metadata=registry.agent_metadata)
    server.get_or_create_monitor = agent_lifecycle.get_or_create_monitor
    with patch_lifecycle_server(server, require_registered=(key, None)):
        result = parse_result(await handle_self_recovery_review({
            "agent_id": key, "reflection": "I reduced the task and checked my assumptions.",
        }))
    db.update_identity_metadata.assert_awaited_once()
    db.get_agent_state_history.assert_awaited_once()
    db.transition_response_state.assert_not_called()
    data = result.get("data", result)
    assert data["action"] == "not_resumed" and "risk_ok" in data["failed_checks"]
    assert data["metrics"]["risk_score"] == (0.91 if have_history else None)


@pytest.mark.asyncio
async def test_safety_net_reads_evicted_pause_token(monkeypatch, key):
    from src import agent_loop_detection as ald
    from tests.helpers import make_monitor

    registry.evict(key)
    paused = row(key, status="paused")
    paused.paused_at = "committed-token"
    monkeypatch.setattr(registry, "_read_agent_metadata", AsyncMock(return_value=paused))
    monkeypatch.setattr(ald, "agent_metadata", registry.agent_metadata)
    monkeypatch.setattr(ald, "monitors", {key: make_monitor(mean_risk=0.2)})
    resume = AsyncMock(return_value={"applied": True})
    monkeypatch.setattr(agent_storage, "resume_agent_if_pause_token", resume)
    await ald._safety_net_resume(key, "review failed")
    resume.assert_awaited_once()
    assert resume.await_args.kwargs["expected_pause_token"] == paused.paused_at


@pytest.mark.asyncio
async def test_quick_resume_rechecks_after_attempt_eviction(monkeypatch, key):
    from src.mcp_handlers.lifecycle import self_recovery

    server = make_mock_server(agent_metadata=registry.agent_metadata)
    meta = registry.agent_metadata[key] = row(key, status="paused")
    meta.paused_at = "original"
    db = AsyncMock()
    monkeypatch.setattr(agent_storage, "get_db", lambda: db)
    monkeypatch.setattr(self_recovery, "verify_agent_ownership", lambda *a: True)
    monkeypatch.setattr(self_recovery, "assessor_enabled", lambda: False)
    async def read_after_commit(key):
        if read.await_count == 1:
            registry.evict(key)
            return meta
        return row(key, 9, "archived")

    read = AsyncMock(side_effect=read_after_commit)
    monkeypatch.setattr(registry, "_read_agent_metadata", read)
    with patch_lifecycle_server(server, require_registered=(key, None)):
        result = parse_result(await self_recovery.handle_quick_resume({"agent_id": key}))
    assert "archived" in result["error"]
    assert read.await_count == 2
    db.transition_response_state.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["ping", "archive", "stuck", "lite", "full"])
async def test_fleet_reads_refill_and_apply_local_holds(monkeypatch, key, operation):
    from src.mcp_handlers.lifecycle import operations, query, stuck

    server = make_mock_server(agent_metadata=registry.agent_metadata)
    registry.evict(key)
    meta = row(key)
    meta.label = "test-agent"
    meta.last_update = meta.created_at = "2026-01-01T00:00:00Z"
    read = AsyncMock(return_value=meta)
    monkeypatch.setattr(registry, "_read_agent_metadata", read)
    if operation != "archive":
        registry.hold_pause(key, "local")
    with patch_lifecycle_server(server):
        if operation == "ping":
            data = parse_result(await operations.handle_ping_agent({"agent_id": key}))
            assert data.get("data", data)["lifecycle_status"] == "paused"
        elif operation == "archive":
            data = parse_result(await operations.handle_archive_old_test_agents({"dry_run": True}))
            assert data.get("data", data)["would_archive_count"] == 1
        elif operation == "stuck":
            seen = {}
            def detect(*args, metadata_items, monitors_map):
                seen.update(metadata_items)
                return []
            monkeypatch.setattr(stuck, "_detect_stuck_agents", detect)
            monkeypatch.setattr(stuck, "_load_agent_report_cadences", AsyncMock(return_value={}))
            await stuck.run_stuck_agent_sweep({}, auto_recover=False)
            assert seen[key].status == "paused"
        else:
            data = parse_result(await query.handle_list_agents({
                "lite": operation == "lite", "status_filter": "paused",
                "include_test_agents": True, "recent_days": 0, "grouped": False,
                "include_metrics": False,
            }))
            agents = data.get("data", data)["agents"]
            assert len(agents) == 1
            assert agents[0]["status" if operation == "lite" else "lifecycle_status"] == "paused"
    read.assert_awaited_once_with(key)
    assert meta.status == "active"


def test_async_lifecycle_reads_go_through_registry():
    """Direct reads miss committed evictions and process-local holds."""
    import ast
    from pathlib import Path

    src = Path(registry.__file__).parent
    paths = [src / "mcp_handlers" / "lifecycle" / f"{name}.py"
             for name in ("operations", "query", "self_recovery", "stuck")]
    violations = []
    for path in [*paths, src / "agent_loop_detection.py"]:
        for fn in ast.parse(path.read_text()).body:
            if not isinstance(fn, ast.AsyncFunctionDef):
                continue
            # The update writer needs the live slot for counters and credentials.
            if path.name == "agent_loop_detection.py" and fn.name == "execute_admitted_update_async":
                continue
            for call in ast.walk(fn):
                if isinstance(call, ast.Call) and ast.unparse(call.func) in {
                    "agent_metadata.get", "mcp_server.agent_metadata.get"
                }:
                    violations.append(f"{path.name}:{call.lineno}")
    assert not violations


@pytest.mark.asyncio
@pytest.mark.parametrize("cooldown", [True, False])
async def test_loop_hit_after_eviction_uses_captured_row(monkeypatch, key, cooldown):
    from src import agent_loop_detection as ald

    meta = registry.agent_metadata[key] = row(key)
    now = datetime.now(timezone.utc)
    if cooldown:
        registry.hold_cooldown(key, (now + timedelta(seconds=30)).isoformat())
    else:
        meta.recent_update_timestamps = [now.isoformat()] * 3
        meta.recent_decisions = ["proceed"] * 3
    monkeypatch.setattr("src.agent_process_mgmt.SERVER_START_TIME", datetime.now() - timedelta(hours=1))
    monkeypatch.setattr(ald, "agent_metadata", registry.agent_metadata)
    monkeypatch.setattr(ald, "verify_agent_ownership", lambda *a: (True, None))
    monkeypatch.setenv("UNITARES_POLICY_ACTUATION", "enforce")
    loop = asyncio.get_running_loop()
    dispatch = loop.run_in_executor

    def evict_before_worker(executor, fn, *args):
        if fn is ald.detect_loop_pattern:
            registry.evict(key)
        return dispatch(executor, fn, *args)

    monkeypatch.setattr(loop, "run_in_executor", evict_before_worker)
    with pytest.raises(ald.LoopDetectedError, match="cooldown active" if cooldown else "Rapid-fire"):
        await ald.validate_update_admission_async(key, "key")
    assert registry.local_hold(key).cooldown
    assert key not in registry.agent_metadata


def test_worker_read_cannot_miss_cooldown_after_eviction(monkeypatch, key):
    from src import agent_loop_detection as ald

    monkeypatch.setattr(ald, "agent_metadata", registry.agent_metadata)
    registry.agent_metadata[key] = row(key)
    registry.hold_cooldown(key, (datetime.now(timezone.utc) + timedelta(seconds=30)).isoformat())
    registry.evict(key)
    hit, reason = ald.detect_loop_pattern(key)
    assert hit and "cooldown active" in reason


@pytest.mark.asyncio
@pytest.mark.parametrize("posture", ["enforce", "observe"])
async def test_incident_changes_reach_stored_row_with_local_hold(monkeypatch, key, posture):
    from src import agent_loop_detection as ald

    monkeypatch.setattr(ald, "agent_metadata", registry.agent_metadata)
    monkeypatch.setattr(ald, "verify_agent_ownership", lambda *a: (True, None))
    monkeypatch.setenv("UNITARES_POLICY_ACTUATION", posture)
    monkeypatch.setattr("src.agent_process_mgmt.SERVER_START_TIME", datetime.now() - timedelta(hours=1))
    meta = registry.agent_metadata[key] = row(key)
    meta.recent_update_timestamps = [datetime.now(timezone.utc).isoformat()] * 3
    meta.recent_decisions = ["proceed"] * 3
    meta.loop_incidents = [{} for _ in range(20)]
    registry.record_attempt(key, "2026-01-01T00:00:00Z")
    if posture == "enforce":
        with pytest.raises(ald.LoopDetectedError):
            await ald.validate_update_admission_async(key, "key")
        assert meta.loop_detected_at
    else:
        await ald.validate_update_admission_async(key, "key")
        assert meta.loop_incidents[-1]["advisory"]
        meta.loop_cooldown_until = (datetime.now(timezone.utc) + timedelta(seconds=30)).isoformat()
        await ald.validate_update_admission_async(key, "key")
        assert meta.loop_cooldown_until is None
    assert len(meta.loop_incidents) == 20


@pytest.mark.asyncio
async def test_registry_snapshot_bounds_reads_and_skips_failed_identity(monkeypatch, key):
    keys = {str(uuid4()) for _ in range(24)}
    for item in keys | {key}:
        registry.evict(item)
    active = peak = 0

    async def read(item):
        nonlocal active, peak
        active += 1
        peak = max(active, peak)
        await asyncio.sleep(0)
        active -= 1
        if item == key:
            raise ConnectionError("unavailable")
        return row(item)

    monkeypatch.setattr(registry, "_read_agent_metadata", read)
    snapshot = await registry.registry_snapshot(registry.agent_metadata)
    assert set(snapshot) == keys
    assert 1 < peak < len(keys)
    assert not registry.deleted(key)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["identity", "reload", "missing"])
async def test_partially_created_identity_returns_handled_error(monkeypatch, key, failure):
    from src.mcp_handlers.updates.context import UpdateContext
    from src.mcp_handlers.updates.phases import _ensure_registered_agent

    db = AsyncMock()
    db.get_identity.return_value = None
    db.upsert_agent.return_value = True
    db.upsert_identity.return_value = None if failure == "identity" else 42
    monkeypatch.setattr(agent_storage, "get_db", lambda: db)
    monkeypatch.setattr(registry, "ensure_metadata_loaded", lambda: None)
    monkeypatch.setattr(registry, "_read_agent_metadata", AsyncMock(
        return_value=None, side_effect=ConnectionError if failure == "reload" else None,
    ))
    monkeypatch.setattr("src.mcp_handlers.identity_bootstrap.is_strict_identity_required", lambda: False)
    server = make_mock_server(agent_metadata=registry.agent_metadata)
    server.get_or_create_metadata = registry.get_or_create_metadata
    ctx = UpdateContext(agent_id=key, is_new_agent=True, mcp_server=server, loop=asyncio.get_running_loop())
    result = parse_result(await _ensure_registered_agent(ctx))
    assert result["error_code"] == "REGISTRY_UNAVAILABLE"
    assert registry.generation(key) and key not in registry.agent_metadata


@pytest.mark.asyncio
async def test_deletion_preserves_test_agent_label(monkeypatch, key):
    from unittest.mock import MagicMock

    meta = registry.agent_metadata[key] = row(key)
    meta.label = "test_deleted"
    emit = MagicMock()
    monkeypatch.setattr(registry._model, "agent_metadata", registry.agent_metadata)
    monkeypatch.setattr(registry._model, "_emit_lifecycle_event", emit)
    db = AsyncMock()
    monkeypatch.setattr(agent_storage, "get_db", lambda: db)
    assert await agent_storage.delete_agent(key)
    assert key not in registry.agent_metadata
    assert emit.call_args.kwargs["label"] == meta.label


@pytest.mark.asyncio
@pytest.mark.parametrize("transition", ["resume", "expire", "response", "archive", "delete"])
async def test_evicted_transition_uses_durable_label(monkeypatch, key, transition):
    from unittest.mock import MagicMock

    monkeypatch.setattr(registry._model, "agent_metadata", registry.agent_metadata)
    emit = MagicMock()
    monkeypatch.setattr(registry._model, "_emit_lifecycle_event", emit)
    registry.evict(key)
    db = AsyncMock()
    db.get_agent_label.return_value = "cli-pytest-resume"
    monkeypatch.setattr(agent_storage, "get_db", lambda: db)
    db.resume_agent_if_pause_token.return_value = db.expire_pause_if_token.return_value = {"applied": True}
    event = {"event": "resumed"}
    if transition == "resume":
        await agent_storage.resume_agent_if_pause_token(
            key, expected_pause_token="token", dialectic_condition_additions=[], lifecycle_event=event,
        )
    elif transition == "expire":
        await agent_storage.expire_pause_if_token(key, expected_pause_token="token", lifecycle_event=event)
    elif transition == "response":
        await agent_storage.transition_response_state(
            key, transition="resume_paused", expected_pause_token="token", lifecycle_event=event,
        )
    elif transition == "archive":
        await agent_storage.archive_agent(key)
    else:
        await agent_storage.delete_agent(key)
    assert emit.call_args.kwargs["label"] == "cli-pytest-resume"
    assert key not in registry.agent_metadata


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["lite", "full", "summary"])
async def test_listing_discloses_unreadable_identities(monkeypatch, key, mode):
    from src.mcp_handlers.lifecycle import query

    registry.evict(key)
    registry.evict(str(uuid4()))
    monkeypatch.setattr(registry, "_read_agent_metadata", AsyncMock(side_effect=ConnectionError))
    server = make_mock_server(agent_metadata=registry.agent_metadata)
    with patch_lifecycle_server(server):
        result = parse_result(await query.handle_list_agents({
            "lite": mode == "lite", "summary_only": mode == "summary", "include_metrics": False,
        }))
    data = result.get("data", result)
    assert data["partial"] is True and data["omitted_count"] == 2
    assert key not in str(data)
