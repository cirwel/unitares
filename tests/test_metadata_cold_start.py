"""
Cold-start metadata load: regression tests for the v0.2 RESOLUTION fix.

Pre-fix `_load_metadata_from_postgres_async` had two per-agent await loops
(`metadata_cache.set` and `is_lineage_provisional` via `resolve_trust_tier`)
that produced a ~17s first-call tax on observe with ~3000 agents. The fix
batches the provisional check, makes per-agent trust-tier resolution sync
via `prefetched_provisional`, and defers redis cache hydration until after
`_metadata_loaded=True` is flipped. These tests pin those invariants.
"""

from __future__ import annotations

from copy import deepcopy

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))


def _fake_agent_row(agent_id: str) -> SimpleNamespace:
    return SimpleNamespace(
        agent_id=agent_id,
        registry_version=1,
        status="active",
        created_at=None,
        last_activity_at=None,
        updated_at=None,
        tags=[],
        notes="",
        purpose=None,
        parent_agent_id=None,
        spawn_reason=None,
        health_status="unknown",
        metadata={"api_key": "k", "agent_uuid": agent_id},
    )


def _fake_identity(agent_id: str) -> SimpleNamespace:
    return SimpleNamespace(
        agent_id=agent_id,
        metadata={"trajectory_current": {"E": 0.5}, "tags": []},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["paused", "archived", "deleted", "loop"])
@pytest.mark.parametrize("saw_commit", [False, True, None], ids=["pending", "seen", "no-response"])
async def test_refresh_preserves_later_local_changes(monkeypatch, change, saw_commit):
    from src import agent_metadata_model as model, agent_metadata_persistence as persistence

    agent_id = "overlap"
    live = persistence._metadata_from_agent_record(_fake_agent_row(agent_id), "now")
    loaded = persistence._metadata_from_agent_record(_fake_agent_row(agent_id), "now")
    cache = {agent_id: live}
    if change == "deleted":
        # Deletion has an event but no deleted_at field on AgentMetadata.
        loaded.lifecycle_events.append({"event": "resumed", "timestamp": "2026-12-31T00:00:00+00:00"})
    event = {"event": "response_completed", "timestamp": "2026-12-31T00:00:01+00:00"}
    hydrate = AsyncMock()

    async def snapshot():
        if saw_commit is not None:
            persistence.response_cache_target(agent_id, live, event, ("complete", None))
            live.status, live.response_completed = "waiting_input", True
            live.lifecycle_events.append(event)
        if saw_commit:
            loaded.status, loaded.response_completed = "waiting_input", True
            loaded.lifecycle_events.append(event)
        # Local mutations after this page was read but before bulk publication.
        if change == "loop":
            live.add_recent_update("second", "guide")
            live.loop_detected_at, live.loop_cooldown_until = "second", "third"
        else:
            live.status = change
            live.paused_at = "second" if change == "paused" else None
            live.archived_at = "second" if change == "archived" else None
        live.lifecycle_events.append({
            "event": "loop_detected" if change == "loop" else change,
            "timestamp": "2026-12-31T00:00:02+00:00",
        })
        persistence.mark_registry_change(agent_id)
        return {agent_id: loaded}

    monkeypatch.setattr(model, "_metadata_loaded", False)
    monkeypatch.setattr(persistence, "agent_metadata", cache)
    monkeypatch.setattr(persistence, "_read_agent_metadata", AsyncMock(side_effect=lambda _: deepcopy(live)))
    monkeypatch.setattr(persistence, "_load_metadata_from_postgres_async", snapshot)
    monkeypatch.setattr(persistence, "_hydrate_metadata_cache_async", hydrate)
    await persistence.load_metadata_async()
    await asyncio.sleep(0)
    for view in (cache, hydrate.await_args.args[0]):
        current = view[agent_id]
        assert (current.status, current.paused_at, current.archived_at) == (
            live.status, live.paused_at, live.archived_at,
        )
        assert current.recent_update_timestamps == live.recent_update_timestamps
        assert current.recent_decisions == live.recent_decisions
        assert current.loop_detected_at == live.loop_detected_at
        assert current.loop_cooldown_until == live.loop_cooldown_until
        assert current.lifecycle_events[-1] == live.lifecycle_events[-1]


@pytest.mark.asyncio
@pytest.mark.parametrize("repeat", [False, True])
async def test_refresh_keeps_refused_admission_cooldown_without_a_new_update(monkeypatch, repeat):
    from src import agent_loop_detection as loops, agent_metadata_persistence as persistence

    row = _fake_agent_row("agent")
    timestamps = [f"2026-01-01T00:00:0{i}+00:00" for i in range(3)]
    if repeat:
        row.metadata["loop_detected_at"] = timestamps[0]
    row.registry_version = 17
    row.metadata["loop_clear_id"] = "prior-clear"
    live = persistence._metadata_from_agent_record(row, "now")
    # A failed recovery write advances the version but does not lift the hold.
    from datetime import datetime, timezone
    row.registry_version = 18
    row.updated_at = datetime(2100, 1, 1, tzinfo=timezone.utc)
    row.metadata["recovery_attempt_at"] = row.updated_at.isoformat()
    loaded = persistence._metadata_from_agent_record(row, "now")
    for stamp in timestamps:
        live.add_recent_update(stamp, "guide")
        loaded.add_recent_update(stamp, "guide")
    cache = {"agent": live}
    monkeypatch.setattr(loops, "agent_metadata", cache)
    monkeypatch.setattr(loops, "verify_agent_ownership", lambda *_: (True, ""))
    monkeypatch.setattr(loops, "policy_actuation_posture", lambda: "enforce")
    monkeypatch.setattr(loops, "detect_loop_pattern", lambda _: (True, "Rapid update pattern"))
    monkeypatch.setattr(persistence._model, "_emit_lifecycle_event", MagicMock())
    monkeypatch.setattr(persistence, "agent_metadata", cache)
    monkeypatch.setattr(persistence._model, "_metadata_loaded", False)
    monkeypatch.setattr(persistence, "_hydrate_metadata_cache_async", AsyncMock())

    async def snapshot():
        with pytest.raises(loops.LoopDetectedError):
            await loops.validate_update_admission_async("agent", "k")
        return {"agent": loaded}

    monkeypatch.setattr(persistence, "_load_metadata_from_postgres_async", snapshot)
    await persistence.load_metadata_async()
    assert cache["agent"] is loaded
    assert loaded.loop_cooldown_until == live.loop_cooldown_until is not None
    assert loaded.loop_detected_at == live.loop_detected_at is not None
    assert loaded.loop_incidents[-1]["registry_version"] == 17
    assert loaded.recent_update_timestamps == timestamps
    assert loaded.recent_decisions == ["guide"] * 3


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["cold", "warm", "pause", "newer_local_pause", "unrelated_event"])
async def test_refresh_respects_a_later_durable_resume(monkeypatch, case):
    from src import agent_metadata_model as model, agent_metadata_persistence as persistence

    live = persistence._metadata_from_agent_record(_fake_agent_row("agent"), "now")
    loaded = persistence._metadata_from_agent_record(_fake_agent_row("agent"), "now")
    cache = {} if case == "cold" else {"agent": live}

    def at(second):
        return f"2026-12-31T00:00:0{second}+00:00"

    complete = {"event": "response_completed", "timestamp": at(2)}
    resume = {"event": "resumed", "timestamp": at(4)}
    pause = {"event": "paused", "timestamp": at(5 if case == "newer_local_pause" else 3)}
    paused = case in ("pause", "unrelated_event")
    durable = [complete, *([pause] if paused else []), resume]
    extra = [{"event": "stuck_detected", "timestamp": at(6)}] if case == "unrelated_event" else []
    loaded.lifecycle_events = durable.copy()
    loaded.add_recent_update(at(4), "proceed")

    async def snapshot():
        if case in ("cold", "warm", "unrelated_event"):
            live.add_recent_update(at(1), "guide")
            live.loop_detected_at, live.loop_cooldown_until = at(1), at(9)
        cache["agent"] = live
        persistence.response_cache_target("agent", live, complete, ("complete", None))
        live.status, live.response_completed = "waiting_input", True
        live.lifecycle_events.append(complete)
        if paused or case == "newer_local_pause":
            live.status, live.paused_at = "paused", pause["timestamp"]
            live.lifecycle_events.append(pause)
        live.lifecycle_events.extend(extra)
        return {"agent": loaded}

    monkeypatch.setattr(model, "_metadata_loaded", False)
    monkeypatch.setattr(persistence, "agent_metadata", cache)
    async def latest(_):
        row = deepcopy(loaded)
        if case == "newer_local_pause":
            row.status, row.paused_at = "paused", pause["timestamp"]
            row.lifecycle_events.append(pause)
        row.lifecycle_events.extend(extra)
        return row

    monkeypatch.setattr(persistence, "_read_agent_metadata", latest)
    monkeypatch.setattr(persistence, "_load_metadata_from_postgres_async", snapshot)
    monkeypatch.setattr(persistence, "_hydrate_metadata_cache_async", AsyncMock())
    await persistence.load_metadata_async()
    current = cache["agent"]
    later_pause = case == "newer_local_pause"
    assert current.status == ("paused" if later_pause else "active")
    assert current.paused_at == (at(5) if later_pause else None)
    assert current.lifecycle_events == durable + ([pause] if later_pause else []) + extra
    assert current.recent_update_timestamps == [at(4)]
    assert current.recent_decisions == ["proceed"]
    assert current.loop_detected_at is current.loop_cooldown_until is None


