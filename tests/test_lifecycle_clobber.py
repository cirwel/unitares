"""
Regression tests for P011 clobber bug in lifecycle handlers.

Watcher pattern P011: mutations to in-memory AgentMetadata fields
(paused_at, last_response_at, response_completed, recovery_attempt_at,
lifecycle_events) are not persisted by agent_storage.update_agent().
The next load_metadata_async(force=True) wipes them back to defaults.

Observable impact:
- agent_loop_detection reads recovery_attempt_at to grant a 120s grace
  period after self-recovery. If clobbered, no grace → immediate re-pause.
- phases.py + agent_auth.py read paused_at for update routing + auth.
- silence detector reads lifecycle_events for check-in history.

These tests assert the handlers persist runtime state via
agent_storage.persist_runtime_state() so values survive force-reload.
"""

import asyncio
import json
from copy import deepcopy
from functools import partial

import pytest
from tests.lifecycle_auth import operator_caller, no_operator, bound_caller
import sys
from pathlib import Path
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch, MagicMock

project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

from tests.helpers import (
    make_agent_meta as make_meta,
    make_mock_server,
    make_monitor,
    patch_agent_storage,
    patch_lifecycle_server,
)


AGENT_ID = "agent-under-test"
make_agent_meta = partial(make_meta, _registry_version=1)


def _server_with_agent(meta):
    server = make_mock_server()
    server.agent_metadata = {AGENT_ID: meta}
    server.monitors = {AGENT_ID: make_monitor()}
    server.get_or_create_monitor = MagicMock(return_value=make_monitor())
    return server


class TestResumeAgentPersistsRuntimeState:

    @pytest.fixture(autouse=True)
    def _as_operator(self):
        """These calls target another agent, so the caller holds the operator token."""
        with operator_caller():
            yield

    @pytest.mark.asyncio
    @pytest.mark.parametrize("repause_during", ["commit", "invalidation"])
    async def test_resume_preserves_newer_in_process_pause(self, repause_during):
        from src.mcp_handlers.lifecycle.helpers import _resume_with_persistence

        meta = make_agent_meta(status="paused", paused_at="first")

        async def finish_transition(*args, **kwargs):
            if repause_during == "commit":
                meta.paused_at = "newer"
            return "paused"

        async def invalidate(_agent_id):
            if repause_during == "invalidation":
                meta.status, meta.paused_at = "paused", "newer"

        with patch_agent_storage() as storage, patch(
            "src.mcp_handlers.lifecycle.helpers._invalidate_agent_cache", invalidate,
        ):
            storage.transition_response_state = finish_transition
            previous, error = await _resume_with_persistence(
                meta, agent_uuid=AGENT_ID, event_name="resumed", reason="test",
                target=("resume_paused", "first"), error_response_id=AGENT_ID,
                error_action="resume", storage_module=storage,
            )
        assert previous == "paused" and error is None
        assert (meta.status, meta.paused_at) == ("paused", "newer")

    @pytest.mark.asyncio
    async def test_resume_persists_paused_at_and_lifecycle_event(self):
        meta = make_agent_meta(status="paused", paused_at="2026-04-16T10:00:00+00:00")
        server = _server_with_agent(meta)

        with patch_agent_storage() as storage, \
             patch_lifecycle_server(server,
                                    require_registered=(AGENT_ID, None),
                                    **{"src.mcp_handlers.lifecycle.operations.resolve_agent_uuid":
                                       MagicMock(return_value=AGENT_ID)}):
            storage.transition_response_state = AsyncMock(return_value="paused")

            from src.mcp_handlers.lifecycle.operations import handle_resume_agent
            await handle_resume_agent({"agent_id": AGENT_ID, "reason": "test"})

            storage.transition_response_state.assert_awaited_once()
            call = storage.transition_response_state.await_args
            assert call.args == (AGENT_ID,)
            assert call.kwargs["transition"] == "resume_paused"
            assert call.kwargs["expected_pause_token"] == "2026-04-16T10:00:00+00:00"
            event = call.kwargs["lifecycle_event"]
            assert event and event.get("event") == "resumed"