@pytest.mark.asyncio
async def test_refresh_preserves_exact_local_suffix_across_repeated_event_names(monkeypatch):
    from src import agent_metadata_model as model, agent_metadata_persistence as persistence

    live = persistence._metadata_from_agent_record(_fake_agent_row("agent"), "now")
    loaded = persistence._metadata_from_agent_record(_fake_agent_row("agent"), "now")
    cache = {"agent": live}
    live.lifecycle_events = [{"event": "old", "timestamp": "before"}]
    resume = {"event": "resumed", "timestamp": "first"}
    tail = [{"event": name, "timestamp": str(index)} for index, name in enumerate(
        ("stuck_detected", "resumed", "safety_net_resumed", "pause_auto_expired")
    )]

    async def snapshot():
        persistence.response_cache_target("agent", live, resume, ("resume", None))
        live.lifecycle_events.extend([resume, *tail])
        return {"agent": loaded}

    monkeypatch.setattr(model, "_metadata_loaded", False)
    monkeypatch.setattr(persistence, "agent_metadata", cache)
    committed = deepcopy(loaded)
    committed.lifecycle_events = [resume, *tail]
    monkeypatch.setattr(persistence, "_read_agent_metadata", AsyncMock(return_value=committed))
    monkeypatch.setattr(persistence, "_load_metadata_from_postgres_async", snapshot)
    monkeypatch.setattr(persistence, "_hydrate_metadata_cache_async", AsyncMock())
    await persistence.load_metadata_async()
    assert cache["agent"].lifecycle_events == [resume, *tail]


@pytest.mark.asyncio
@pytest.mark.parametrize("timing", [
    "before", "during", "later_pause", "already_seen", "after_read", "split_during", "split_after", "then_complete",
])
@pytest.mark.parametrize("outcome", ["expired", "already_active", "repaired_stale_pause_token"])
async def test_refresh_during_pause_expiry(monkeypatch, timing, outcome):
    from src import agent_metadata_model as model, agent_metadata_persistence as persistence
    from src.mcp_handlers.support import pause_ttl

    live = persistence._metadata_from_agent_record(_fake_agent_row("agent"), "now")
    loaded = persistence._metadata_from_agent_record(_fake_agent_row("agent"), "now")
    token = "2026-01-01T00:00:01+00:00"
    pause = {"event": "paused", "timestamp": token}
    after_read = timing in ("after_read", "split_after")
    if timing == "before" or after_read:
        live.status, live.paused_at = "paused", token
        live.lifecycle_events.append({**pause, "timestamp": "2026-01-01T00:00:01.1+00:00"})
    loaded.status, loaded.paused_at = "paused", token
    if timing.startswith("split_"):
        loaded.status = "active"
    loaded.loop_cooldown_until = token
    loaded.lifecycle_events.append(pause)
    cache = {"agent": live}
    expire = AsyncMock(return_value={"applied": True, outcome: True})

    completion = {"event": "response_completed", "timestamp": "2099-01-01T00:00:00+00:00"}

    async def snapshot():
        if after_read:
            return {"agent": loaded}
        if timing != "before":
            live.status, live.paused_at = "paused", token
            live.lifecycle_events.append(pause)
        assert await pause_ttl.maybe_auto_expire_pause_async("agent", live)
        event = expire.await_args.kwargs["lifecycle_event"]
        if timing == "already_seen":
            loaded.status, loaded.paused_at = "active", None
            loaded.loop_cooldown_until = None
            if outcome == "expired":
                loaded.lifecycle_events.append(event)
        elif timing == "later_pause":
            loaded.paused_at = "another-generation"
        if timing == "then_complete":
            target = persistence.response_cache_target("agent", live, completion, ("complete", None))
            target.status, target.response_completed = "waiting_input", True
            target.lifecycle_events.append(completion)
        return {"agent": loaded}

    monkeypatch.setattr(model, "_metadata_loaded", False)
    monkeypatch.setattr(model, "_emit_lifecycle_event", MagicMock())
    monkeypatch.setattr(persistence, "agent_metadata", cache)
    async def latest(_):
        row = deepcopy(loaded)
        if timing not in ("later_pause", "already_seen"):
            row.status, row.paused_at, row.loop_cooldown_until = "active", None, None
            if outcome == "expired":
                row.lifecycle_events.append(expire.await_args.kwargs["lifecycle_event"])
            if timing == "then_complete":
                row.status, row.response_completed = "waiting_input", True
                row.lifecycle_events.append(completion)
        return row

    monkeypatch.setattr(persistence, "_read_agent_metadata", latest)
    monkeypatch.setattr(persistence, "_load_metadata_from_postgres_async", snapshot)
    monkeypatch.setattr(persistence, "_hydrate_metadata_cache_async", AsyncMock())
    monkeypatch.setattr("src.agent_storage.expire_pause_if_token", expire)
    monkeypatch.setattr(pause_ttl, "_emit_audit", MagicMock())
    await persistence.load_metadata_async()
    loaded = cache["agent"]
    if after_read:
        assert await pause_ttl.maybe_auto_expire_pause_async("agent", live)
    if timing == "then_complete":
        assert (loaded.status, loaded.paused_at, loaded.response_completed) == ("waiting_input", None, True)
        assert loaded.lifecycle_events[-1] == completion
    elif timing == "later_pause":
        assert (loaded.status, loaded.paused_at) == ("paused", "another-generation")
        assert loaded.lifecycle_events == [pause]
    else:
        assert (loaded.status, loaded.paused_at) == ("active", None)
        expected_cooldown = token if after_read and outcome == "already_active" else None
        assert loaded.loop_cooldown_until == expected_cooldown
        expected = [expire.await_args.kwargs["lifecycle_event"]] if outcome == "expired" else []
        assert loaded.lifecycle_events == [pause, *expected]


@pytest.mark.asyncio
@pytest.mark.parametrize("timing", [
    "pending", "seen", "replaced", "new_pause", "seen_replaced", "later_read", "new_update",
])
async def test_safety_net_refresh_clears_only_the_consumed_pause(monkeypatch, timing):
    from src import agent_metadata_model as model, agent_metadata_persistence as persistence

    token = "2026-01-01T00:00:01+00:00"
    event = {"event": "safety_net_resumed", "timestamp": "2026-01-01T00:00:04+00:00", "reason": "safe"}
    live = persistence._metadata_from_agent_record(_fake_agent_row("agent"), "now")
    loaded = persistence._metadata_from_agent_record(_fake_agent_row("agent"), "now")
    for meta in (live, loaded):
        meta.status, meta.paused_at = "paused", token
        meta.loop_detected_at = token
        meta.add_recent_update(token, "pause")
    loaded.lifecycle_events = [{"event": "paused", "timestamp": token}]
    later = "2026-01-01T00:00:05+00:00"
    if timing in ("seen", "seen_replaced", "later_read", "new_update"):
        # Legacy release rows retained the pre-pause detector window.
        row = _fake_agent_row("agent")
        row.metadata.update(
            lifecycle_events=[*loaded.lifecycle_events, event],
            recent_update_timestamps=[token, later] if timing == "new_update" else [token],
            recent_decisions=["pause", "proceed"] if timing == "new_update" else ["pause"],
        )
        loaded = persistence._metadata_from_agent_record(row, "now")
    if timing == "new_pause":
        loaded.paused_at = "newer-token"
    cache = {"agent": live}

    async def snapshot():
        if timing in ("pending", "seen"):
            assert persistence.publish_pause_release("agent", live, token, event)
        return {"agent": loaded}

    monkeypatch.setattr(model, "_emit_lifecycle_event", MagicMock())
    monkeypatch.setattr(persistence._model, "_metadata_loaded", False)
    monkeypatch.setattr(persistence, "agent_metadata", cache)
    async def latest(_):
        if timing == "seen":
            return loaded
        row = deepcopy(live)
        row.lifecycle_events = [*loaded.lifecycle_events, event]
        return row

    monkeypatch.setattr(persistence, "_read_agent_metadata", latest)
    monkeypatch.setattr(persistence, "_load_metadata_from_postgres_async", snapshot)
    hydrate = AsyncMock()
    monkeypatch.setattr(persistence, "_hydrate_metadata_cache_async", hydrate)
    if timing == "later_read":
        assert persistence.publish_pause_release("agent", live, token, event)
    await persistence.load_metadata_async(force=True)
    await asyncio.sleep(0)
    loaded = cache["agent"]
    assert hydrate.await_args.args[0]["agent"] is loaded
    if timing in ("seen_replaced", "later_read"):
        assert loaded.recent_update_timestamps == loaded.recent_decisions == []
    if timing in ("replaced", "new_pause", "seen_replaced", "new_update"):
        assert persistence.publish_pause_release("agent", live, token, event) == (timing != "new_pause")
    if timing == "new_pause":
        assert (loaded.status, loaded.paused_at) == ("paused", "newer-token")
        assert event not in loaded.lifecycle_events
    else:
        assert (loaded.status, loaded.paused_at, loaded.loop_detected_at) == ("active", None, None)
        assert loaded.recent_update_timestamps == ([later] if timing == "new_update" else [])
        assert loaded.recent_decisions == (["proceed"] if timing == "new_update" else [])
        assert loaded.lifecycle_events.count(event) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [
    "committed", "optimistic", "rearchived", "mid_read_archive", "paused", "waiting_input", "early_edit", "cold",
    "resolved_token", "new_pause",
])
async def test_refresh_only_accepts_committed_reactivation_of_an_older_archive(monkeypatch, case):
    from src import agent_metadata_persistence as persistence

    live = persistence._metadata_from_agent_record(_fake_agent_row("agent"), "now")
    loaded = persistence._metadata_from_agent_record(_fake_agent_row("agent"), "now")
    loaded.status = "archived"
    live.status = "active" if case in ("mid_read_archive", "early_edit") else "archived"
    loaded._registry_version = 2 if case == "rearchived" else 1
    if case == "resolved_token":
        loaded.paused_at = live.paused_at = "resolved"
    if case == "new_pause":
        loaded.status, loaded.paused_at = "paused", "newer"
    cache = {} if case == "cold" else {"agent": live}
    at = "2026-01-01T00:00:03Z"

    async def snapshot():
        if case == "mid_read_archive":
            persistence.mirror_status_to_dict("agent", "archived")
        live.status = "active"
        if case != "optimistic":
            persistence.mirror_status_to_dict("agent", "active", reactivated=True)
        if case == "waiting_input":
            event = {"event": "response_completed", "timestamp": at}
            persistence.response_cache_target("agent", live, event, ("complete", None))
            live.status, live.response_completed = case, True
            live.lifecycle_events.append(event)
        elif case == "paused":
            live.status, live.paused_at = case, at
            live.lifecycle_events.append({"event": "paused", "timestamp": at})
        return {"agent": loaded}

    monkeypatch.setattr(persistence._model, "_metadata_loaded", False)
    monkeypatch.setattr(persistence, "agent_metadata", cache)
    async def latest(_):
        if case in ("rearchived", "new_pause"):
            return loaded
        row = deepcopy(live)
        if case == "waiting_input":
            row.last_response_at = at
        return row

    monkeypatch.setattr(persistence, "_read_agent_metadata", latest)
    monkeypatch.setattr(persistence, "_load_metadata_from_postgres_async", snapshot)
    monkeypatch.setattr(persistence, "_hydrate_metadata_cache_async", AsyncMock())
    await persistence.load_metadata_async(force=True)
    loaded = cache["agent"]
    if case == "new_pause":
        assert (loaded.status, loaded.paused_at) == ("paused", "newer")
    elif case in ("paused", "waiting_input"):
        assert loaded.status == case
        assert loaded.lifecycle_events == live.lifecycle_events
        assert loaded.paused_at == (at if case == "paused" else None)
        assert loaded.response_completed == (case == "waiting_input")
        assert loaded.last_response_at == (at if case == "waiting_input" else None)
    else:
        assert loaded.status == ("archived" if case in ("optimistic", "rearchived") else "active")
        assert loaded.paused_at is None


@pytest.mark.asyncio
@pytest.mark.parametrize("complete", [True, False])
async def test_older_refresh_cannot_split_a_newer_registry_publication(monkeypatch, complete):
    from src import agent_metadata_model as model, agent_metadata_persistence as persistence

    def state(waiting):
        meta = persistence._metadata_from_agent_record(_fake_agent_row("agent"), "now")
        if waiting:
            meta.status, meta.response_completed, meta.last_response_at = "waiting_input", True, "t1"
            meta.lifecycle_events.append({"event": "response_completed", "timestamp": "t1"})
        return meta

    cache = {"agent": state(not complete)}
    old, new = state(not complete), state(complete)
    if not complete:
        new.last_response_at = "t1"
        new.lifecycle_events = old.lifecycle_events + [{"event": "resumed", "timestamp": "t2"}]
    hydrate = AsyncMock()
    first = True

    async def snapshot():
        nonlocal first
        if first:
            first = False
            await persistence.load_metadata_async(force=True)
            return {"agent": old}
        return {"agent": new}

    monkeypatch.setattr(model, "_metadata_loaded", False)
    monkeypatch.setattr(persistence._model, "_metadata_loaded", False)
    monkeypatch.setattr(persistence, "agent_metadata", cache)
    monkeypatch.setattr(persistence, "_load_metadata_from_postgres_async", snapshot)
    monkeypatch.setattr(persistence, "_hydrate_metadata_cache_async", hydrate)
    await persistence.load_metadata_async(force=True)
    await asyncio.sleep(0)
    assert cache["agent"].response_completed is complete
    assert cache["agent"].last_response_at == "t1"
    assert cache["agent"].status == ("waiting_input" if complete else "active")
    assert cache["agent"].lifecycle_events == new.lifecycle_events
    hydrate.assert_awaited_once_with({"agent": new})


@pytest.mark.parametrize("status", ["archived", "deleted", "active"])
@pytest.mark.parametrize("newer", [True, False])
@pytest.mark.asyncio
async def test_registry_mirror_order_is_independent_of_legacy_event_time(monkeypatch, status, newer):
    from src import agent_metadata_persistence as persistence

    loaded = persistence._metadata_from_agent_record(_fake_agent_row("agent"), "now")
    if status == "active":
        loaded.status = "archived"
    loaded.lifecycle_events = [{"event": "resumed", "timestamp": None}]
    fresh = deepcopy(loaded)
    if newer:
        fresh.status = status
    cache = {"agent": deepcopy(loaded)}

    async def snapshot():
        persistence.mirror_status_to_dict("agent", status)
        return {"agent": loaded}

    monkeypatch.setattr(persistence, "agent_metadata", cache)
    monkeypatch.setattr(persistence._model, "_metadata_loaded", False)
    monkeypatch.setattr(persistence, "_load_metadata_from_postgres_async", snapshot)
    monkeypatch.setattr(persistence, "_read_agent_metadata", AsyncMock(return_value=fresh))
    monkeypatch.setattr(persistence, "_hydrate_metadata_cache_async", AsyncMock())
    await persistence.load_metadata_async()
    assert cache["agent"].status == (status if newer else loaded.status)
    assert cache["agent"].lifecycle_events == [{"event": "resumed", "timestamp": None}]


def test_past_archive_time_cannot_reactivate_a_completed_agent():
    from src import agent_metadata_persistence as persistence

    live = persistence._metadata_from_agent_record(_fake_agent_row("agent"), "now")
    live.status, live.archived_at = "archived", "2026-01-01T00:00:03Z"
    live.status = "active"
    loaded = persistence._metadata_from_agent_record(_fake_agent_row("agent"), "now")
    loaded.status, loaded.response_completed = "waiting_input", True
    loaded.lifecycle_events = [{"event": "response_completed", "timestamp": "2026-01-01T00:00:01Z"}]
    persistence._merge_process_local(loaded, live)
    assert (loaded.status, loaded.response_completed) == ("waiting_input", True)


@pytest.mark.parametrize("stamp", [None, "legacy"])
def test_refresh_does_not_replay_unordered_delete_over_durable_resume(stamp):
    from src import agent_metadata_persistence as persistence

    live = persistence._metadata_from_agent_record(_fake_agent_row("agent"), "now")
    loaded = persistence._metadata_from_agent_record(_fake_agent_row("agent"), "now")
    live.status = "deleted"
    live.lifecycle_events.append({"event": "deleted", "timestamp": "2026-01-01T00:00:00Z"})
    durable = [{"event": "resumed", "timestamp": stamp}]
    loaded.lifecycle_events = durable.copy()
    persistence._merge_process_local(loaded, live)
    assert loaded.status == "active"
    assert loaded.lifecycle_events == durable


@pytest.mark.asyncio
@pytest.mark.parametrize("before", [None, "old"])
async def test_resume_keeps_durable_history_and_last_response(monkeypatch, before):
    from src import agent_metadata_model as model, agent_metadata_persistence as persistence
    from src.mcp_handlers.lifecycle import helpers

    live = persistence._metadata_from_agent_record(_fake_agent_row("agent"), "now")
    live.last_response_at = before
    loaded = persistence._metadata_from_agent_record(_fake_agent_row("agent"), "now")
    loaded.status, loaded.last_response_at, loaded.response_completed = "waiting_input", "new", True
    completion = {"event": "response_completed", "timestamp": "new"}
    storage = MagicMock(transition_response_state=AsyncMock(return_value="waiting_input"))
    history = [{"event": "check_in", "timestamp": i} for i in range(model.AgentMetadata.MAX_LIFECYCLE_EVENTS)]
    loaded.lifecycle_events = history[1:] + [completion]
    cache = {"agent": live}

    async def snapshot():
        previous, error = await helpers._resume_with_persistence(
            live, agent_uuid="agent", event_name="resumed", reason="user requested",
            target=("resume", None), error_response_id="agent", error_action="resume",
            storage_module=storage,
        )
        assert previous == "waiting_input" and error is None
        return {"agent": loaded}

    monkeypatch.setattr(model, "_metadata_loaded", False)
    monkeypatch.setattr(persistence, "agent_metadata", cache)
    async def latest(_):
        row = deepcopy(loaded)
        row.status, row.response_completed = "active", False
        event = storage.transition_response_state.await_args.kwargs["lifecycle_event"]
        row.lifecycle_events = row.lifecycle_events[1:] + [event]
        return row

    monkeypatch.setattr(persistence, "_read_agent_metadata", latest)
    monkeypatch.setattr(persistence, "_load_metadata_from_postgres_async", snapshot)
    monkeypatch.setattr(persistence, "_hydrate_metadata_cache_async", AsyncMock())
    monkeypatch.setattr(helpers, "_invalidate_agent_cache", AsyncMock())
    monkeypatch.setattr(model, "_emit_lifecycle_event", MagicMock())
    await persistence.load_metadata_async()
    resume = storage.transition_response_state.await_args.kwargs["lifecycle_event"]
    assert live.lifecycle_events == [resume]
    assert cache["agent"].status == "active"
    assert cache["agent"].last_response_at == "new"
    assert cache["agent"].lifecycle_events == history[2:] + [completion, resume]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["in_place", "replaced", "removed", "unchanged"])