class TestMarkResponseCompletePersistsRuntimeState:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("resume", [False, True])
    @pytest.mark.parametrize("timing", ["cold", "warm", "during_commit"])
    async def test_bulk_load_does_not_undo_response_transition(self, monkeypatch, timing, resume):
        from src import agent_metadata_model as model, agent_metadata_persistence as persistence
        from src.mcp_handlers.lifecycle.operations import handle_mark_response_complete, handle_resume_agent
        from src.mcp_handlers.support.pause_ttl import describe_write_gate

        initial = "waiting_input" if resume else "active"
        live = make_agent_meta(status=initial)
        stale = make_agent_meta(status=initial, label="from-registry")
        live.response_completed = stale.response_completed = resume
        server = _server_with_agent(live)
        if timing == "cold":
            server.agent_metadata.clear()
        monkeypatch.setattr(persistence, "agent_metadata", server.agent_metadata)
        monkeypatch.setattr(model, "_metadata_loaded", False)
        hydrate = AsyncMock()
        monkeypatch.setattr(persistence, "_hydrate_metadata_cache_async", hydrate)

        async def transition():
            handler = handle_resume_agent if resume else handle_mark_response_complete
            response = await handler({"agent_id": AGENT_ID})
            assert json.loads(response[0].text)["success"]

        async def snapshot():
            # The page containing this agent has been read. A single-agent
            # lookup can fill the cache while the rest of the registry loads.
            if timing != "during_commit":
                server.agent_metadata[AGENT_ID] = live
                await transition()
            return {AGENT_ID: stale, "unrelated": other}

        async def commit(*args, **kwargs):
            if timing == "during_commit":
                await persistence.load_metadata_async()
            return initial

        other = make_agent_meta(status="paused")
        async def latest(key):
            assert key == AGENT_ID
            row = deepcopy(live)
            row.label = "from-registry"
            return row

        monkeypatch.setattr(persistence, "_read_agent_metadata", latest)
        monkeypatch.setattr(persistence, "_load_metadata_from_postgres_async", snapshot)
        graph = AsyncMock()
        graph.query.return_value = []
        with (
            patch_agent_storage() as storage,
            patch_lifecycle_server(server, require_registered=(AGENT_ID, None)),
            patch("src.mcp_handlers.lifecycle.operations.resolve_agent_uuid", return_value=AGENT_ID),
            patch("src.mcp_handlers.utils.verify_agent_ownership", return_value=True),
            patch("src.knowledge_graph.get_knowledge_graph", AsyncMock(return_value=graph)),
            patch("src.mcp_handlers.lifecycle.helpers._invalidate_agent_cache", AsyncMock()),
            patch("src.mcp_handlers.lifecycle.operations._invalidate_agent_cache", AsyncMock()),
        ):
            storage.transition_response_state = commit
            if timing == "during_commit":
                await transition()
            else:
                await persistence.load_metadata_async()
            await asyncio.sleep(0)  # run deferred Redis hydration

        for cache in (server.agent_metadata, hydrate.await_args.args[0]):
            assert cache["unrelated"] is other
            current = cache[AGENT_ID]
            assert current.label == "from-registry"
            assert current.status == ("active" if resume else "waiting_input")
            assert current.response_completed is (not resume)
            assert ("resume" in describe_write_gate(current).get("note", "")) is (not resume)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("status", "token", "expected"), [
        ("paused", "old", "active"),
        ("paused", "new", "paused"),
        ("archived", None, "archived"),
        ("active", "new", "active"),
    ])
    async def test_refresh_respects_holds_except_the_pause_consumed_by_resume(
        self, monkeypatch, status, token, expected,
    ):
        from src import agent_metadata_model as model, agent_metadata_persistence as persistence
        from src.mcp_handlers.lifecycle.helpers import _resume_with_persistence

        live = make_agent_meta(status="paused", paused_at="old")
        loaded = make_agent_meta(status=status, paused_at=token)
        cache = {AGENT_ID: live}

        async def snapshot():
            storage = MagicMock(transition_response_state=AsyncMock(return_value="paused"))
            previous, error = await _resume_with_persistence(
                live, agent_uuid=AGENT_ID, event_name="resumed", reason="test",
                target=("resume_paused", "old"), error_response_id=AGENT_ID,
                error_action="resume", storage_module=storage,
            )
            assert previous == "paused" and error is None
            return {AGENT_ID: loaded}

        monkeypatch.setattr(model, "_metadata_loaded", False)
        monkeypatch.setattr(persistence, "agent_metadata", cache)
        monkeypatch.setattr(persistence, "_read_agent_metadata",
                            AsyncMock(side_effect=lambda _: deepcopy(live) if token == "old" else loaded))
        monkeypatch.setattr(persistence, "_load_metadata_from_postgres_async", snapshot)
        monkeypatch.setattr(persistence, "_hydrate_metadata_cache_async", AsyncMock())
        with patch("src.mcp_handlers.lifecycle.helpers._invalidate_agent_cache", AsyncMock()):
            await persistence.load_metadata_async()
        assert cache[AGENT_ID].status == expected
        assert cache[AGENT_ID].paused_at == (None if token == "old" else token)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("during_commit", [True, False])
    async def test_recovery_stamp_survives_overlapping_refresh(self, monkeypatch, during_commit):
        from src import agent_metadata_model as model, agent_metadata_persistence as persistence
        from src.mcp_handlers.lifecycle.helpers import _resume_with_persistence

        live = make_agent_meta(status="waiting_input", recovery_attempt_at=None)
        loaded = make_agent_meta(status="waiting_input", recovery_attempt_at=None)
        cache = {AGENT_ID: live}
        stamp = "2026-12-31T00:00:00+00:00"

        async def commit(*args, **kwargs):
            if during_commit:
                await persistence.load_metadata_async()
            return "waiting_input"

        async def recover():
            live.recovery_attempt_at = stamp
            previous, error = await _resume_with_persistence(
                live, agent_uuid=AGENT_ID, event_name="resumed", reason="recovery",
                target=("recover", None), error_response_id=AGENT_ID, error_action="resume",
                storage_module=MagicMock(transition_response_state=commit),
            )
            assert previous == "waiting_input" and error is None

        async def snapshot():
            if not during_commit:
                await recover()
            return {AGENT_ID: loaded}

        monkeypatch.setattr(model, "_metadata_loaded", False)
        monkeypatch.setattr(persistence, "agent_metadata", cache)
        monkeypatch.setattr(persistence, "_read_agent_metadata", AsyncMock(return_value=make_agent_meta()))
        monkeypatch.setattr(persistence, "_load_metadata_from_postgres_async", snapshot)
        monkeypatch.setattr(persistence, "_hydrate_metadata_cache_async", AsyncMock())
        with patch("src.mcp_handlers.lifecycle.helpers._invalidate_agent_cache", AsyncMock()):
            if during_commit:
                await recover()
            else:
                await persistence.load_metadata_async()
        assert cache[AGENT_ID].status == "active"
        assert cache[AGENT_ID].recovery_attempt_at == stamp

    @pytest.mark.asyncio
    async def test_later_snapshot_with_the_committed_event_wins(self, monkeypatch):
        from src import agent_metadata_model as model, agent_metadata_persistence as persistence

        live = make_agent_meta(status="waiting_input")
        live.response_completed = True
        later = make_agent_meta(status="active")
        event = {"event": "response_completed", "timestamp": "2026-12-30T12:00:00+00:00"}
        later.lifecycle_events = [event, {"event": "resumed"}]
        cache = {AGENT_ID: live}

        async def snapshot():
            persistence.response_cache_target(AGENT_ID, live, event, ("complete", None))
            # A different worker resumed this agent before this page was read.
            return {AGENT_ID: later}

        monkeypatch.setattr(model, "_metadata_loaded", False)
        monkeypatch.setattr(persistence, "agent_metadata", cache)
        monkeypatch.setattr(persistence, "_read_agent_metadata", AsyncMock(return_value=later))
        monkeypatch.setattr(persistence, "_load_metadata_from_postgres_async", snapshot)
        monkeypatch.setattr(persistence, "_hydrate_metadata_cache_async", AsyncMock())
        await persistence.load_metadata_async()
        assert cache[AGENT_ID].status == "active"
        assert not cache[AGENT_ID].response_completed
        assert cache[AGENT_ID].lifecycle_events[-1]["event"] == "resumed"

    @pytest.mark.asyncio
    async def test_resume_cannot_publish_ahead_of_an_earlier_completion(self):
        from src.mcp_handlers.lifecycle.operations import handle_mark_response_complete, handle_resume_agent

        meta = make_agent_meta(status="active")
        server = _server_with_agent(meta)
        committed, release = asyncio.Event(), asyncio.Event()
        graph = AsyncMock()
        graph.query.return_value = []

        async def transition(agent_id, *, transition, **kwargs):
            assert agent_id == AGENT_ID
            if transition == "complete":
                # The database has committed the wait, but its caller has not
                # yet returned from the database connection context.
                committed.set()
                await release.wait()
                return "active"
            assert transition == "resume"
            return "waiting_input"

        with (
            patch_agent_storage() as storage,
            patch("src.agent_metadata_persistence.agent_metadata", server.agent_metadata),
            patch_lifecycle_server(server, require_registered=(AGENT_ID, None)),
            patch("src.mcp_handlers.lifecycle.operations.resolve_agent_uuid", return_value=AGENT_ID),
            patch("src.mcp_handlers.utils.verify_agent_ownership", return_value=True),
            patch("src.knowledge_graph.get_knowledge_graph", AsyncMock(return_value=graph)),
            patch("src.mcp_handlers.lifecycle.helpers._invalidate_agent_cache", AsyncMock()),
            patch("src.mcp_handlers.lifecycle.operations._invalidate_agent_cache", AsyncMock()),
        ):
            storage.transition_response_state = transition
            async with asyncio.timeout(3), asyncio.TaskGroup() as tasks:
                completion = tasks.create_task(handle_mark_response_complete({"agent_id": AGENT_ID}))
                await committed.wait()
                # Start the resume before returning control to the completing task.
                asyncio.get_running_loop().call_soon(release.set)
                resumed = await handle_resume_agent({"agent_id": AGENT_ID})

        assert json.loads(completion.result()[0].text)["success"]
        assert json.loads(resumed[0].text)["previous_status"] == "waiting_input"
        assert meta.status == "active" and meta.response_completed is False
        assert [call.args[0] for call in meta.add_lifecycle_event.call_args_list] == [
            "response_completed", "resumed",
        ]

    @pytest.mark.asyncio
    async def test_mark_complete_persists_response_fields(self):
        meta = make_agent_meta(status="active")
        server = _server_with_agent(meta)

        with patch_agent_storage() as storage, \
             patch("src.agent_metadata_persistence.agent_metadata", server.agent_metadata), \
             patch("src.mcp_handlers.utils.verify_agent_ownership", MagicMock(return_value=True)), \
             patch_lifecycle_server(server,
                                    require_registered=(AGENT_ID, None),
                                    **{"src.mcp_handlers.lifecycle.operations.resolve_agent_uuid":
                                       MagicMock(return_value=AGENT_ID)}):
            storage.transition_response_state = AsyncMock(return_value="active")

            from src.mcp_handlers.lifecycle.operations import handle_mark_response_complete
            await handle_mark_response_complete({"agent_id": AGENT_ID, "summary": "done"})

            storage.transition_response_state.assert_awaited_once()
            kwargs = storage.transition_response_state.await_args.kwargs
            assert kwargs["transition"] == "complete"
            event = kwargs["lifecycle_event"]
            assert event["timestamp"] == meta.last_response_at
            assert event["event"] == "response_completed"


class TestSelfRecoveryReviewPersistsRecoveryAttempt:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("replace", [False, True])
    async def test_recovery_attempt_at_persisted_before_safety_checks(self, replace):
        meta = make_agent_meta(status="paused", paused_at="2026-04-16T10:00:00+00:00")
        server = _server_with_agent(meta)

        async def persist(*args, **kwargs):
            if replace:
                server.agent_metadata[AGENT_ID] = make_agent_meta(status="paused", paused_at=meta.paused_at)
            return True

        with patch_agent_storage() as storage, \
             patch("src.mcp_handlers.utils.verify_agent_ownership", MagicMock(return_value=True)), \
             patch_lifecycle_server(server,
                                    require_registered=(AGENT_ID, None),
                                    **{"src.mcp_handlers.lifecycle.operations.resolve_agent_uuid":
                                       MagicMock(return_value=AGENT_ID)}):
            storage.update_agent = AsyncMock(return_value=True)
            storage.persist_runtime_state = AsyncMock(side_effect=persist)

            from src.mcp_handlers.lifecycle.operations import handle_self_recovery_review
            await handle_self_recovery_review({
                "agent_id": AGENT_ID,
                "reflection": "I understand what went wrong and will be more careful.",
            })

            assert storage.persist_runtime_state.await_count >= 1, \
                "self_recovery_review must persist recovery_attempt_at so the loop " \
                "detector's 120s grace window survives any force-reload"
            first_call = storage.persist_runtime_state.await_args_list[0].kwargs
            assert first_call.get("recovery_attempt_at"), \
                "recovery_attempt_at must be persisted BEFORE the safety-check gate"
            assert server.agent_metadata[AGENT_ID].recovery_attempt_at == first_call["recovery_attempt_at"]


class TestQuickResumePersistsRecoveryAttempt:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("replace", [False, True])
    async def test_recovery_attempt_at_persisted_before_safety_checks(self, replace):
        meta = make_agent_meta(status="paused", paused_at="2026-04-16T10:00:00+00:00")
        server = _server_with_agent(meta)

        async def persist(*args, **kwargs):
            if replace:
                server.agent_metadata[AGENT_ID] = make_agent_meta(status="paused", paused_at=meta.paused_at)
            return True

        with patch_agent_storage() as storage, \
             patch("src.mcp_handlers.lifecycle.self_recovery.verify_agent_ownership",
                   MagicMock(return_value=True)), \
             patch_lifecycle_server(server,
                                    require_registered=(AGENT_ID, None),
                                    **{"src.mcp_handlers.lifecycle.self_recovery.resolve_agent_uuid":
                                       MagicMock(return_value=AGENT_ID)}):
            storage.update_agent = AsyncMock(return_value=True)
            storage.persist_runtime_state = AsyncMock(side_effect=persist)

            from src.mcp_handlers.lifecycle.self_recovery import handle_quick_resume
            await handle_quick_resume({"agent_id": AGENT_ID})

            assert storage.persist_runtime_state.await_count >= 1, \
                "quick_resume must persist recovery_attempt_at before safety checks"
            first_call = storage.persist_runtime_state.await_args_list[0].kwargs
            assert first_call.get("recovery_attempt_at"), \
                "recovery_attempt_at must be persisted BEFORE the safety-check gate"
            assert meta.recovery_attempt_at == first_call["recovery_attempt_at"]
            assert server.agent_metadata[AGENT_ID].recovery_attempt_at == first_call["recovery_attempt_at"]