async def test_hydration_rechecks_after_delayed_set(monkeypatch, change):
    from src import agent_metadata_persistence as persistence

    agent_id = "delayed"
    live = persistence._metadata_from_agent_record(_fake_agent_row(agent_id), "now")
    cache = {agent_id: live}
    redis = {}
    started, finish = asyncio.Event(), asyncio.Event()

    async def delayed_set(key, data, ttl):
        started.set()
        await finish.wait()
        redis[key] = data
        return True

    metadata_cache = AsyncMock()
    metadata_cache.set.side_effect = delayed_set
    metadata_cache.invalidate.side_effect = lambda key: redis.pop(key, None)
    monkeypatch.setattr(persistence, "agent_metadata", cache)
    monkeypatch.setattr("src.cache.get_metadata_cache", lambda: metadata_cache)
    async with asyncio.timeout(3), asyncio.TaskGroup() as group:
        group.create_task(persistence._hydrate_metadata_cache_async(dict(cache)))
        await started.wait()
        if change == "in_place":
            live.status = "waiting_input"
        elif change == "replaced":
            cache[agent_id] = persistence._metadata_from_agent_record(_fake_agent_row(agent_id), "later")
        elif change == "removed":
            del cache[agent_id]
        if change != "unchanged":
            await metadata_cache.invalidate(agent_id)
        finish.set()
    assert (agent_id in redis) == (change == "unchanged")


@pytest.mark.asyncio
async def test_no_per_agent_provisional_fetch():
    """is_lineage_provisional must NOT be called per agent during cold load.

    Pre-fix this fired N times (N = agent count) — the dominant cold-start
    cost. Post-fix the bulk get_provisional_lineage_set replaces it.
    """
    from src import agent_metadata_persistence
    from src import agent_metadata_model

    agent_ids = [f"agent-{i:04d}" for i in range(50)]
    agents = [_fake_agent_row(aid) for aid in agent_ids]
    identities = {aid: _fake_identity(aid) for aid in agent_ids}

    fake_db = MagicMock()
    fake_db.get_identities_batch = AsyncMock(return_value=identities)
    fake_db.get_provisional_lineage_set = AsyncMock(return_value=set())
    fake_db.is_lineage_provisional = AsyncMock(return_value=False)

    with patch("src.agent_storage.list_agents", new=AsyncMock(return_value=agents)), \
         patch("src.db.get_db", return_value=fake_db):
        agent_metadata_model._metadata_loaded = False
        agent_metadata_model.agent_metadata.clear()
        await agent_metadata_persistence.load_metadata_async()

    assert fake_db.get_provisional_lineage_set.await_count == 1, \
        "expected exactly one batch provisional read"
    assert fake_db.is_lineage_provisional.await_count == 0, \
        "per-agent is_lineage_provisional must not fire on cold load"


@pytest.mark.asyncio
async def test_loaded_flag_flips_before_cache_hydration():
    """`_metadata_loaded=True` must be set before metadata_cache.set runs.

    The ordering is what makes observe handlers cold-start fast: they
    `await load_metadata_async()`, hit the fast-path, and return without
    waiting on per-agent redis writes.
    """
    from src import agent_metadata_persistence
    from src import agent_metadata_model

    agent_ids = [f"agent-{i:04d}" for i in range(20)]
    agents = [_fake_agent_row(aid) for aid in agent_ids]
    identities = {aid: _fake_identity(aid) for aid in agent_ids}

    loaded_when_first_set: dict[str, Optional[bool]] = {"value": None}

    fake_cache = MagicMock()

    async def _tracking_set(agent_id: str, value: Any, ttl: int = 300) -> None:
        if loaded_when_first_set["value"] is None:
            loaded_when_first_set["value"] = bool(agent_metadata_model._metadata_loaded)

    fake_cache.set = AsyncMock(side_effect=_tracking_set)

    fake_db = MagicMock()
    fake_db.get_identities_batch = AsyncMock(return_value=identities)
    fake_db.get_provisional_lineage_set = AsyncMock(return_value=set())

    with patch("src.agent_storage.list_agents", new=AsyncMock(return_value=agents)), \
         patch("src.db.get_db", return_value=fake_db), \
         patch("src.cache.get_metadata_cache", return_value=fake_cache):
        agent_metadata_model._metadata_loaded = False
        agent_metadata_model.agent_metadata.clear()
        await agent_metadata_persistence.load_metadata_async()
        # Let the fire-and-forget hydration task run.
        for _ in range(3):
            await asyncio.sleep(0)

    assert loaded_when_first_set["value"] is True, \
        "_metadata_loaded must be True before any metadata_cache.set call"
    assert fake_cache.set.await_count == len(agent_ids), \
        "all agents must still get cache hydration eventually"


@pytest.mark.asyncio
async def test_provisional_lineage_propagates_to_trust_tier():
    """Agents in the provisional set must get the provisional-gate tier.

    The batch provisional set is the input; resolve_trust_tier's
    prefetched_provisional path is what consumes it. If the wiring breaks
    the provisional gate silently fails open, which is the bug R1 v3.3-D
    was added to prevent.
    """
    from src import agent_metadata_persistence
    from src import agent_metadata_model

    agent_ids = ["prov-agent", "regular-agent"]
    agents = [_fake_agent_row(aid) for aid in agent_ids]
    identities = {aid: _fake_identity(aid) for aid in agent_ids}

    fake_db = MagicMock()
    fake_db.get_identities_batch = AsyncMock(return_value=identities)
    fake_db.get_provisional_lineage_set = AsyncMock(return_value={"prov-agent"})
    fake_db.is_lineage_provisional = AsyncMock(return_value=False)

    with patch("src.agent_storage.list_agents", new=AsyncMock(return_value=agents)), \
         patch("src.db.get_db", return_value=fake_db):
        agent_metadata_model._metadata_loaded = False
        agent_metadata_model.agent_metadata.clear()
        await agent_metadata_persistence.load_metadata_async()

    prov = agent_metadata_model.agent_metadata.get("prov-agent")
    regular = agent_metadata_model.agent_metadata.get("regular-agent")
    assert prov is not None and regular is not None
    assert prov.trust_tier_num == 1, \
        "provisional agent must land at tier=1 via the gate"
    # The regular agent's tier depends on compute_trust_tier of its
    # metadata, but it must not be the provisional gate value with the
    # provisional source — the only invariant we assert here is that the
    # provisional gate did not apply to a non-provisional agent.
    assert regular.trust_tier != "provisional_lineage_gate"


def _paged_list_agents(rows):
    """A list_agents stand-in that honours limit/offset over ``rows``."""
    calls = []

    async def _list_agents(*, limit, offset=0, **kwargs):
        calls.append({"limit": limit, "offset": offset, **kwargs})
        return rows[offset:offset + limit]

    return _list_agents, calls


async def _load_with(rows, page_size):
    from src import agent_metadata_persistence

    fake_db = MagicMock()
    fake_db.get_identities_batch = AsyncMock(return_value={})
    fake_db.get_provisional_lineage_set = AsyncMock(return_value=set())
    list_agents, calls = _paged_list_agents(rows)
    with patch("src.agent_storage.list_agents", new=list_agents), \
         patch("src.db.get_db", return_value=fake_db), \
         patch.object(agent_metadata_persistence, "_LOAD_PAGE_SIZE", page_size):
        result = await agent_metadata_persistence._load_metadata_from_postgres_async()
    return result, calls


@pytest.mark.asyncio
async def test_loader_reads_past_one_page():
    """The registry has no row ceiling (#3246): a single capped read dropped
    the oldest identities, which sort last, once the table outgrew the cap."""
    rows = [_fake_agent_row(f"agent-{i:04d}") for i in range(25)]

    result, calls = await _load_with(rows, page_size=10)

    assert set(result) == {r.agent_id for r in rows}
    assert "agent-0024" in result, "the last-sorted (oldest) identity must load"
    assert [c["offset"] for c in calls] == [0, 10, 20]


@pytest.mark.asyncio
async def test_loader_stops_after_an_exactly_full_last_page():
    rows = [_fake_agent_row(f"agent-{i:04d}") for i in range(20)]

    result, calls = await _load_with(rows, page_size=10)

    assert len(result) == 20
    assert [c["offset"] for c in calls] == [0, 10, 20]


@pytest.mark.asyncio
async def test_deleted_rows_do_not_end_paging_early_and_stay_out_of_the_cache():
    """Deleted identities are filtered by the loader, not by list_agents, so
    a page thinned by deletions is not mistaken for the last page."""
    rows = [_fake_agent_row(f"agent-{i:04d}") for i in range(25)]
    for row in rows[:8]:
        row.status = "deleted"

    result, calls = await _load_with(rows, page_size=10)

    assert set(result) == {r.agent_id for r in rows[8:]}
    assert all(c["include_deleted"] is True for c in calls)
    assert all(c["include_archived"] and c["include_unparticipated"] for c in calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("event_name", ["unstuck", "quick_resumed", "resumed", "operator_resumed"])
@pytest.mark.parametrize("delayed_increment", [False, True])
async def test_detector_reset_beats_older_increment(monkeypatch, event_name, delayed_increment):
    from src import agent_metadata_persistence as persistence
    from src.mcp_handlers.lifecycle import helpers

    stamp = "2026-01-01T00:00:00Z"
    live = persistence._metadata_from_agent_record(_fake_agent_row("agent"), stamp)
    page = persistence._metadata_from_agent_record(_fake_agent_row("agent"), stamp)
    cache = {"agent": live}
    update = persistence.CommittedUpdate(2, stamp, (stamp,), ("guide",))
    storage = MagicMock(transition_response_state=AsyncMock(return_value="active"))
    monkeypatch.setattr(helpers, "_invalidate_agent_cache", AsyncMock())
    monkeypatch.setattr(persistence._model, "_emit_lifecycle_event", MagicMock())
    monkeypatch.setattr(persistence._model, "_metadata_loaded", False)
    monkeypatch.setattr(persistence, "agent_metadata", cache)
    monkeypatch.setattr(persistence, "_hydrate_metadata_cache_async", AsyncMock())

    async def snapshot():
        if not delayed_increment:
            update.publish("agent", live)
        previous, error = await helpers._resume_with_persistence(
            live, agent_uuid="agent", event_name=event_name, reason="reset",
            target=("recover", None), error_response_id="agent", error_action="resume",
            storage_module=storage,
        )
        assert previous == "active" and error is None
        if delayed_increment:
            update.publish("agent", live)
            assert live.recent_update_timestamps == live.recent_decisions == []
        return {"agent": page}

    async def latest(_):
        row = _fake_agent_row("agent")
        row.metadata.update(total_updates=2, recent_update_timestamps=[stamp], recent_decisions=["guide"],
                            lifecycle_events=[storage.transition_response_state.await_args.kwargs["lifecycle_event"]])
        return persistence._metadata_from_agent_record(row, stamp)

    monkeypatch.setattr(persistence, "_read_agent_metadata", latest)
    monkeypatch.setattr(persistence, "_load_metadata_from_postgres_async", snapshot)
    await persistence.load_metadata_async(force=True)
    page = cache["agent"]
    assert page.total_updates == 2
    assert page.recent_update_timestamps == page.recent_decisions == []


@pytest.mark.asyncio
@pytest.mark.parametrize("newer", [False, True])
async def test_missed_dialectic_pause_preserves_condition_tail(monkeypatch, newer):
    from src import agent_metadata_persistence as persistence

    live = persistence._metadata_from_agent_record(_fake_agent_row("agent"), "now")
    page = persistence._metadata_from_agent_record(_fake_agent_row("agent"), "now")
    cache = {"agent": live}
    event = {"event": "resumed", "timestamp": "2026-01-01T00:00:02Z", "reason": "review"}
    live.loop_detected_at = page.loop_detected_at = "2026-01-01T00:00:00Z"
    live.loop_cooldown_until = page.loop_cooldown_until = "2026-01-01T00:01:00Z"
    monkeypatch.setattr(persistence._model, "_emit_lifecycle_event", MagicMock())
    if newer:
        page.lifecycle_events.append(event)
        page.dialectic_conditions = ["later"]

    async def snapshot():
        persistence.publish_dialectic_release("agent", live, "token", event, ["committed"])
        return {"agent": page}

    hydrate = AsyncMock()
    monkeypatch.setattr(persistence._model, "_metadata_loaded", False)
    monkeypatch.setattr(persistence, "agent_metadata", cache)
    monkeypatch.setattr(persistence, "_read_agent_metadata",
                        AsyncMock(side_effect=lambda _: page if newer else deepcopy(live)))
    monkeypatch.setattr(persistence, "_load_metadata_from_postgres_async", snapshot)
    monkeypatch.setattr(persistence, "_hydrate_metadata_cache_async", hydrate)
    await persistence.load_metadata_async(force=True)
    await asyncio.sleep(0)
    page = cache["agent"]
    assert hydrate.await_args.args[0]["agent"] is page
    assert page.dialectic_conditions == (["later"] if newer else ["committed"])
    assert live.lifecycle_events == [event]
    assert live.loop_detected_at is live.loop_cooldown_until is None
    assert persistence._model._emit_lifecycle_event.call_count == 1
    if not newer:
        assert page.loop_detected_at is page.loop_cooldown_until is None
    else:
        assert page.loop_cooldown_until is not None


@pytest.mark.asyncio
async def test_older_fill_cannot_become_a_local_archive(monkeypatch):
    from src import agent_metadata_persistence as persistence

    live, older, newer = [persistence._metadata_from_agent_record(_fake_agent_row("agent"), "now")
                          for _ in range(3)]
    older.status, older.archived_at = "archived", "2026-01-01T00:00:00Z"
    cache = {"agent": live}
    first, second, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def snapshot():
        if not first.is_set():
            first.set()
            await second.wait()
            return {"agent": older}
        live.add_recent_update("2026-01-01T00:00:01Z", "guide")
        second.set()
        await release.wait()
        return {"agent": newer}

    monkeypatch.setattr(persistence._model, "_metadata_loaded", False)
    monkeypatch.setattr(persistence, "agent_metadata", cache)
    monkeypatch.setattr(persistence, "_load_metadata_from_postgres_async", snapshot)
    monkeypatch.setattr(persistence, "_hydrate_metadata_cache_async", AsyncMock())
    r1 = asyncio.create_task(persistence.load_metadata_async(force=True))
    await first.wait()
    r2 = asyncio.create_task(persistence.load_metadata_async(force=True))
    await r1
    release.set()
    await r2
    assert cache["agent"] is newer
    assert (newer.status, newer.archived_at) == ("active", None)


@pytest.mark.parametrize("status", ["paused", "waiting_input", "cold"])
@pytest.mark.asyncio
async def test_reactivation_supersedes_prearchive_cache(monkeypatch, status):
    from src import agent_metadata_persistence as persistence

    live = persistence._metadata_from_agent_record(_fake_agent_row("agent"), "now")
    live.status = status
    live.paused_at = "old" if status == "paused" else None
    live.response_completed = status == "waiting_input"
    cache = {} if status == "cold" else {"agent": live}
    page = persistence._metadata_from_agent_record(_fake_agent_row("agent"), "now")
    page.status, page.response_completed = "archived", True

    async def snapshot():
        persistence.mirror_status_to_dict("agent", "active", reactivated=True)
        if status == "cold":
            live.status = "archived"
            assert await persistence.read_cached_metadata(AsyncMock(), "agent") is None
        else:
            assert (live.status, live.paused_at, live.response_completed) == ("active", None, False)
        return {"agent": page}

    monkeypatch.setattr(persistence._model, "_metadata_loaded", False)
    monkeypatch.setattr(persistence, "agent_metadata", cache)
    fresh = persistence._metadata_from_agent_record(_fake_agent_row("agent"), "now")
    monkeypatch.setattr(persistence, "_read_agent_metadata", AsyncMock(return_value=fresh))
    monkeypatch.setattr(persistence, "_load_metadata_from_postgres_async", snapshot)
    monkeypatch.setattr(persistence, "_hydrate_metadata_cache_async", AsyncMock())
    await persistence.load_metadata_async(force=True)
    page = cache["agent"]
    assert (page.status, page.paused_at, page.response_completed) == ("active", None, False)


@pytest.mark.parametrize("repeat", [False, True])
@pytest.mark.asyncio
async def test_overlapping_reads_keep_process_cooldown(monkeypatch, repeat):
    from src import agent_metadata_persistence as persistence

    live, first, second = [persistence._metadata_from_agent_record(_fake_agent_row("agent"), "now")
                           for _ in range(3)]
    old, update, refused, until = [f"2026-01-01T00:00:0{i}Z" for i in range(4)]
    for page in (first, second):
        page.add_recent_update(update, "guide")
    if repeat:
        live.add_recent_update(update, "guide")
        live.loop_detected_at = first.loop_detected_at = second.loop_detected_at = old
    cache = {"agent": live}
    started, changed, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def snapshot():
        if not started.is_set():
            started.set()
            await changed.wait()
            return {"agent": first}
        live.loop_detected_at = old if repeat else refused
        live.loop_cooldown_until = until
        live.loop_incidents = [{"detected_at": refused}]
        changed.set()
        await release.wait()
        return {"agent": second}

    monkeypatch.setattr(persistence._model, "_metadata_loaded", False)
    monkeypatch.setattr(persistence, "agent_metadata", cache)
    monkeypatch.setattr(persistence, "_load_metadata_from_postgres_async", snapshot)
    monkeypatch.setattr(persistence, "_hydrate_metadata_cache_async", AsyncMock())
    r1 = asyncio.create_task(persistence.load_metadata_async(force=True))
    await started.wait()
    r2 = asyncio.create_task(persistence.load_metadata_async(force=True))
    await r1
    release.set()
    await r2
    for page in (first, second):
        assert page.recent_update_timestamps == [update]
        assert page.loop_cooldown_until == until
    assert second.loop_incidents == live.loop_incidents


@pytest.mark.parametrize("equal", [True, False])
def test_committed_window_trimmed_at_cross_worker_reset(equal):
    from src import agent_metadata_persistence as persistence

    old, reset, new = [f"2026-01-01T00:00:0{i}Z" for i in range(3)]
    target = persistence._metadata_from_agent_record(_fake_agent_row("agent"), old)
    target.lifecycle_events = [{"event": "unstuck", "timestamp": reset}]
    latest = reset if equal else new
    persistence.CommittedUpdate(2, latest, (old, latest), ("guide", "proceed")).apply(target)
    assert target.total_updates == 2
    assert target.recent_update_timestamps == ([] if equal else [new])
    assert target.recent_decisions == ([] if equal else ["proceed"])


@pytest.mark.parametrize("during_merge", [True, False])
def test_legacy_event_cannot_break_publication(during_merge):
    from src import agent_metadata_persistence as persistence

    stamp = "2026-01-01T00:00:00Z"
    live, page = [persistence._metadata_from_agent_record(_fake_agent_row("agent"), stamp)
                  for _ in range(2)]
    page.lifecycle_events = [None, "legacy"]
    if during_merge:
        live.add_recent_update(stamp, "guide")
        persistence._merge_process_local(page, live)
    else:
        persistence.CommittedUpdate(2, stamp, (stamp,), ("guide",)).apply(page)
        assert (page.total_updates, page.recent_decisions) == (2, ["guide"])
    assert page.lifecycle_events == [None, "legacy"]


@pytest.mark.asyncio
@pytest.mark.parametrize("replacement", [False, True])
async def test_rejected_response_never_follows_new_pause_in_refresh(monkeypatch, replacement):
    from src import agent_metadata_persistence as persistence
    from src.mcp_handlers.lifecycle import helpers

    old, new = "2026-01-01T00:00:00Z", "2026-01-01T00:00:02Z"
    live, page, other = [persistence._metadata_from_agent_record(_fake_agent_row("agent"), old)
                         for _ in range(3)]
    cache = {"agent": live}
    page.status, page.paused_at = "paused", old
    event = {"event": "paused", "timestamp": new}

    async def commit(*args, **kwargs):
        current = other if replacement else live
        cache["agent"] = current
        assert persistence.accept_committed_pause("agent", current, event)
        current.status, current.paused_at = "paused", new
        current.lifecycle_events.append(event)
        return "waiting_input"

    async def snapshot():
        await helpers._resume_with_persistence(
            live, agent_uuid="agent", event_name="resumed", reason="test",
            target=("resume", None), error_response_id="agent", error_action="resume",
            storage_module=MagicMock(transition_response_state=commit),
        )
        return {"agent": page}

    monkeypatch.setattr(helpers, "_invalidate_agent_cache", AsyncMock())
    monkeypatch.setattr(persistence._model, "_metadata_loaded", False)
    monkeypatch.setattr(persistence, "agent_metadata", cache)
    monkeypatch.setattr(persistence, "_read_agent_metadata", AsyncMock(side_effect=lambda _: deepcopy(cache["agent"])))
    monkeypatch.setattr(persistence, "_load_metadata_from_postgres_async", snapshot)
    monkeypatch.setattr(persistence, "_hydrate_metadata_cache_async", AsyncMock())
    await persistence.load_metadata_async(force=True)
    page = cache["agent"]
    assert (page.status, page.paused_at, page.lifecycle_events) == ("paused", new, [event])


@pytest.mark.parametrize("status", ["paused", "waiting_input"])
def test_reactivation_protects_new_generation_during_commit(monkeypatch, status):
    from src import agent_metadata_persistence as persistence

    live = persistence._metadata_from_agent_record(_fake_agent_row("agent"), "now")
    live.status = status
    field = "paused_at" if status == "paused" else "last_response_at"
    setattr(live, field, "old")
    observed = persistence.cached_lifecycle(live)
    monkeypatch.setattr(persistence, "agent_metadata", {"agent": live})
    setattr(live, field, "new")
    assert not persistence.mirror_status_to_dict("agent", "active", reactivated=True, observed=observed)
    assert (live.status, getattr(live, field)) == (status, "new")


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["clock_skew", "legacy", "intervening_event", "archived", "deleted", "rearchived"])
async def test_registry_commit_during_paging_uses_one_authoritative_row(monkeypatch, case):
    from datetime import datetime, timezone
    from src import agent_metadata_persistence as p

    page, live, other = [p._metadata_from_agent_record(_fake_agent_row(key), "now")
                         for key in ("agent", "agent", "other")]
    row = _fake_agent_row("agent")
    row.updated_at = datetime(2001, 1, 1, tzinfo=timezone.utc)
    row.registry_version = 2
    cold = case in {"archived", "deleted", "rearchived"}
    cache = {} if cold else {"agent": live}
    read = AsyncMock(return_value=row)
    hydrate = AsyncMock()
    monkeypatch.setattr("src.agent_storage.get_agent", read)
    monkeypatch.setattr("src.db.get_db", lambda: MagicMock(get_agent_label=AsyncMock(return_value=None)))
    monkeypatch.setattr(p, "agent_metadata", cache)
    monkeypatch.setattr(p._model, "_metadata_loaded", False)
    monkeypatch.setattr(p, "_hydrate_metadata_cache_async", hydrate)

    async def snapshot():
        if case in ("clock_skew", "rearchived"):
            page.status = live.status = "archived"
            page._registry_version = live._registry_version = 1
            p.mirror_status_to_dict("agent", "active", reactivated=True)
            if case == "clock_skew":
                assert live.status == "active"
            else:
                row.status = "archived"
                current = await p.load_agent_metadata_from_postgres("agent")
                assert current.status == "archived"
                assert current._registry_version == row.registry_version
                cache["agent"] = current
        elif case in ("archived", "deleted"):
            row.status = case
            p.mirror_status_to_dict("agent", case)
            # A Redis copy from before the write tries to fill a cold slot.
            redis = MagicMock(get=AsyncMock(return_value=live.to_dict()))
            if await p.read_cached_metadata(redis, "agent"):
                cache["agent"] = live
            assert "agent" not in cache or cache["agent"].status == case
        else:
            page.lifecycle_events = ["legacy" if case == "legacy" else
                                     {"event": "resumed", "timestamp": "2099-01-01T00:00:00Z"}]
            event = {"event": "paused", "timestamp": "2026-01-01T00:00:00Z"}
            assert p.accept_committed_pause("agent", live, event)
            row.status = live.status = "paused"
            live.paused_at = event["timestamp"]
            live.lifecycle_events = [event]
            row.metadata.update(paused_at=live.paused_at, lifecycle_events=[*page.lifecycle_events, event])
        return {"agent": page, "other": other}

    monkeypatch.setattr(p, "_load_metadata_from_postgres_async", snapshot)
    await p.load_metadata_async(force=True)
    await asyncio.sleep(0)
    for view in (cache, hydrate.await_args.args[0]):
        assert view["other"] is other
        if case == "deleted":
            assert "agent" not in view
        else:
            assert view["agent"].status == row.status
            assert view["agent"].lifecycle_events == row.metadata.get("lifecycle_events", [])
    assert read.await_count == 1 + int(case == "rearchived")
    assert all(call.args == ("agent",) for call in read.await_args_list)