class TestOperatorResumePersistsRuntimeState:

    @pytest.fixture(autouse=True)
    def _as_operator(self):
        """These calls target another agent, so the caller holds the operator token."""
        with operator_caller():
            yield

    @pytest.mark.asyncio
    async def test_operator_resume_persists_paused_at_and_lifecycle_event(self):
        caller_id = "operator-under-test"
        target_meta = make_agent_meta(status="paused", paused_at="2026-04-16T10:00:00+00:00")
        caller_meta = make_agent_meta(label="Operator")
        server = make_mock_server()
        server.agent_metadata = {caller_id: caller_meta, AGENT_ID: target_meta}
        server.monitors = {AGENT_ID: make_monitor()}
        server.get_or_create_monitor = MagicMock(return_value=make_monitor())

        with patch_agent_storage() as storage, \
             patch_lifecycle_server(server,
                                    require_registered=(caller_id, None),
                                    **{"src.mcp_handlers.lifecycle.self_recovery.resolve_agent_uuid":
                                       MagicMock(return_value=caller_id)}):
            storage.transition_response_state = AsyncMock(return_value="paused")

            from src.mcp_handlers.lifecycle.self_recovery import handle_operator_resume_agent
            await handle_operator_resume_agent({
                "_agent_uuid": caller_id,
                "target_agent_id": AGENT_ID,
                "reason": "test operator recovery",
            })

            storage.transition_response_state.assert_awaited_once()
            call = storage.transition_response_state.await_args
            assert call.args == (AGENT_ID,)
            assert call.kwargs["transition"] == "resume_paused"
            assert call.kwargs["expected_pause_token"] == "2026-04-16T10:00:00+00:00"
            event = call.kwargs["lifecycle_event"]
            assert event and event.get("event") == "operator_resumed"