@pytest.mark.asyncio
@pytest.mark.parametrize("timing", ["during_reread", "cancel", "failed", "hot", "newer_fill"])
async def test_reread_preserves_live_until_stable(monkeypatch, timing):
    from src import agent_metadata_persistence as p

    live, page, fresh, other = [p._metadata_from_agent_record(_fake_agent_row(key), "now")
                               for key in ("agent", "agent", "agent", "other")]
    cache = {"agent": live}
    hydrate = AsyncMock()
    monkeypatch.setattr(p, "agent_metadata", cache)
    monkeypatch.setattr(p._model, "_metadata_loaded", False)
    monkeypatch.setattr(p, "_hydrate_metadata_cache_async", hydrate)
    live._registry_version = 2
    page._registry_version = 1
    fresh._registry_version = 3

    async def snapshot():
        if timing != "newer_fill":
            p.mirror_status_to_dict("agent", "archived")
        return {"agent": page, "other": other}

    async def latest(key):
        assert key == "agent" and cache[key] is live
        if timing == "cancel":
            raise asyncio.CancelledError
        if timing == "failed":
            raise ConnectionError("registry unavailable")
        if timing == "hot" or (timing == "during_reread" and lookup.await_count == 1):
            assert lookup.await_count <= 3
            p.mirror_status_to_dict(key, "active", reactivated=True)
            return page
        fresh.label = "current"
        return fresh

    lookup = AsyncMock(side_effect=latest)
    monkeypatch.setattr(p, "_read_agent_metadata", lookup)
    monkeypatch.setattr(p, "_load_metadata_from_postgres_async", snapshot)
    if timing == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await p.load_metadata_async(force=True)
        assert cache == {"agent": live}
        hydrate.assert_not_called()
    else:
        await p.load_metadata_async(force=True)
        await asyncio.sleep(0)
        assert cache["other"] is other
        if timing in ("failed", "hot"):
            assert cache["agent"] is live
            assert "agent" not in hydrate.await_args.args[0]
        else:
            assert cache["agent"] is fresh
            assert lookup.await_count == (2 if timing == "during_reread" else 1)
    assert not p._refresh_changes


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["redis", "registry"])
async def test_cold_read_discards_fill_invalidated_during_await(monkeypatch, source):
    from src import agent_metadata_persistence as p

    monkeypatch.setattr(p, "agent_metadata", {})
    stale, fresh = [p._metadata_from_agent_record(_fake_agent_row("agent"), "now") for _ in range(2)]
    fresh.status = "archived"

    async def read(key):
        if lookup.await_count == 1:
            p.mirror_status_to_dict(key, "archived")
            return stale
        return fresh

    lookup = AsyncMock(side_effect=read)
    if source == "redis":
        assert await p.read_cached_metadata(MagicMock(get=lookup), "agent") is None
    else:
        monkeypatch.setattr(p, "_read_agent_metadata", lookup)
        assert await p.load_agent_metadata_from_postgres("agent") is fresh
    assert not p._refresh_changes


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["settled", "final", "other_during_final", "deleted"])
async def test_newer_individual_fill_during_targeted_read(monkeypatch, when):
    from src import agent_metadata_persistence as p

    def row(key, version):
        meta = p._metadata_from_agent_record(_fake_agent_row(key), "now")
        meta._registry_version = version
        return meta

    key = "other" if when == "other_during_final" else "agent"
    cache = {}
    fill = row(key, 3)
    fill.status = "archived"
    hydrate = AsyncMock()

    async def page():
        if when == "deleted":
            cache[key] = fill
        else:
            p.mark_registry_change("agent")
        return {name: row(name, 1) for name in ("agent", "other")}

    async def latest(requested):
        if when == "deleted":
            return None
        if when == "settled" and lookup.await_count == 2:
            return row(requested, 4)
        if when != "settled" and lookup.await_count < 3:
            p.mark_registry_change(requested)
        else:
            cache[key] = fill
        return row(requested, 2)

    lookup = AsyncMock(side_effect=latest)
    monkeypatch.setattr(p, "agent_metadata", cache)
    monkeypatch.setattr(p._model, "_metadata_loaded", False)
    monkeypatch.setattr(p, "_hydrate_metadata_cache_async", hydrate)
    monkeypatch.setattr(p, "_load_metadata_from_postgres_async", page)
    monkeypatch.setattr(p, "_read_agent_metadata", lookup)
    await p.load_metadata_async(force=True)
    await asyncio.sleep(0)
    if when == "deleted":
        assert key not in cache
        assert key not in hydrate.await_args.args[0]
    elif when == "settled":
        assert lookup.await_count == 2
        assert cache[key]._registry_version == 4
        assert hydrate.await_args.args[0][key] is cache[key]
    else:
        assert lookup.await_count == 3
        assert cache[key] is fill
        assert key not in hydrate.await_args.args[0]