class TestExecuteResolutionPersistsRuntimeState:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("replaced", [False, True])
    async def test_execute_resolution_persists_paused_at_and_lifecycle_event(self, replaced):
        from src.dialectic_protocol import Resolution
        from src import agent_metadata_persistence as persistence

        meta = make_agent_meta(status="paused", paused_at="2026-04-16T10:00:00+00:00")
        meta.dialectic_conditions = [{"condition": "review correction"}]

        session = MagicMock()
        session.paused_agent_id = AGENT_ID
        session.discovery_id = None
        session.session_id = "sess-1"
        session.dispute_type = None

        resolution = Resolution(
            action="resume",
            conditions=[],
            root_cause="agreed root cause",
            reasoning="merged reasoning",
            signature_a="sig_a",
            signature_b="sig_b",
            timestamp=datetime.now(timezone.utc).isoformat(),
        )

        mock_server = make_mock_server()
        mock_server.agent_metadata = {AGENT_ID: meta}
        mock_server.load_metadata_async = AsyncMock(return_value=None)

        async def update(agent_id, *, status, defer_publication):
            assert defer_publication
            if replaced:
                mock_server.agent_metadata[agent_id] = make_agent_meta(
                    status="paused", paused_at=meta.paused_at, loop_cooldown_until="old",
                )
            return True

        mock_storage = MagicMock()
        mock_storage.update_agent = update
        mock_storage.persist_runtime_state = AsyncMock(return_value=True)

        with patch("src.mcp_handlers.dialectic.resolution.mcp_server", mock_server), \
             patch.object(persistence, "agent_metadata", mock_server.agent_metadata), \
             patch("src.agent_storage", mock_storage):
            from src.mcp_handlers.dialectic.resolution import execute_resolution
            result = await execute_resolution(session, resolution)

        current = mock_server.agent_metadata[AGENT_ID]
        assert result["new_status"] == current.status == "active"
        assert current.paused_at is current.loop_cooldown_until is None
        assert current.dialectic_conditions == meta.dialectic_conditions
        current.add_lifecycle_event.assert_called_once()
        mock_storage.persist_runtime_state.assert_awaited_once()
        kwargs = mock_storage.persist_runtime_state.await_args.kwargs
        assert kwargs.get("paused_at") is None, \
            "execute_resolution must persist paused_at=None so it survives force-reload (P011)"
        event = kwargs.get("append_lifecycle_event")
        assert event and event.get("event") == "resumed"
        assert datetime.fromisoformat(event["timestamp"]).tzinfo == timezone.utc
        assert "agreed root cause" in event.get("reason", "")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failed", ["runtime", "unversioned", "exception", "status"])
    async def test_legacy_resolution_stops_on_refused_write(self, monkeypatch, failed):
        from src.mcp_handlers.dialectic import resolution as handler

        meta = make_agent_meta(status="paused", paused_at="generation")
        if failed == "unversioned":
            meta._registry_version = 0
        meta.dialectic_conditions = [{"condition": "original"}]
        server = _server_with_agent(meta)
        server.load_metadata_async = AsyncMock()
        session = MagicMock(paused_agent_id=AGENT_ID, reviewer_agent_id="independent",
                            paused_agent_state={}, discovery_id=None)
        resolution = MagicMock(action="resume", conditions=["new"], root_cause="correction")

        async def apply(*args):
            meta.dialectic_conditions.append({"condition": "new"})
            return {"status": "applied"}

        status = AsyncMock(return_value=failed != "status")
        redis = AsyncMock()
        monkeypatch.setattr("src.cache.get_metadata_cache", lambda: redis)
        monkeypatch.setattr(handler, "mcp_server", server)
        monkeypatch.setattr("src.agent_metadata_persistence.agent_metadata", server.agent_metadata)
        monkeypatch.setattr(handler, "apply_condition", apply)
        persist = AsyncMock(return_value=failed == "status")
        if failed == "exception":
            persist.side_effect = RuntimeError("storage unavailable")
        monkeypatch.setattr("src.agent_storage.persist_runtime_state", persist)
        monkeypatch.setattr("src.agent_storage.update_agent", status)
        if failed == "exception":
            with pytest.raises(RuntimeError, match="storage unavailable"):
                await handler.execute_resolution(session, resolution, record_outcome=False)
            assert meta.dialectic_conditions == [{"condition": "original"}]
            return
        result = await handler.execute_resolution(session, resolution, record_outcome=False)
        assert result["success"] is result["status_changed"] is False
        assert result["applied_conditions"] == [{"status": "applied"}]
        assert status.await_count == int(failed == "status")
        assert (AGENT_ID not in server.agent_metadata) == (failed == "status")
        assert redis.invalidate.await_count == int(failed == "status")
        assert meta.dialectic_conditions == [{"condition": "original"}]
        assert (meta.status, meta.paused_at) == ("paused", "generation")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("outcome", [
        "pause_generation_superseded", "durable_status_mismatch", "error", "applied",
        "local_delete", "refresh_delete",
    ])
    async def test_cold_token_resume_only_caches_after_commit(self, monkeypatch, outcome):
        from src import agent_metadata_persistence as persistence
        from src.mcp_handlers.dialectic import resolution as handler

        session = MagicMock(paused_agent_id=AGENT_ID, reviewer_agent_id="independent",
                            paused_agent_state={}, discovery_id=None)
        resolution = MagicMock(action="resume", conditions=[], root_cause="correction")
        server = make_mock_server()
        server.agent_metadata = {}
        server.load_metadata_async = AsyncMock()
        baseline = make_agent_meta(status="paused", paused_at="T1")
        lookup = AsyncMock(return_value=baseline)
        during = []
        deleted = outcome in ("local_delete", "refresh_delete")
        redis = AsyncMock()
        monkeypatch.setattr("src.cache.get_metadata_cache", lambda: redis)
        monkeypatch.setattr(persistence._model, "_metadata_loaded", True)
        monkeypatch.setattr(persistence, "_load_metadata_from_postgres_async", AsyncMock(return_value={}))
        monkeypatch.setattr(persistence, "_hydrate_metadata_cache_async", AsyncMock())

        async def resume(*args, **kwargs):
            during.append(server.agent_metadata.get(AGENT_ID))
            if outcome == "error":
                raise RuntimeError("write failed")
            if outcome == "local_delete":
                persistence.mirror_status_to_dict(AGENT_ID, "deleted")
            if outcome == "refresh_delete":
                await persistence.load_metadata_async(force=True)
            return {"applied": deleted or outcome == "applied", "reason": outcome}

        monkeypatch.setattr(handler, "mcp_server", server)
        monkeypatch.setattr(persistence, "agent_metadata", server.agent_metadata)
        monkeypatch.setattr(persistence, "load_agent_metadata_from_postgres", lookup)
        monkeypatch.setattr("src.agent_storage.resume_agent_if_pause_token", resume)
        call = handler.execute_resolution(
            session, resolution, record_outcome=False, expected_pause_token="T1", enforce_pause_token=True,
        )
        if outcome == "error":
            with pytest.raises(RuntimeError, match="write failed"):
                await call
        else:
            result = await call
            assert result["status_changed"] is (deleted or outcome == "applied")
            if outcome == "pause_generation_superseded":
                assert result["success"] and result["no_op"] and result["superseded"]
        lookup.assert_awaited_once_with(AGENT_ID)
        if outcome == "applied":
            assert server.agent_metadata[AGENT_ID].status == "active"
        else:
            assert AGENT_ID not in server.agent_metadata
        if deleted:
            assert result["new_status"] == "unknown"
            redis.invalidate.assert_awaited_with(AGENT_ID)
        assert during == [None]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("second_read", [None, RuntimeError("reload failed")])
    async def test_cold_resume_reports_unknown_after_eviction(self, monkeypatch, second_read):
        from src import agent_metadata_persistence as persistence
        from src.mcp_handlers.dialectic import resolution as handler

        session = MagicMock(paused_agent_id=AGENT_ID, reviewer_agent_id="independent",
                            paused_agent_state={}, discovery_id=None)
        resolution = MagicMock(action="resume", conditions=[], root_cause="correction")
        server = make_mock_server()
        server.agent_metadata = {}
        server.load_metadata_async = AsyncMock()
        lookup = AsyncMock(side_effect=[RuntimeError("cold miss"), second_read])

        async def resume(*args, **kwargs):
            server.agent_metadata[AGENT_ID] = make_agent_meta(status="paused", _registry_version=4)
            return {"applied": True}

        monkeypatch.setattr(handler, "mcp_server", server)
        monkeypatch.setattr(persistence, "agent_metadata", server.agent_metadata)
        monkeypatch.setattr(persistence, "load_agent_metadata_from_postgres", lookup)
        monkeypatch.setattr("src.cache.get_metadata_cache", lambda: AsyncMock())
        monkeypatch.setattr("src.agent_storage.resume_agent_if_pause_token", resume)
        result = await handler.execute_resolution(
            session, resolution, record_outcome=False, expected_pause_token="T1", enforce_pause_token=True,
        )
        assert result["status_changed"] and lookup.await_count == 2
        assert AGENT_ID not in server.agent_metadata
        assert result["new_status"] == "unknown"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("timing", ["before_commit", "after_commit", "newer_pause"])
    @pytest.mark.parametrize("initial", ["cold", "active", "different_token", "lookup_failure"])
    async def test_token_resume_during_registry_read(self, monkeypatch, timing, initial):
        from src import agent_metadata_persistence as persistence
        from src.agent_metadata_model import AgentMetadata
        from src.mcp_handlers.dialectic.resolution import execute_resolution

        token = "2026-04-16T10:00:00+00:00"
        def paused():
            meta = AgentMetadata(AGENT_ID, "paused", "created", "updated", paused_at=token)
            meta._registry_version = 1
            return meta

        session = MagicMock(paused_agent_id=AGENT_ID, reviewer_agent_id="independent",
                            paused_agent_state={}, discovery_id=None)
        resolution = MagicMock(action="resume", conditions=[], root_cause="correction")
        server = make_mock_server()
        server.agent_metadata = {}
        server.load_metadata_async = AsyncMock()
        if initial == "active":
            server.agent_metadata[AGENT_ID] = AgentMetadata(AGENT_ID, "active", "created", "updated")
            server.agent_metadata[AGENT_ID]._registry_version = 1
        if initial == "different_token":
            server.agent_metadata[AGENT_ID] = paused()
            server.agent_metadata[AGENT_ID].paused_at = "different"
        conditions = [{"condition": "reviewed"}]
        page = paused()
        committed = paused()
        ready, publish = asyncio.Event(), asyncio.Event()

        async def snapshot():
            ready.set()
            await publish.wait()
            return {AGENT_ID: page}

        async def commit(*args, **kwargs):
            if timing != "after_commit":
                if timing == "newer_pause":
                    page.paused_at = "newer"
                publish.set()
                await refresh
            committed.status, committed.paused_at = "active", None
            committed.dialectic_conditions = conditions
            committed.lifecycle_events = [kwargs["lifecycle_event"]]
            return {"applied": True, "pause_token": token, "dialectic_conditions": conditions}

        monkeypatch.setattr("src.mcp_handlers.dialectic.resolution.mcp_server", server)
        monkeypatch.setattr("src.agent_storage.resume_agent_if_pause_token", commit)
        monkeypatch.setattr(persistence, "agent_metadata", server.agent_metadata)
        monkeypatch.setattr(persistence._model, "_metadata_loaded", True)
        monkeypatch.setattr(persistence._model, "_emit_lifecycle_event", MagicMock())
        monkeypatch.setattr(persistence, "_hydrate_metadata_cache_async", AsyncMock())
        monkeypatch.setattr(persistence, "_read_agent_metadata", AsyncMock(return_value=committed))
        monkeypatch.setattr(persistence, "_load_metadata_from_postgres_async", snapshot)
        # A fill during a cold commit requires a fresh read of the durable winner.
        first = RuntimeError("single read unavailable") if initial == "lookup_failure" else paused()
        lookup = AsyncMock(side_effect=[first, page if timing == "newer_pause" else committed])
        monkeypatch.setattr(persistence, "load_agent_metadata_from_postgres", lookup)
        refresh = asyncio.create_task(persistence.load_metadata_async(force=True))
        await ready.wait()
        try:
            result = await execute_resolution(
                session, resolution, record_outcome=False, expected_pause_token=token,
                enforce_pause_token=True,
            )
        finally:
            publish.set()
            await refresh
        cold = initial in ("cold", "lookup_failure")
        reread = cold and timing != "after_commit"
        assert lookup.await_count == int(cold) + int(reread)
        refreshed = timing == "after_commit" or (reread and timing != "newer_pause")
        assert server.agent_metadata[AGENT_ID] is (committed if refreshed else page)
        page = server.agent_metadata[AGENT_ID]
        if initial == "lookup_failure" and timing == "after_commit":
            assert result["new_status"] == "unknown"  # Refresh is still pending at return.
        elif initial == "different_token" and timing == "after_commit":
            assert result["new_status"] == "paused"  # Unrelated cached hold at return.
        else:
            assert result["new_status"] == page.status
        if timing == "newer_pause":
            assert (page.status, page.paused_at) == ("paused", "newer")
            assert page.lifecycle_events == []
        else:
            assert (page.status, page.paused_at) == ("active", None)
            assert page.dialectic_conditions == conditions
            assert [e["event"] for e in page.lifecycle_events] == ["resumed"]
            assert datetime.fromisoformat(page.lifecycle_events[0]["timestamp"]).tzinfo == timezone.utc

    @pytest.mark.asyncio
    @pytest.mark.parametrize("replacement", [None, "same_pause", "newer_pause"])
    async def test_token_resume_publishes_exact_durable_condition_tail(self, replacement):
        old_conditions = [
            {"condition": f"old-{index}"} for index in range(20)
        ]
        new_conditions = [
            {"condition": f"new-{index}"} for index in range(15)
        ]
        durable_conditions = old_conditions[-5:] + new_conditions
        pause_token = "2026-04-16T10:00:00+00:00"
        meta = make_agent_meta(status="paused", paused_at=pause_token)
        meta.dialectic_conditions = list(old_conditions)
        meta.add_lifecycle_event = MagicMock()

        session = MagicMock()
        session.paused_agent_id = AGENT_ID
        session.reviewer_agent_id = "independent-reviewer"
        session.paused_agent_state = {}
        session.discovery_id = None
        session.session_id = "sess-durable-conditions"

        resolution = MagicMock()
        resolution.action = "resume"
        resolution.conditions = []
        resolution.root_cause = "reviewed correction"
        resolution.hash.return_value = "resolution-hash"

        mock_server = make_mock_server()
        mock_server.agent_metadata = {AGENT_ID: meta}
        mock_server.load_metadata_async = AsyncMock(return_value=None)

        async def commit(*args, **kwargs):
            if replacement:
                token = pause_token if replacement == "same_pause" else "newer"
                current = make_agent_meta(status="paused", paused_at=token)
                current.add_lifecycle_event = MagicMock()
                mock_server.agent_metadata[AGENT_ID] = current
            return {
                "applied": True,
                "pause_token": pause_token,
                "dialectic_conditions": durable_conditions,
            }

        with patch(
            "src.mcp_handlers.dialectic.resolution.mcp_server", mock_server
        ), patch(
            "src.agent_metadata_persistence.agent_metadata", mock_server.agent_metadata
        ), patch(
            "src.agent_storage.resume_agent_if_pause_token",
            new=commit,
        ):
            from src.mcp_handlers.dialectic.resolution import execute_resolution

            result = await execute_resolution(
                session,
                resolution,
                record_outcome=False,
                expected_pause_token=pause_token,
                enforce_pause_token=True,
            )

        assert result["success"] is True
        current = mock_server.agent_metadata[AGENT_ID]
        assert result["new_status"] == current.status
        if replacement == "newer_pause":
            assert (current.status, current.paused_at) == ("paused", "newer")
            current.add_lifecycle_event.assert_not_called()
            return
        assert current.status == "active"
        assert current.dialectic_conditions == durable_conditions
        assert meta.dialectic_conditions == durable_conditions
        assert old_conditions[0] not in meta.dialectic_conditions
        assert all(item in meta.dialectic_conditions for item in new_conditions)

    @pytest.mark.asyncio
    async def test_token_resume_clears_legacy_tokenless_paused_cache(self):
        pause_token = "2026-04-16T10:00:00+00:00"
        meta = make_agent_meta(status="paused", paused_at=None)
        meta.add_lifecycle_event = MagicMock()

        session = MagicMock()
        session.paused_agent_id = AGENT_ID
        session.reviewer_agent_id = "independent-reviewer"
        session.paused_agent_state = {}
        session.discovery_id = None
        session.session_id = "sess-tokenless-cache"

        resolution = MagicMock()
        resolution.action = "resume"
        resolution.conditions = []
        resolution.root_cause = "reviewed correction"
        resolution.hash.return_value = "resolution-hash"

        mock_server = make_mock_server()
        mock_server.agent_metadata = {AGENT_ID: meta}
        mock_server.load_metadata_async = AsyncMock(return_value=None)

        with patch("src.agent_metadata_persistence.agent_metadata", mock_server.agent_metadata), patch(
            "src.mcp_handlers.dialectic.resolution.mcp_server", mock_server
        ), patch(
            "src.agent_storage.resume_agent_if_pause_token",
            new=AsyncMock(return_value={
                "applied": True,
                "pause_token": pause_token,
                "dialectic_conditions": [],
            }),
        ) as resume_mock:
            from src.mcp_handlers.dialectic.resolution import execute_resolution

            result = await execute_resolution(
                session,
                resolution,
                record_outcome=False,
                expected_pause_token=pause_token,
                enforce_pause_token=True,
            )

        assert result["success"] is True
        assert result["status_changed"] is True
        assert meta.status == "active"
        assert meta.paused_at is None
        meta.add_lifecycle_event.assert_called_once_with(
            "resumed", "Resumed via dialectic synthesis: reviewed correction",
            timestamp=resume_mock.await_args.kwargs["lifecycle_event"]["timestamp"],
        )

    @pytest.mark.asyncio
    async def test_token_resume_preserves_newer_cached_pause_generation(self):
        consumed_token = "2026-04-16T10:00:00+00:00"
        newer_token = "2026-04-16T10:05:00+00:00"
        meta = make_agent_meta(status="paused", paused_at=newer_token)
        meta.add_lifecycle_event = MagicMock()

        session = MagicMock()
        session.paused_agent_id = AGENT_ID
        session.reviewer_agent_id = "independent-reviewer"
        session.paused_agent_state = {}
        session.discovery_id = None
        session.session_id = "sess-newer-cache-generation"

        resolution = MagicMock()
        resolution.action = "resume"
        resolution.conditions = []
        resolution.root_cause = "reviewed correction"
        resolution.hash.return_value = "resolution-hash"

        mock_server = make_mock_server()
        mock_server.agent_metadata = {AGENT_ID: meta}
        mock_server.load_metadata_async = AsyncMock(return_value=None)

        with patch(
            "src.mcp_handlers.dialectic.resolution.mcp_server", mock_server
        ), patch(
            "src.agent_storage.resume_agent_if_pause_token",
            new=AsyncMock(return_value={
                "applied": True,
                "pause_token": consumed_token,
                "dialectic_conditions": [],
            }),
        ):
            from src.mcp_handlers.dialectic.resolution import execute_resolution

            result = await execute_resolution(
                session,
                resolution,
                record_outcome=False,
                expected_pause_token=consumed_token,
                enforce_pause_token=True,
            )

        assert result["success"] is True
        assert result["status_changed"] is True
        assert meta.status == "paused"
        assert meta.paused_at == newer_token
        meta.add_lifecycle_event.assert_not_called()

    @pytest.mark.asyncio
    async def test_token_resume_refusal_leaves_condition_cache_unchanged(self):
        pause_token = "2026-04-16T10:00:00+00:00"
        original_conditions = [{"condition": "still authoritative"}]
        meta = make_agent_meta(status="paused", paused_at=pause_token)
        meta.dialectic_conditions = list(original_conditions)

        session = MagicMock()
        session.paused_agent_id = AGENT_ID
        session.reviewer_agent_id = "independent-reviewer"
        session.paused_agent_state = {}
        session.discovery_id = None

        resolution = MagicMock()
        resolution.action = "resume"
        resolution.conditions = []
        resolution.root_cause = "reviewed correction"

        mock_server = make_mock_server()
        mock_server.agent_metadata = {AGENT_ID: meta}
        mock_server.load_metadata_async = AsyncMock(return_value=None)

        with patch(
            "src.mcp_handlers.dialectic.resolution.mcp_server", mock_server
        ), patch(
            "src.agent_storage.resume_agent_if_pause_token",
            new=AsyncMock(return_value={
                "applied": False,
                "reason": "durable_status_mismatch",
            }),
        ):
            from src.mcp_handlers.dialectic.resolution import execute_resolution

            result = await execute_resolution(
                session,
                resolution,
                record_outcome=False,
                expected_pause_token=pause_token,
                enforce_pause_token=True,
            )

        assert result["success"] is False
        assert meta.status == "paused"
        assert meta.dialectic_conditions == original_conditions


class TestPersistRuntimeStateContract:
    """Contract tests for the new agent_storage.persist_runtime_state helper."""

    @pytest.mark.asyncio
    async def test_helper_writes_to_identity_metadata(self):
        from src import agent_storage

        mock_db = MagicMock()
        mock_db.update_identity_metadata = AsyncMock(return_value=True)

        with patch.object(agent_storage, "get_db", return_value=mock_db), \
             patch.object(agent_storage, "_ensure_db_ready", AsyncMock()):
            result = await agent_storage.persist_runtime_state(
                AGENT_ID,
                paused_at=None,
                response_completed=True,
                last_response_at="2026-04-16T10:42:00+00:00",
            )
            assert result is True

        mock_db.update_identity_metadata.assert_awaited_once()
        call_kwargs = mock_db.update_identity_metadata.await_args
        agent_id_arg = call_kwargs.args[0] if call_kwargs.args else call_kwargs.kwargs["agent_id"]
        metadata_arg = call_kwargs.args[1] if len(call_kwargs.args) > 1 else call_kwargs.kwargs["metadata"]
        assert agent_id_arg == AGENT_ID
        assert metadata_arg["paused_at"] is None
        assert metadata_arg["response_completed"] is True
        assert metadata_arg["last_response_at"] == "2026-04-16T10:42:00+00:00"

    @pytest.mark.asyncio
    async def test_helper_sentinel_means_no_change(self):
        """Fields not passed must NOT appear in the metadata payload —
        otherwise they'd overwrite existing values with None defaults."""
        from src import agent_storage

        mock_db = MagicMock()
        mock_db.update_identity_metadata = AsyncMock(return_value=True)

        with patch.object(agent_storage, "get_db", return_value=mock_db), \
             patch.object(agent_storage, "_ensure_db_ready", AsyncMock()):
            await agent_storage.persist_runtime_state(
                AGENT_ID,
                response_completed=True,  # only this one
            )

        metadata_arg = mock_db.update_identity_metadata.await_args.args[1] \
            if len(mock_db.update_identity_metadata.await_args.args) > 1 \
            else mock_db.update_identity_metadata.await_args.kwargs["metadata"]
        assert "response_completed" in metadata_arg
        assert "paused_at" not in metadata_arg
        assert "last_response_at" not in metadata_arg
        assert "recovery_attempt_at" not in metadata_arg


class TestLoaderHydratesRuntimeFields:
    @pytest.mark.asyncio
    async def test_loader_reads_runtime_fields_from_identity_metadata(self):
        """Loader must hydrate paused_at / last_response_at / response_completed /
        recovery_attempt_at from agent.metadata so persisted values survive reload."""
        from src import agent_metadata_persistence as persistence

        agent = MagicMock()
        agent.agent_id = AGENT_ID
        agent.status = "paused"
        agent.created_at = None
        agent.last_activity_at = None
        agent.updated_at = None
        agent.tags = []
        agent.notes = ""
        agent.purpose = None
        agent.parent_agent_id = None
        agent.spawn_reason = None
        agent.health_status = "unknown"
        agent.metadata = {
            "paused_at": "2026-04-16T10:00:00+00:00",
            "last_response_at": "2026-04-16T10:30:00+00:00",
            "response_completed": True,
            "recovery_attempt_at": "2026-04-16T10:35:00+00:00",
        }

        from src import agent_storage as storage_mod
        with patch.object(storage_mod, "list_agents", AsyncMock(return_value=[agent])), \
             patch("src.cache.get_metadata_cache", side_effect=Exception("no cache"), create=True):
            result = await persistence._load_metadata_from_postgres_async()

        meta = result[AGENT_ID]
        assert meta.paused_at == "2026-04-16T10:00:00+00:00"
        assert meta.last_response_at == "2026-04-16T10:30:00+00:00"
        assert meta.response_completed is True
        assert meta.recovery_attempt_at == "2026-04-16T10:35:00+00:00"