@pytest.mark.parametrize("event", ["resumed", "pause_auto_expired", "pause_metadata_reconciled", None])
@pytest.mark.parametrize("incident", [1, 2, 3])
def test_registry_cooldown_clear_preserves_only_later_refusals(event, incident):
    from src import agent_metadata_persistence as p

    old, before, cleared, after, until = [f"2026-01-01T00:00:0{i}Z" for i in range(5)]
    row = _fake_agent_row("agent")
    row.metadata.update(recent_update_timestamps=[old], recent_decisions=["guide"])
    if event:
        row.metadata["lifecycle_events"] = [{"event": event, "timestamp": cleared}]
    live = p._metadata_from_agent_record(_fake_agent_row("agent"), old)
    row.registry_version = 3
    row.metadata["loop_clear_id"] = cleared  # survives a trimmed event history
    loaded = p._metadata_from_agent_record(row, cleared)
    # Wall clocks deliberately disagree with the registry order.
    refused = (after, cleared, before)[incident - 1]
    live.loop_detected_at, live.loop_cooldown_until = refused, until
    live.loop_incidents = [{"detected_at": refused, "registry_version": incident}]
    p._merge_process_local(loaded, live)
    assert loaded.loop_detected_at == (refused if incident == 3 else None)
    assert loaded.loop_cooldown_until == (until if incident == 3 else None)
    assert loaded.recent_update_timestamps == [old]
    assert loaded.recent_decisions == ["guide"]


@pytest.mark.asyncio
async def test_reactivation_respects_unobserved_active_pause(monkeypatch):
    from src import agent_metadata_persistence as p

    live = p._metadata_from_agent_record(_fake_agent_row("agent"), "now")
    monkeypatch.setattr(p, "agent_metadata", {"agent": live})
    observed = p.cached_lifecycle(None)
    live.paused_at = "new-hold"
    read = AsyncMock(return_value=deepcopy(live))
    monkeypatch.setattr(p, "load_agent_metadata_from_postgres", read)
    assert not await p.publish_reactivation("agent", observed)
    read.assert_awaited_once_with("agent")
    assert live.paused_at == "new-hold"


@pytest.mark.asyncio
async def test_redis_fill_retains_registry_evidence_without_exposing_it():
    from src import agent_metadata_persistence as p

    row = _fake_agent_row("agent")
    row.registry_version = 11
    row.metadata["loop_clear_id"] = "old"
    meta = p._metadata_from_agent_record(row, "now")
    redis = AsyncMock()
    await p.cache_current_metadata(redis, {"agent": meta}, "agent", meta)
    redis.get.return_value = redis.set.await_args.args[1]
    restored = await p.read_cached_metadata(redis, "agent")
    assert restored._registry_version == 11
    assert restored._loop_clear_id == "old"
    assert "_registry_version" not in restored.to_dict()
    assert "_loop_clear_id" not in restored.to_dict()


@pytest.mark.asyncio
@pytest.mark.parametrize("race", ["unrelated", "version", "during_reread", "failed", "deleted"])
async def test_registry_write_reconciles_only_conflicting_rows(monkeypatch, race):
    from src import agent_metadata_persistence as p

    live = p._metadata_from_agent_record(_fake_agent_row("agent"), "now")
    live._registry_version = 1
    cache = {"agent": live}
    redis = AsyncMock()
    fresh = deepcopy(live)
    fresh.status, fresh._registry_version = "waiting_input", 3

    async def lookup(key):
        assert await p.read_cached_metadata(redis, key) is None
        if race == "failed":
            raise ConnectionError("registry unavailable")
        if race == "during_reread" and read.await_count == 1:
            p.mark_registry_change(key)
            return live
        return None if race == "deleted" else fresh

    read = AsyncMock(side_effect=lookup)
    monkeypatch.setattr(p, "agent_metadata", cache)
    monkeypatch.setattr(p, "_read_agent_metadata", read)
    monkeypatch.setattr("src.cache.get_metadata_cache", lambda: redis)
    with p.track_registry_write("agent") as write:
        if race == "version":
            cache["agent"] = deepcopy(live)
            cache["agent"]._registry_version = 2
        else:
            p.mark_registry_change("other" if race == "unrelated" else "agent")

    assert await write.can_publish() is (race == "unrelated")
    if race == "unrelated":
        redis.invalidate.assert_not_called()
        read.assert_not_called()
        assert cache["agent"] is live
    else:
        redis.invalidate.assert_awaited_once_with("agent")
        redis.get.assert_not_called()
        assert read.await_count == (2 if race == "during_reread" else 1)
        if race in ("failed", "deleted"):
            assert "agent" not in cache
        else:
            assert cache["agent"] is fresh
    assert not p._refresh_changes


@pytest.mark.asyncio
@pytest.mark.parametrize("later_pause", [True, False])
@pytest.mark.parametrize("check_gate", [True, False])
async def test_ttl_expiry_after_registry_invalidation(monkeypatch, later_pause, check_gate):
    from src import agent_metadata_persistence as p
    from src.mcp_handlers.support import pause_ttl

    audit = MagicMock()
    monkeypatch.setattr("src.mcp_handlers.support.pause_ttl._emit_audit", audit)
    live = p._metadata_from_agent_record(_fake_agent_row("agent"), "now")
    token = "2026-01-01T00:00:01+00:00"
    live.status, live.paused_at = "paused", token
    fresh = deepcopy(live)
    fresh.status, fresh.paused_at = ("paused", "second") if later_pause else ("active", None)
    cache = {"agent": live}

    async def expire(key, **kwargs):
        p.mark_registry_change(key)
        return {"applied": True}

    monkeypatch.setattr(p, "agent_metadata", cache)
    monkeypatch.setattr(p, "_read_agent_metadata", AsyncMock(return_value=fresh))
    monkeypatch.setattr("src.cache.get_metadata_cache", lambda: AsyncMock())
    monkeypatch.setattr("src.agent_storage.expire_pause_if_token", expire)
    if check_gate:
        assert await pause_ttl.maybe_auto_expire_pause_async("agent", live) is (not later_pause)
    else:
        assert await pause_ttl._expire_pause_durably("agent", live, token) is True
    audit.assert_called_once_with("agent", token)
    assert cache["agent"] is fresh
    assert (fresh.status, fresh.paused_at) == (("paused", "second") if later_pause else ("active", None))