class TestCircuitBreakerPersistsRuntimeState:
    """The pause actuator publishes status, token and event atomically."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("eviction", ["increment", "failed_increment", "pause"])
    @pytest.mark.parametrize("outcome", ["applied", "reused", "refused", "unavailable"])
    async def test_evicted_agent_never_receives_a_local_pause(self, monkeypatch, eviction, outcome):
        from src import agent_loop_detection as ald, agent_metadata_persistence as persistence
        from src.agent_metadata_model import AgentMetadata

        live = AgentMetadata(AGENT_ID, "active", "created", "updated", total_updates=1)
        live._registry_version = 1
        cache = {AGENT_ID: live}

        async def increment(*args, **kwargs):
            if eviction != "pause":
                cache.clear()
            if eviction == "failed_increment":
                raise ConnectionError("increment failed")
            return 2

        async def pause(*args, **kwargs):
            if eviction == "pause":
                cache.clear()
            if outcome == "unavailable":
                raise ConnectionError("pause failed")
            if outcome == "reused":
                return {"applied": False, "reason": "already_paused_different_generation", "current_pause_token": "old"}
            return {"applied": outcome == "applied", "reason": "terminal_agent_status"}

        db = MagicMock(increment_update_count=increment)
        assessment = MagicMock(result={"decision": {"action": "pause"}}, monitor=make_monitor())
        monkeypatch.setattr("src.eisv.adapter.assess_eisv", AsyncMock(return_value=assessment))
        monkeypatch.setattr("src.agent_storage.get_db", lambda: db)
        writer = AsyncMock(side_effect=pause)
        monkeypatch.setattr("src.agent_storage.pause_agent_with_token", writer)
        monkeypatch.setattr("src.agent_storage.read_authoritative_pause_binding",
                            AsyncMock(return_value={"status": "paused", "pause_token": "old"}))
        monkeypatch.setattr("src.cache.get_metadata_cache", lambda: AsyncMock())
        monkeypatch.setattr(ald, "agent_metadata", cache)
        monkeypatch.setattr(persistence, "agent_metadata", cache)
        monkeypatch.setattr(ald, "save_monitor_state_async", AsyncMock())
        monkeypatch.setenv("UNITARES_AUTO_DIALECTIC_RECOVERY", "1")
        monkeypatch.setattr(ald, "_governance_pause_timestamps", [])
        recovery, broadcast = AsyncMock(), AsyncMock()
        monkeypatch.setattr(ald, "_auto_initiate_dialectic_recovery", recovery)
        monkeypatch.setattr("src.broadcaster.broadcaster_instance.broadcast_event", broadcast)

        result = await ald.execute_admitted_update_async(ald._UpdateAdmission(AGENT_ID, "enforce"), {})
        writer.assert_awaited_once()
        assert not cache and (live.status, live.paused_at) == ("active", None)
        assert live.total_updates == (2 if eviction == "pause" else 1)
        assert not live.lifecycle_events
        expected = {"applied": ald.CIRCUIT_BREAKER_DURABLE_EFFECT, "reused": ald.CIRCUIT_BREAKER_REUSED_DURABLE_EFFECT}
        assert result["enforcement"]["applied"] is (outcome in expected)
        assert result["enforcement"]["durable"] is (outcome in expected)
        assert result["enforcement"]["effect"] == expected.get(outcome)
        assert bool(result["enforcement"].get("reused_pause_generation")) is (outcome == "reused")
        assert not result.get("auto_recovery_initiated") and not result.get("circuit_breaker_triggered")
        assert ald.get_circuit_breaker_telemetry()["trips_1h"] == int(outcome == "applied")
        recovery.assert_not_called()
        broadcast.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("timing", [
        "before_commit", "after_commit", "later_reset", "later_update", "later_completion",
        "older_pause", "newer_pause", "early_older_pause",
    ])
    async def test_refresh_during_update_increment(self, monkeypatch, timing):
        from src import agent_loop_detection as ald, agent_metadata_persistence as persistence
        from src.agent_metadata_model import AgentMetadata

        old = "2026-01-01T00:00:00+00:00"
        later = "2099-01-01T00:00:00+00:00"
        live = AgentMetadata(AGENT_ID, "active", old, old, total_updates=1)
        live.add_recent_update(old, "guide")
        page = AgentMetadata(AGENT_ID, "active", old, old, total_updates=1)
        live._registry_version = page._registry_version = 1
        pause = timing in ("older_pause", "newer_pause", "early_older_pause")
        if pause:
            page.status, page.paused_at = "paused", later if timing == "newer_pause" else old
            page.lifecycle_events.append({"event": "paused", "timestamp": page.paused_at})
        if timing == "later_reset":
            page.lifecycle_events.append({"event": "safety_net_resumed", "timestamp": later})
        if timing == "later_completion":
            page.lifecycle_events.append({"event": "response_completed", "timestamp": later})
        if timing == "later_update":
            page.add_recent_update(later, "guide")
            page.last_update, page.total_updates = later, 3
        cache = {AGENT_ID: live}
        ready, publish = asyncio.Event(), asyncio.Event()
        refresh = None
        hydrate = AsyncMock()

        async def snapshot():
            ready.set()
            await publish.wait()
            return {AGENT_ID: page}

        async def increment(agent_id, *, extra_metadata):
            nonlocal refresh
            refresh = asyncio.create_task(persistence.load_metadata_async(force=True))
            await ready.wait()
            if timing in ("before_commit", "early_older_pause"):
                publish.set()
                await refresh
            return 2

        db = MagicMock(increment_update_count=AsyncMock(side_effect=increment))
        action = "pause" if pause else "proceed"
        pause_write = AsyncMock(return_value={"applied": True})
        monkeypatch.setattr("src.agent_storage.pause_agent_with_token", pause_write)
        monkeypatch.setattr(persistence._model, "_emit_lifecycle_event", MagicMock())
        monkeypatch.setenv("UNITARES_AUTO_DIALECTIC_RECOVERY", "0")
        assessment = MagicMock(result={"decision": {"action": action}}, monitor=make_monitor())
        monkeypatch.setattr("src.eisv.adapter.assess_eisv", AsyncMock(return_value=assessment))
        monkeypatch.setattr("src.agent_storage.get_db", lambda: db)
        monkeypatch.setattr(ald, "save_monitor_state_async", AsyncMock())
        monkeypatch.setattr(ald, "agent_metadata", cache)
        monkeypatch.setattr(persistence, "agent_metadata", cache)
        monkeypatch.setattr(persistence._model, "_metadata_loaded", True)
        async def latest(key):
            assert key == AGENT_ID
            if timing in ("newer_pause", "later_update"):
                return page
            fresh = deepcopy(page)
            sent = db.increment_update_count.await_args.kwargs["extra_metadata"]
            fresh.total_updates = 2
            fresh.recent_update_timestamps = sent["recent_update_timestamps"]
            fresh.recent_decisions = sent["recent_decisions"]
            fresh.last_update = fresh.recent_update_timestamps[-1]
            if pause:
                event = pause_write.await_args.kwargs["lifecycle_event"]
                fresh.status, fresh.paused_at = "paused", event["timestamp"]
                fresh.lifecycle_events.append(event)
            persistence._trim_detector_window(fresh)
            return fresh

        monkeypatch.setattr(persistence, "_read_agent_metadata", latest)
        monkeypatch.setattr(persistence, "_load_metadata_from_postgres_async", snapshot)
        monkeypatch.setattr(persistence, "_hydrate_metadata_cache_async", hydrate)
        try:
            await ald.execute_admitted_update_async(ald._UpdateAdmission(AGENT_ID, "enforce" if pause else "observe"), {})
        finally:
            publish.set()
            if refresh:
                await refresh
        await asyncio.sleep(0)
        page = cache[AGENT_ID]
        assert hydrate.await_args.args[0][AGENT_ID] is page
        if pause:
            event = pause_write.await_args.kwargs["lifecycle_event"]
            expected = later if timing == "newer_pause" else event["timestamp"]
            assert (page.status, page.paused_at) == ("paused", expected)
            assert page.lifecycle_events.count(event) == int(timing != "newer_pause")
        elif timing == "later_reset":
            assert page.recent_update_timestamps == page.recent_decisions == []
        elif timing == "later_update":
            assert (page.last_update, page.total_updates) == (later, 3)
            assert page.recent_update_timestamps == [later]
            assert page.recent_decisions == ["guide"]
        else:
            sent = db.increment_update_count.await_args.kwargs["extra_metadata"]
            assert page.last_update == sent["recent_update_timestamps"][-1] != old
            assert page.total_updates == 2
            assert page.recent_update_timestamps == [old, page.last_update]
            assert page.recent_decisions == ["guide", "proceed"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("replacement", [
        None, "active", "waiting_input", "committed", "newer_pause",
        "local_release", "failed_reread", "released_active", "released_waiting_input", "released_archived", "released_deleted",
    ])
    async def test_pause_decision_persists_generation_and_lifecycle_event(self, replacement):
        from src import agent_loop_detection as ald
        from src import agent_storage

        meta = make_agent_meta(status="active")
        meta.recent_update_timestamps = []
        meta.recent_decisions = []
        meta.loop_cooldown_until = None
        meta._pause_ttl_recovery_refusal = {
            "pause_token": "older-pause",
            "reason": "operator_reconciliation_required",
        }
        meta.add_recent_update = MagicMock()
        meta.add_lifecycle_event = MagicMock()

        monitor = make_monitor()
        monitor.process_update = MagicMock(return_value={
            "decision": {
                "action": "pause",
                "reason": "UNITARES high-risk verdict (risk_score=0.65)",
            },
            "metrics": {"coherence": 0.45, "risk_score": 0.65},
        })

        mock_db = MagicMock()
        mock_db.increment_update_count = AsyncMock(return_value=42)

        cache = {AGENT_ID: meta}
        from src import agent_metadata_persistence as persistence
        local_release = replacement in ("local_release", "failed_reread")
        released_status = "active" if local_release else (replacement or "").partition("released_")[2]
        latest = AsyncMock()

        async def pause(agent_id, *, pause_token, lifecycle_event):
            if local_release:
                event = {"event": "resumed", "timestamp": "2027-01-01T00:00:00Z", "reason": "review"}
                persistence.publish_dialectic_release(agent_id, meta, pause_token, event, ["reviewed"])
                meta.lifecycle_events.append(event)  # make_agent_meta mocks the event recorder
                meta.add_lifecycle_event.reset_mock()
                latest.return_value = deepcopy(meta)
                if replacement == "failed_reread":
                    latest.side_effect = ConnectionError("registry unavailable")
            elif replacement:
                current = make_agent_meta(loop_cooldown_until=None)
                if replacement == "waiting_input":
                    current.status, current.response_completed = "waiting_input", True
                if replacement == "committed" or released_status:
                    current.lifecycle_events.append(lifecycle_event)
                if released_status:
                    current.lifecycle_events.append({"event": "resumed"})
                    current.status = released_status
                    current.response_completed = released_status == "waiting_input"
                if replacement in ("committed", "newer_pause"):
                    current.status = "paused"
                    current.paused_at = "newer" if replacement == "newer_pause" else pause_token
                cache[agent_id] = current
            return {"applied": True, "pause_token": pause_token}

        trips = []
        with patch.object(persistence, "agent_metadata", cache), \
             patch.object(persistence, "_read_agent_metadata", latest), \
             patch("src.cache.get_metadata_cache", return_value=AsyncMock()), \
             patch.object(ald, "_governance_pause_timestamps", trips), \
             patch("src.broadcaster.broadcaster_instance.broadcast_event", new_callable=AsyncMock) as broadcast, \
             patch.object(ald, "_auto_initiate_dialectic_recovery", new_callable=AsyncMock) as recovery, \
             patch.object(ald, "mark_circuit_breaker_enforcement_applied",
                          wraps=ald.mark_circuit_breaker_enforcement_applied) as mark, \
             patch.object(ald, "agent_metadata", cache), \
             patch.object(ald, "monitors", {AGENT_ID: monitor}), \
             patch.object(ald, "verify_agent_ownership", return_value=(True, None)), \
             patch.object(ald, "detect_loop_pattern", return_value=(False, "")), \
             patch("src.agent_lifecycle.get_or_create_monitor", return_value=monitor), \
             patch.object(agent_storage, "get_db", return_value=mock_db), \
             patch.object(agent_storage, "pause_agent_with_token",
                          AsyncMock(side_effect=pause)) as pause_mock, \
             patch.object(ald, "save_monitor_state_async", AsyncMock()):
            with patch.dict("os.environ", {
                "UNITARES_AUTO_DIALECTIC_RECOVERY": "1" if released_status else "0",
                "UNITARES_POLICY_ACTUATION": "enforce",
            }):
                result = await ald.process_update_authenticated_async(
                    AGENT_ID, "test-key", {"task_type": "mixed"}
                )

        pause_mock.assert_awaited_once()
        kwargs = pause_mock.await_args.kwargs
        assert kwargs.get("pause_token")
        event = kwargs.get("lifecycle_event")
        assert event and event.get("event") == "paused"
        assert "high-risk" in (event.get("reason") or ""), \
            "lifecycle event reason must carry the decision reason"
        assert event.get("actuation_id"), \
            "persisted pause event must carry the runtime actuation id"
        assert result["enforcement"]["actuation_id"] == event["actuation_id"]
        assert result["enforcement"]["applied_at"] == kwargs["pause_token"]
        assert result["enforcement"]["durable"] is True
        assert len(trips) == 1
        if replacement == "failed_reread":
            assert AGENT_ID not in cache
            assert result["enforcement"]["applied"] and not result["auto_recovery_initiated"]
            assert result["decision"]["action"] == "pause"
            broadcast.assert_not_called()
            recovery.assert_not_called()
            return
        meta = cache[AGENT_ID]
        if replacement == "waiting_input":
            assert meta.response_completed is True
        if replacement == "local_release":
            latest.assert_awaited_once_with(AGENT_ID)
            assert meta.dialectic_conditions == ["reviewed"]
            assert [event["event"] for event in meta.lifecycle_events] == ["resumed"]
        if released_status:
            assert (meta.status, meta.paused_at) == (released_status, None)
            assert result["enforcement"]["applied"] is True
            assert result["paused"] is False
            assert not result.get("circuit_breaker_triggered")
            assert result["decision"]["action"] == "proceed"
            assert result["policy_evaluation"]["action"] == "pause"
            assert "released" in result["enforcement"]["note"]
            from src.mcp_handlers.response_formatter import _compact_enforcement
            compact = _compact_enforcement(result["enforcement"])
            assert compact["applied"] and not compact["auto_recovery_initiated"]
            assert "released" in compact["auto_recovery_note"]
            assert "self_recovery" not in str(result)
            mark.assert_not_called()
            broadcast.assert_not_called()
            recovery.assert_not_called()
        else:
            assert meta.status == "paused"
            mark.assert_called_once()
            broadcast.assert_called_once()
            assert meta.paused_at == ("newer" if replacement == "newer_pause" else kwargs["pause_token"])
        if released_status or replacement in ("committed", "newer_pause"):
            meta.add_lifecycle_event.assert_not_called()
            return
        assert "_pause_ttl_recovery_refusal" not in meta.__dict__
        meta.add_lifecycle_event.assert_called_once_with(
            "paused",
            "UNITARES high-risk verdict (risk_score=0.65)",
            actuation_id=event["actuation_id"], timestamp=event["timestamp"],
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("replace", [False, True])
    @pytest.mark.parametrize("outage", [None, "unversioned", "invalidated"])
    async def test_pause_storage_failure_stays_local_and_skips_auto_recovery(self, replace, outage, monkeypatch):
        from src import agent_loop_detection as ald
        from src import agent_metadata_persistence as persistence, agent_storage

        meta = make_meta(status="active") if outage == "unversioned" else make_agent_meta(status="active")
        meta.recent_update_timestamps = []
        meta.recent_decisions = []
        meta.loop_cooldown_until = None
        meta.add_recent_update = MagicMock()
        meta.add_lifecycle_event = MagicMock()
        monitor = make_monitor()
        monitor.process_update = MagicMock(return_value={
            "decision": {"action": "pause", "reason": "high risk"},
            "metrics": {"coherence": 0.45, "risk_score": 0.65},
        })
        mock_db = MagicMock()
        mock_db.increment_update_count = AsyncMock(return_value=42)
        auto_recovery = AsyncMock()

        cache = {AGENT_ID: meta}

        read = AsyncMock(side_effect=ConnectionError("database unavailable"))
        monkeypatch.setattr(persistence, "_read_agent_metadata", read)
        monkeypatch.setattr("src.cache.get_metadata_cache", lambda: AsyncMock())
        if outage:
            mock_db.increment_update_count.side_effect = ConnectionError("database unavailable")

        async def fail_pause(*args, **kwargs):
            if replace:
                cache[AGENT_ID] = make_agent_meta(loop_cooldown_until=None)
            if outage == "invalidated":
                persistence.mark_registry_change(AGENT_ID)
            raise RuntimeError("database unavailable")

        with patch.object(ald, "agent_metadata", cache), \
             patch("src.agent_metadata_persistence.agent_metadata", cache), \
             patch.object(ald, "monitors", {AGENT_ID: monitor}), \
             patch.object(ald, "verify_agent_ownership", return_value=(True, None)), \
             patch.object(ald, "detect_loop_pattern", return_value=(False, "")), \
             patch("src.agent_lifecycle.get_or_create_monitor", return_value=monitor), \
             patch.object(agent_storage, "get_db", return_value=mock_db), \
             patch.object(
                 agent_storage,
                 "pause_agent_with_token",
                 AsyncMock(side_effect=fail_pause),
             ), \
             patch.object(ald, "_auto_initiate_dialectic_recovery", auto_recovery), \
             patch.object(ald, "save_monitor_state_async", AsyncMock()):
            with patch.dict("os.environ", {
                "UNITARES_AUTO_DIALECTIC_RECOVERY": "1",
                "UNITARES_POLICY_ACTUATION": "enforce",
            }):
                result = await ald.process_update_authenticated_async(
                    AGENT_ID, "test-key", {"task_type": "mixed"}
                )

        read.assert_not_awaited()
        if replace:
            assert meta.status == "active"
        meta = cache[AGENT_ID]
        assert meta.status == "paused"
        assert meta.paused_at
        assert result["enforcement"]["durable"] is False
        assert result["enforcement"]["effect"] == "in_memory_pause_only"
        assert result["enforcement"]["persistence_error"] == "RuntimeError"
        assert result["auto_recovery_initiated"] is False
        auto_recovery.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("replacement", [
        None, "resumed", "still_paused", "failed_read", "raced_read", "refreshed_pause", "newer_pause",
        "released_in_place", "release_during_binding", "stale_paused", "resumed_no_auto", "different_token",
    ])
    async def test_existing_durable_pause_generation_is_reused(self, replacement):
        from src import agent_loop_detection as ald
        from src import agent_storage

        meta = make_agent_meta(status="active")
        meta.recent_update_timestamps = []
        meta.recent_decisions = []
        meta.loop_cooldown_until = None
        meta.add_recent_update = MagicMock()
        meta.add_lifecycle_event = MagicMock()
        monitor = make_monitor()
        monitor.process_update = MagicMock(return_value={
            "decision": {"action": "pause", "reason": "high risk"},
            "metrics": {"coherence": 0.45, "risk_score": 0.65},
        })
        mock_db = MagicMock()
        mock_db.increment_update_count = AsyncMock(return_value=42)

        cache = {AGENT_ID: meta}

        from src import agent_metadata_persistence as p
        recovery = AsyncMock()

        def release():
            p.publish_dialectic_release(
                AGENT_ID, meta, "pause-existing",
                {"event": "resumed", "timestamp": "2026-01-01T00:00:01Z", "reason": "review"}, [],
            )

        async def pause(*args, **kwargs):
            if replacement == "released_in_place":
                release()
            elif replacement == "stale_paused":
                meta.status, meta.paused_at = "paused", "pause-existing"
            elif replacement and replacement != "release_during_binding":
                cache[AGENT_ID] = make_agent_meta(status="active", loop_cooldown_until=None)
            return {
                "applied": False,
                "reason": "already_paused_different_generation",
                "current_pause_token": "pause-existing",
            }

        released = replacement in ("resumed", "released_in_place", "stale_paused", "resumed_no_auto")
        binding = AsyncMock(return_value={
            "status": "active" if released else "paused",
            "pause_token": None if released else "pause-existing",
        })
        raced = replacement in ("raced_read", "refreshed_pause", "newer_pause")

        async def reread(*args):
            if replacement == "failed_read":
                raise RuntimeError("registry unavailable")
            token = {"refreshed_pause": "pause-existing", "newer_pause": "pause-later"}.get(replacement)
            cache[AGENT_ID] = make_agent_meta(
                status="paused" if token else "active", paused_at=token, loop_cooldown_until=None,
            )
            return {"status": "paused", "pause_token": "pause-existing"}

        if replacement == "different_token":
            binding.return_value = {"status": "paused", "pause_token": "pause-later"}
        if raced or replacement == "failed_read":
            binding.side_effect = reread
        if replacement == "release_during_binding":
            async def stale_binding(*args):
                if binding.await_count > 1:
                    return {"status": "active", "pause_token": None}
                release()
                return {"status": "paused", "pause_token": "pause-existing"}
            binding.side_effect = stale_binding
        uncertain = released or replacement in ("failed_read", "release_during_binding", "different_token")
        auto = (uncertain or raced) and replacement != "resumed_no_auto"
        trips = []
        with patch.object(p, "agent_metadata", cache), \
             patch.object(ald, "_governance_pause_timestamps", trips), \
             patch("src.broadcaster.broadcaster_instance.broadcast_event", new_callable=AsyncMock) as broadcast, \
             patch.object(ald, "_auto_initiate_dialectic_recovery", recovery), \
             patch.object(ald, "agent_metadata", cache), \
             patch.object(ald, "monitors", {AGENT_ID: monitor}), \
             patch.object(ald, "verify_agent_ownership", return_value=(True, None)), \
             patch.object(ald, "detect_loop_pattern", return_value=(False, "")), \
             patch("src.agent_lifecycle.get_or_create_monitor", return_value=monitor), \
             patch.object(agent_storage, "get_db", return_value=mock_db), \
             patch.object(agent_storage, "pause_agent_with_token", pause), \
             patch.object(agent_storage, "read_authoritative_pause_binding", binding), \
             patch.object(ald, "save_monitor_state_async", AsyncMock()):
            with patch.dict("os.environ", {
                "UNITARES_AUTO_DIALECTIC_RECOVERY": "1" if auto else "0",
                "UNITARES_POLICY_ACTUATION": "enforce",
            }):
                result = await ald.process_update_authenticated_async(
                    AGENT_ID, "test-key", {"task_type": "mixed"}
                )

        meta = cache[AGENT_ID]
        binding.assert_awaited_with(AGENT_ID)
        assert binding.await_count == (2 if replacement == "release_during_binding" else 1)
        enforcement = result["enforcement"]
        if uncertain:
            assert (meta.status, meta.paused_at) == ("active", None)
            assert enforcement["requested"] is True
            assert enforcement["applied"] is enforcement["durable"] is False
            assert enforcement["effect"] is enforcement["actuation_id"] is enforcement["applied_at"] is None
            assert not enforcement.get("reused_pause_generation")
            assert not result.get("paused") and not result.get("circuit_breaker_triggered")
            assert not trips
            broadcast.assert_not_called()
            recovery.assert_not_called()
            from src.mcp_handlers.response_formatter import _compact_enforcement
            compact = _compact_enforcement(enforcement)
            assert compact["applied"] is False
            assert compact["failure"] == "pause_generation_unconfirmed"
            if replacement == "failed_read":
                assert "paused under another generation" in enforcement["note"]
                assert "confirm" in enforcement["note"]
                assert "No pause was applied" not in enforcement["note"]
                assert compact["note"] == enforcement["note"]
            if auto:
                assert result["auto_recovery_initiated"] is False
                assert "confirm" in result["auto_recovery_note"].lower()
                assert "self_recovery" in result["auto_recovery_note"]
                assert compact["auto_recovery_initiated"] is False
                assert compact["auto_recovery_note"] == result["auto_recovery_note"]
        else:
            assert enforcement["applied"] is enforcement["durable"] is True
            assert not enforcement.get("failure")
            if replacement == "refreshed_pause":
                assert result["auto_recovery_initiated"] is True
            if replacement in ("raced_read", "newer_pause"):
                expected = ("active", None) if replacement == "raced_read" else ("paused", "pause-later")
                assert (meta.status, meta.paused_at) == expected
                assert result["auto_recovery_initiated"] is False
                recovery.assert_not_called()
            else:
                assert (meta.status, meta.paused_at) == ("paused", "pause-existing")
            assert enforcement["reused_pause_generation"] is True
            assert enforcement["effect"] == "durable_pause_generation_already_present"
            assert len(trips) == 1
            broadcast.assert_called_once()
        if replacement in ("released_in_place", "release_during_binding"):
            meta.add_lifecycle_event.assert_called_once()
            assert meta.add_lifecycle_event.call_args.args[0] == "resumed"
        else:
            meta.add_lifecycle_event.assert_not_called()

    @pytest.mark.asyncio
    async def test_safety_net_resume_persists_paused_at_clear_and_event(self):
        from src import agent_loop_detection as ald
        from src import agent_storage

        meta = make_agent_meta(status="paused", paused_at="2026-04-16T22:16:36+00:00")
        pause_token = meta.paused_at
        meta.loop_cooldown_until = None
        meta.loop_detected_at = None
        meta.recent_update_timestamps = []
        meta.recent_decisions = []
        meta.add_lifecycle_event = MagicMock()

        monitor = make_monitor(coherence=0.55, mean_risk=0.40)

        with patch.object(ald, "agent_metadata", {AGENT_ID: meta}), \
             patch("src.agent_metadata_persistence.agent_metadata", ald.agent_metadata), \
             patch.object(ald, "monitors", {AGENT_ID: monitor}), \
             patch.object(
                 agent_storage,
                 "resume_agent_if_pause_token",
                 AsyncMock(return_value={
                     "applied": True,
                     "pause_token": pause_token,
                     "dialectic_conditions": [],
                 }),
             ) as resume_mock, \
             patch.object(
                 agent_storage,
                 "persist_runtime_state",
                 AsyncMock(),
             ) as persist_mock:
            await ald._safety_net_resume(AGENT_ID, reason="dialectic-failed")

        assert meta.status == "active"
        resume_mock.assert_awaited_once()
        kwargs = resume_mock.await_args.kwargs
        assert kwargs["expected_pause_token"] == pause_token
        assert kwargs["dialectic_condition_additions"] == []
        assert kwargs["lifecycle_event"]["event"] == "safety_net_resumed"
        assert datetime.fromisoformat(kwargs["lifecycle_event"]["timestamp"]).tzinfo == timezone.utc
        persist_mock.assert_not_awaited()
        meta.add_lifecycle_event.assert_called_once_with(
            "safety_net_resumed",
            kwargs["lifecycle_event"]["reason"],
            timestamp=kwargs["lifecycle_event"]["timestamp"],
        )

    @pytest.mark.asyncio
    async def test_safety_net_resume_refusal_leaves_pause_untouched(self):
        from src import agent_loop_detection as ald
        from src import agent_storage

        pause_token = "2026-04-16T22:16:36+00:00"
        meta = make_agent_meta(status="paused", paused_at=pause_token)
        meta.add_lifecycle_event = MagicMock()
        monitor = make_monitor(coherence=0.55, mean_risk=0.40)

        with patch.object(ald, "agent_metadata", {AGENT_ID: meta}), \
             patch.object(ald, "monitors", {AGENT_ID: monitor}), \
             patch.object(
                 agent_storage,
                 "resume_agent_if_pause_token",
                 AsyncMock(return_value={
                     "applied": False,
                     "reason": "pause_generation_superseded",
                     "current_pause_token": "newer-pause",
                 }),
             ) as resume_mock:
            await ald._safety_net_resume(AGENT_ID, reason="dialectic-failed")

        resume_mock.assert_awaited_once()
        assert meta.status == "paused"
        assert meta.paused_at == pause_token
        meta.add_lifecycle_event.assert_not_called()