@pytest.mark.asyncio
@pytest.mark.parametrize("cold", [False, True])
async def test_evicted_or_missing_unversioned_slot_blocks_publication(monkeypatch, cold):
    from src import agent_metadata_persistence as p

    cache = {} if cold else {"agent": SimpleNamespace(_registry_version=0)}
    monkeypatch.setattr(p, "agent_metadata", cache)
    monkeypatch.setattr("src.cache.get_metadata_cache", lambda: AsyncMock())
    with p.track_registry_write("agent") as write:
        cache.clear()
    assert not await write.can_publish()
    assert not cache


@pytest.mark.asyncio
@pytest.mark.parametrize(("cold", "version"), [(True, 0), (True, 3), (False, 0), (False, -1)])
async def test_unobserved_or_unversioned_entries_require_reconciliation(monkeypatch, cold, version):
    from src import agent_metadata_persistence as p

    live = p._metadata_from_agent_record(_fake_agent_row("agent"), "now")
    live._registry_version = version
    fresh = deepcopy(live)
    fresh.status, fresh._registry_version = "paused", 4
    cache = {} if cold else {"agent": live}
    redis = AsyncMock()
    monkeypatch.setattr(p, "agent_metadata", cache)
    monkeypatch.setattr(p, "_read_agent_metadata", AsyncMock(return_value=fresh))
    monkeypatch.setattr("src.cache.get_metadata_cache", lambda: redis)
    with p.track_registry_write("agent") as write:
        cache["agent"] = live
    assert write.changed
    assert not await write.can_publish()
    redis.invalidate.assert_awaited_once_with("agent")
    assert cache["agent"] is fresh


@pytest.mark.asyncio
@pytest.mark.parametrize("race", ["pending", "reload", "delayed_set", "unversioned"])
async def test_redis_fill_requires_a_stable_version(monkeypatch, race):
    from src import agent_metadata_persistence as p

    live = p._metadata_from_agent_record(_fake_agent_row("agent"), "now")
    live._registry_version = 0 if race == "unversioned" else 1
    cache = {"agent": live}
    redis = AsyncMock()
    redis.set.return_value = True
    monkeypatch.setattr(p, "agent_metadata", cache)
    monkeypatch.setattr("src.cache.get_metadata_cache", lambda: redis)
    fills = []

    async def fill():
        fills.append(await p.cache_current_metadata(redis, cache, "agent", live))

    async def reload(key):
        redis.invalidate.assert_awaited_once_with(key)
        await fill()
        return None

    async def delayed_set(*args, **kwargs):
        p.mark_registry_change("agent")
        return True

    if race == "reload":
        monkeypatch.setattr(p, "_read_agent_metadata", reload)
        with p.track_registry_write("agent") as write:
            p.mark_registry_change("agent")
        assert not await write.can_publish()
    elif race == "pending":
        with p.track_registry_write("agent"):
            await fill()
    else:
        redis.set.side_effect = delayed_set
        await fill()
    assert fills == [False]
    if race == "delayed_set":
        redis.invalidate.assert_awaited_once_with("agent")
    else:
        redis.set.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [None, 0, -1, True, "3"])
async def test_unversioned_cache_cannot_supply_a_cold_baseline(monkeypatch, version):
    from src import agent_metadata_persistence as p

    live = p._metadata_from_agent_record(_fake_agent_row("agent"), "now")
    live._registry_version = version
    redis = AsyncMock()
    redis.get.return_value = dict(live.to_dict(), _registry_version=version)
    monkeypatch.setattr("src.cache.get_metadata_cache", lambda: redis)
    monkeypatch.setattr(p, "agent_metadata", {})
    assert await p.read_cached_metadata(redis, "agent") is None
    with p.track_registry_write("agent") as write:
        pass
    assert not await write.can_publish(cold_fill=live)
    assert not p.agent_metadata


@pytest.mark.asyncio
async def test_evicted_null_version_cannot_be_mistaken_for_a_cold_start(monkeypatch):
    from src import agent_metadata_persistence as p

    cache = {"agent": SimpleNamespace(_registry_version=None)}
    monkeypatch.setattr(p, "agent_metadata", cache)
    monkeypatch.setattr("src.cache.get_metadata_cache", lambda: AsyncMock())
    with p.track_registry_write("agent") as write:
        cache.clear()
    assert not await write.can_publish(cold_fill=SimpleNamespace(_registry_version=1))
    assert not cache


@pytest.mark.asyncio
@pytest.mark.parametrize("field,value", [("notes", "archive requested"), ("tags", ["updated"]), ("purpose", "new")])
async def test_refresh_rereads_committed_metadata_only_update(monkeypatch, field, value):
    from src import agent_metadata_persistence as p, agent_storage

    db = AsyncMock()
    live = p._metadata_from_agent_record(_fake_agent_row("agent"), "now")
    cache = {"agent": live}
    fresh = deepcopy(live)
    fresh._registry_version = 2
    setattr(fresh, field, value)
    read = AsyncMock(return_value=fresh)

    async def snapshot():
        old = deepcopy(live)
        assert await agent_storage.update_agent("agent", **{field: value})
        setattr(live, field, value)
        return {"agent": old}

    monkeypatch.setattr(agent_storage, "get_db", lambda: db)
    monkeypatch.setattr(p, "agent_metadata", cache)
    monkeypatch.setattr(p, "_load_metadata_from_postgres_async", snapshot)
    monkeypatch.setattr(p, "_read_agent_metadata", read)
    monkeypatch.setattr(p, "_hydrate_metadata_cache_async", AsyncMock())
    await p.load_metadata_async(force=True)
    read.assert_awaited_once_with("agent")
    assert getattr(cache["agent"], field) == value


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", [
    "operator_reconciliation_required", "terminal_agent_status", "durable_identity_missing",
])
async def test_ttl_refusal_survives_an_unversioned_cache(monkeypatch, reason):
    from src import agent_metadata_persistence as p
    from src.mcp_handlers.support import pause_ttl

    live = p._metadata_from_agent_record(_fake_agent_row("agent"), "now")
    live._registry_version = 0
    live.status, live.paused_at = "paused", "first"
    cache = {"agent": live}
    audit = MagicMock()
    read = AsyncMock(return_value=None)
    monkeypatch.setattr(p, "agent_metadata", cache)
    monkeypatch.setattr(p, "_read_agent_metadata", read)
    monkeypatch.setattr("src.cache.get_metadata_cache", lambda: AsyncMock())
    monkeypatch.setattr(pause_ttl, "_emit_audit", audit)
    monkeypatch.setattr("src.agent_storage.expire_pause_if_token",
                        AsyncMock(return_value={"applied": False, "reason": reason}))
    assert not await pause_ttl._expire_pause_durably("agent", live, "first")
    recovery = pause_ttl.paused_refusal_recovery(live, "agent")
    assert recovery["durable_reconciliation"]["reason"] == reason
    audit.assert_not_called()
    read.assert_not_awaited()
    assert cache["agent"] is live


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["update_agent", "delete_agent"])
@pytest.mark.parametrize("raises", [True, False])
async def test_partial_status_write_invalidates_refresh_and_redis_fill(monkeypatch, method, raises):
    from src import agent_metadata_persistence as p, agent_storage

    live = p._metadata_from_agent_record(_fake_agent_row("agent"), "now")
    cache = {"agent": live}
    fresh = deepcopy(live) if method == "update_agent" else None
    if fresh:
        fresh._registry_version = 2
    read = AsyncMock(return_value=fresh)
    db, redis = AsyncMock(), AsyncMock()
    first, second = ((db.update_agent_fields, db.update_identity_metadata) if method == "update_agent"
                     else (db.update_identity_status, db.update_agent_fields))
    first.return_value = True
    second.return_value = False
    if raises:
        second.side_effect = RuntimeError("second write failed")

    async def delayed_set(key, payload, ttl):
        operation = (agent_storage.update_agent(key, notes="new") if method == "update_agent"
                     else agent_storage.delete_agent(key))
        if raises:
            with pytest.raises(RuntimeError, match="second write failed"):
                await operation
        else:
            assert not await operation
        return True

    async def snapshot():
        stale = deepcopy(live)
        assert not await p.cache_current_metadata(redis, cache, "agent", live)
        return {"agent": stale}

    redis.set.side_effect = delayed_set
    monkeypatch.setattr(agent_storage, "get_db", lambda: db)
    monkeypatch.setattr("src.cache.get_metadata_cache", lambda: redis)
    monkeypatch.setattr(p, "agent_metadata", cache)
    monkeypatch.setattr(p, "_load_metadata_from_postgres_async", snapshot)
    monkeypatch.setattr(p, "_read_agent_metadata", read)
    monkeypatch.setattr(p, "_hydrate_metadata_cache_async", AsyncMock())
    await p.load_metadata_async(force=True)
    first.assert_awaited_once()
    second.assert_awaited_once()
    # The partial commit evicts Redis, then the delayed SET must evict again.
    assert redis.invalidate.await_count == 2
    read.assert_awaited_once_with("agent")
    assert cache.get("agent") is fresh
    assert live.status == "active"
