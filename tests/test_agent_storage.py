"""
Comprehensive tests for src/agent_storage.py

Tests every public async function with mocked asyncpg pool/connections.
The module under test is a PostgreSQL-backed agent storage layer that
wraps DatabaseBackend operations into a higher-level AgentRecord API.
"""

import hashlib
import json
from datetime import datetime, timezone
from types import MethodType
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.db.base import AgentStateRecord, IdentityRecord
from src.db.mixins.identity import IdentityMixin

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_identity(
    agent_id: str = "agent-1",
    identity_id: int = 42,
    status: str = "active",
    metadata: dict | None = None,
    parent_agent_id: str | None = None,
    spawn_reason: str | None = None,
    api_key_hash: str = "abc123hash",
) -> IdentityRecord:
    """Build a minimal IdentityRecord for testing."""
    now = datetime.now(timezone.utc)
    return IdentityRecord(
        identity_id=identity_id,
        agent_id=agent_id,
        api_key_hash=api_key_hash,
        created_at=now,
        updated_at=now,
        status=status,
        parent_agent_id=parent_agent_id,
        spawn_reason=spawn_reason,
        metadata=metadata or {},
    )


_SENTINEL = object()

def _make_state(
    state_id: int = 1,
    identity_id: int = 42,
    agent_id: str = "agent-1",
    state_json: dict | None | object = _SENTINEL,
) -> AgentStateRecord:
    """Build a minimal AgentStateRecord for testing."""
    if state_json is _SENTINEL:
        state_json = {"health_status": "healthy", "E": 0.7}
    return AgentStateRecord(
        state_id=state_id,
        identity_id=identity_id,
        agent_id=agent_id,
        recorded_at=datetime.now(timezone.utc),
        entropy=0.15,
        integrity=0.8,void=-0.01,
        regime="nominal",
        coherence=0.5,
        state_json=state_json if state_json is not None else {},
    )


def _mock_db(**overrides) -> MagicMock:
    """
    Return a MagicMock that quacks like DatabaseBackend.

    Every method the module calls is pre-wired as an AsyncMock.
    Pass keyword overrides to set specific return values.
    """
    db = MagicMock()
    db.init = AsyncMock()
    db.get_identity = AsyncMock(return_value=overrides.get("get_identity", None))
    db.get_latest_agent_state = AsyncMock(return_value=overrides.get("get_latest_agent_state", None))
    db.upsert_agent = AsyncMock()
    db.upsert_identity = AsyncMock()
    db.update_agent_fields = AsyncMock()
    db.archive_agent = AsyncMock(return_value=True)
    db.update_identity_metadata = AsyncMock()
    db.update_identity_status = AsyncMock()
    db.list_identities = AsyncMock(return_value=overrides.get("list_identities", []))
    db.record_agent_state = AsyncMock(return_value=overrides.get("record_agent_state", 1))
    db.get_agent_state_history = AsyncMock(return_value=overrides.get("get_agent_state_history", []))

    # For list_agents label fetching -- db.acquire() is an async context manager
    if "acquire" in overrides:
        db.acquire = overrides["acquire"]
    else:
        mock_conn = AsyncMock()
        mock_conn.fetch = AsyncMock(return_value=[])
        db.acquire = MagicMock(return_value=AsyncMock(
            __aenter__=AsyncMock(return_value=mock_conn),
            __aexit__=AsyncMock(return_value=False),
        ))

    return db


class _AsyncContext:
    """Small observable async context manager for mocked pool/transactions."""

    def __init__(self, value=None):
        self.value = value
        self.exit_exc_type = None

    async def __aenter__(self):
        return self.value

    async def __aexit__(self, exc_type, _exc, _tb):
        self.exit_exc_type = exc_type
        return False


def _mock_transactional_db(*, row, execute_results=()):
    """Return a DB/connection pair suitable for direct SQL storage helpers."""
    conn = MagicMock()
    conn.fetchrow = AsyncMock(return_value=row)
    conn.execute = AsyncMock(side_effect=list(execute_results))
    transaction = _AsyncContext()
    conn.transaction = MagicMock(return_value=transaction)

    db = _mock_db()
    acquire = _AsyncContext(conn)
    db.acquire = MagicMock(return_value=acquire)
    for method_name in (
        "archive_agent",
        "reactivate_archived_agent",
        "pause_agent_with_token",
        "resume_agent_if_pause_token",
        "expire_pause_if_token",
        "read_authoritative_pause_binding",
    ):
        setattr(
            db,
            method_name,
            MethodType(getattr(IdentityMixin, method_name), db),
        )
    return db, conn, transaction


@pytest.fixture(autouse=True)
def _clear_db_ready_cache():
    """Reset the module-level _db_ready_cache between tests."""
    import src.agent_storage as mod
    mod._db_ready_cache.clear()
    yield
    mod._db_ready_cache.clear()


# ---------------------------------------------------------------------------
# _ensure_db_ready
# ---------------------------------------------------------------------------

class TestEnsureDbReady:
    """Tests for the internal _ensure_db_ready helper."""

    @pytest.mark.asyncio
    async def test_calls_init_once(self):
        db = _mock_db()
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import _ensure_db_ready
            await _ensure_db_ready()
            await _ensure_db_ready()  # second call should skip init
            db.init.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_raises_on_init_failure(self):
        db = _mock_db()
        db.init = AsyncMock(side_effect=RuntimeError("pg down"))
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import _ensure_db_ready
            with pytest.raises(RuntimeError, match="pg down"):
                await _ensure_db_ready()

    @pytest.mark.asyncio
    async def test_no_init_method(self):
        """If the backend has no init(), skip silently."""
        db = _mock_db()
        del db.init  # remove the attribute
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import _ensure_db_ready
            await _ensure_db_ready()  # should not raise


# ---------------------------------------------------------------------------
# get_agent
# ---------------------------------------------------------------------------

class TestGetAgent:

    @pytest.mark.asyncio
    async def test_archive_evidence_is_identical_on_single_and_paged_reads(self):
        from src import agent_storage, agent_metadata_persistence as persistence

        identity = _make_identity(status="archived")
        identity.disabled_at = datetime.now(timezone.utc)
        identity.registry_version = 71
        db = _mock_db(get_identity=identity, list_identities=[identity])
        with patch("src.agent_storage.get_db", return_value=db):
            single = await agent_storage.get_agent(identity.agent_id)
            paged, = await agent_storage.list_agents(include_archived=True)
        for record in (single, paged):
            meta = persistence._metadata_from_agent_record(record, "now")
            assert meta.archived_at == identity.disabled_at.isoformat()
            assert meta._registry_version == 71
            assert "_registry_version" not in meta.to_dict()

    @pytest.mark.asyncio
    async def test_returns_none_when_not_found(self):
        db = _mock_db(get_identity=None)
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import get_agent
            result = await get_agent("nonexistent")
            assert result is None

    @pytest.mark.asyncio
    async def test_returns_agent_record_with_health(self):
        identity = _make_identity(
            metadata={"tags": ["cli"], "notes": "test", "purpose": "testing"},
            parent_agent_id="parent-1",
            spawn_reason="test spawn",
        )
        state = _make_state(state_json={"health_status": "healthy", "E": 0.7})
        db = _mock_db(get_identity=identity, get_latest_agent_state=state)
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import get_agent
            rec = await get_agent("agent-1")

        assert rec is not None
        assert rec.agent_id == "agent-1"
        assert rec.api_key == ""  # never returns plaintext
        assert rec.status == "active"
        assert rec.tags == ["cli"]
        assert rec.notes == "test"
        assert rec.purpose == "testing"
        assert rec.parent_agent_id == "parent-1"
        assert rec.spawn_reason == "test spawn"
        assert rec.health_status == "healthy"
        assert rec.identity_id == 42

    @pytest.mark.asyncio
    async def test_health_defaults_unknown_when_no_state(self):
        identity = _make_identity()
        db = _mock_db(get_identity=identity, get_latest_agent_state=None)
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import get_agent
            rec = await get_agent("agent-1")
            assert rec.health_status == "unknown"

    @pytest.mark.asyncio
    async def test_health_defaults_unknown_when_state_json_empty(self):
        identity = _make_identity()
        state = _make_state(state_json={})
        db = _mock_db(get_identity=identity, get_latest_agent_state=state)
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import get_agent
            rec = await get_agent("agent-1")
            assert rec.health_status == "unknown"

    @pytest.mark.asyncio
    async def test_health_fallback_on_state_exception(self):
        """If get_latest_agent_state raises (schema mismatch), use metadata."""
        identity = _make_identity(metadata={"health_status": "degraded"})
        db = _mock_db(get_identity=identity)
        db.get_latest_agent_state = AsyncMock(side_effect=Exception("column missing"))
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import get_agent
            rec = await get_agent("agent-1")
            assert rec.health_status == "degraded"

    @pytest.mark.asyncio
    async def test_no_state_lookup_when_no_identity_id(self):
        """If identity_id is falsy (0 or None), skip state lookup."""
        identity = _make_identity(identity_id=0)
        db = _mock_db(get_identity=identity)
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import get_agent
            rec = await get_agent("agent-1")
            db.get_latest_agent_state.assert_not_awaited()
            assert rec.health_status == "unknown"


# ---------------------------------------------------------------------------
# agent_exists
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# create_agent
# ---------------------------------------------------------------------------

class TestCreateAgent:

    @pytest.mark.asyncio
    async def test_creates_new_agent(self):
        db = _mock_db(get_identity=None)
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import create_agent
            rec = await create_agent(
                "new-agent",
                "my-api-key",
                status="active",
                tags=["test"],
                notes="hello",
                purpose="unit-test",
                parent_agent_id="parent-1",
                spawn_reason="testing",
            )

        assert rec.agent_id == "new-agent"
        assert rec.api_key == "my-api-key"  # plaintext returned for new agents
        assert rec.api_key_hash == hashlib.sha256(b"my-api-key").hexdigest()
        assert rec.status == "active"
        assert rec.tags == ["test"]
        assert rec.notes == "hello"
        assert rec.purpose == "unit-test"
        assert rec.parent_agent_id == "parent-1"
        assert rec.spawn_reason == "testing"
        assert rec.health_status == "unknown"
        assert rec.created_at is not None

        db.upsert_agent.assert_awaited_once()
        db.upsert_identity.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_raises_if_agent_already_exists(self):
        db = _mock_db(get_identity=_make_identity())
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import create_agent
            with pytest.raises(ValueError, match="already exists"):
                await create_agent("agent-1", "key")

    @pytest.mark.asyncio
    async def test_empty_api_key_hashes_to_empty(self):
        db = _mock_db(get_identity=None)
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import create_agent
            rec = await create_agent("agent-empty-key", "")
            assert rec.api_key_hash == ""

    @pytest.mark.asyncio
    async def test_default_tags_is_empty_list(self):
        db = _mock_db(get_identity=None)
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import create_agent
            rec = await create_agent("agent-no-tags", "key")
            assert rec.tags == []

    @pytest.mark.asyncio
    async def test_custom_created_at(self):
        ts = datetime(2025, 1, 1, tzinfo=timezone.utc)
        db = _mock_db(get_identity=None)
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import create_agent
            rec = await create_agent("agent-ts", "key", created_at=ts)
            assert rec.created_at == ts
            assert rec.updated_at == ts

    @pytest.mark.asyncio
    async def test_upsert_identity_metadata_has_source(self):
        db = _mock_db(get_identity=None)
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import create_agent
            await create_agent("agent-src", "key", tags=["a"])

        call_kwargs = db.upsert_identity.call_args
        metadata = call_kwargs.kwargs.get("metadata") or call_kwargs[1].get("metadata")
        assert metadata["source"] == "agent_storage.create_agent"
        assert metadata["total_updates"] == 0
        assert metadata["tags"] == ["a"]

    @pytest.mark.asyncio
    async def test_skips_upsert_agent_when_method_missing(self):
        """If db doesn't have upsert_agent, skip it (no error)."""
        db = _mock_db(get_identity=None)
        del db.upsert_agent  # remove attribute so hasattr returns False
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import create_agent
            rec = await create_agent("agent-no-upsert", "key")
            assert rec.agent_id == "agent-no-upsert"
            # upsert_identity should still be called
            db.upsert_identity.assert_awaited_once()


# ---------------------------------------------------------------------------
# get_or_create_agent
# ---------------------------------------------------------------------------

class TestGetOrCreateAgent:

    @pytest.mark.asyncio
    async def test_returns_existing_agent(self):
        identity = _make_identity(metadata={"tags": ["existing"]})
        db = _mock_db(get_identity=identity, get_latest_agent_state=None)
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import get_or_create_agent
            rec, is_new = await get_or_create_agent("agent-1", "new-key")

        assert is_new is False
        assert rec.agent_id == "agent-1"
        assert rec.api_key == "new-key"  # caller's key is set on existing
        db.upsert_identity.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_creates_when_not_found(self):
        db = _mock_db(get_identity=None)
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import get_or_create_agent
            rec, is_new = await get_or_create_agent("new-agent", "key", tags=["auto"])

        assert is_new is True
        assert rec.agent_id == "new-agent"
        db.upsert_identity.assert_awaited_once()


# ---------------------------------------------------------------------------
# update_agent
# ---------------------------------------------------------------------------

class TestUpdateAgent:

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failure", ["update_agent_fields", "update_identity_metadata", "update_identity_status"])
    async def test_refused_write_never_mirrors_status(self, failure):
        from src.agent_storage import update_agent
        db = _mock_db()
        getattr(db, failure).return_value = False
        with patch("src.agent_storage.get_db", return_value=db), patch(
            "src.agent_metadata_persistence.mirror_status_to_dict"
        ) as mirror:
            assert await update_agent("agent-1", status="active") is False
        mirror.assert_not_called()
        if failure != "update_identity_status":
            db.update_identity_status.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("results", [(), ("UPDATE 0",), ("UPDATE 1", "UPDATE 0"), ("UPDATE 1", "UPDATE 1")])
    async def test_reactivation_requires_both_writes(self, results):
        db, conn, transaction = _mock_transactional_db(
            row={"agent_status": "archived", "identity_status": "archived"} if results else None, execute_results=results,
        )
        if "UPDATE 0" in results:
            with pytest.raises(RuntimeError):
                await db.reactivate_archived_agent("agent-1")
            assert transaction.exit_exc_type is RuntimeError
        else:
            assert await db.reactivate_archived_agent("agent-1") == ("active" if results else None)
            assert transaction.exit_exc_type is None
        query = conn.fetchrow.await_args.args[0]
        assert "FOR UPDATE OF a, i" in query
        assert "i.status = 'archived'" in query
        assert "paused_at" in query
        assert conn.execute.await_count == len(results)
        if len(results) == 2:
            assert "archived_at = NULL" in conn.execute.await_args_list[0].args[0]
            assert "disabled_at = NULL" in conn.execute.await_args_list[1].args[0]

    @pytest.mark.asyncio
    async def test_reactivation_accepts_archived_identity_with_active_agent(self):
        db, conn, _ = _mock_transactional_db(
            row={"agent_status": "active", "identity_status": "archived"}, execute_results=("UPDATE 1", "UPDATE 1"),
        )
        assert await db.reactivate_archived_agent("agent-1")
        # The SELECT and the guarded write must both allow a partial archive.
        assert "a.status IN ('archived', 'active'," in conn.fetchrow.await_args.args[0]
        assert "status = $2" in conn.execute.await_args_list[0].args[0]
        assert conn.execute.await_args_list[0].args[2] == "active"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("status", "token", "expected"), [
        ("active", None, "active"), ("active", "hold", "paused"),
        ("paused", "hold", "paused"), ("waiting_input", None, "waiting_input"),
    ])
    async def test_racing_reactivation_is_read_only_after_success(self, status, token, expected):
        db, conn, _ = _mock_transactional_db(
            row={"agent_status": status, "identity_status": status, "pause_token": token},
        )
        assert await db.reactivate_archived_agent("agent-1") == expected
        conn.execute.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", ["waiting_input", "paused"])
    async def test_partial_archive_has_a_recovery_path(self, status):
        from src.db.mixins.identity import ArchivedPausePending

        db, conn, _ = _mock_transactional_db(
            row={"agent_status": status, "identity_status": "archived", "pause_token": None},
            execute_results=("UPDATE 1", "UPDATE 1"),
        )
        if status == "paused":
            with pytest.raises(ArchivedPausePending):
                await db.reactivate_archived_agent("agent-1")
            conn.execute.assert_not_awaited()
        else:
            assert await db.reactivate_archived_agent("agent-1")
            assert "response_completed" in conn.execute.await_args_list[1].args[0]
        assert f"'{status}'" in conn.fetchrow.await_args.args[0]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("release", [
        "resumed", "pause_auto_expired", "safety_net_resumed", "pause_metadata_reconciled",
    ])
    async def test_reactivation_repairs_resolved_pause(self, release):
        token = "2026-01-01T00:00:00Z"
        events = [
            {"event": "paused", "timestamp": token},
            {"event": release, "timestamp": "2026-01-01T00:01:00Z"},
        ]
        db, conn, _ = _mock_transactional_db(
            row={"agent_status": "archived", "identity_status": "archived",
                 "pause_token": None if release == "pause_metadata_reconciled" else token,
                 "events": json.dumps(events)},
            execute_results=("UPDATE 1", "UPDATE 1"),
        )
        assert await db.reactivate_archived_agent("agent-1") == "active"
        assert "lifecycle_events" in conn.fetchrow.await_args.args[0]
        assert "metadata - 'paused_at'" in conn.execute.await_args_list[1].args[0]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("events", [
        [],
        [{"event": "resumed"}],
        [{"event": "paused", "timestamp": "old"}, {"event": "resumed"}],
        [{"event": "paused", "timestamp": "held"}, "incomplete"],
        [{"event": "paused", "timestamp": "held"}, {"event": "resumed"},
         {"event": "paused", "timestamp": "newer"}],
        [{"event": "paused", "timestamp": "held"}, {"event": "pause_auto_expired", "pause_token": "old"}],
    ])
    async def test_reactivation_reports_archived_pause_without_writing(self, events):
        from src.db.mixins.identity import ArchivedPausePending

        db, conn, _ = _mock_transactional_db(
            row={"agent_status": "archived", "identity_status": "archived", "pause_token": "held", "events": events},
        )
        with pytest.raises(ArchivedPausePending):
            await db.reactivate_archived_agent("agent-1")
        conn.execute.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("token", [None, "", "different"])
    async def test_reactivation_refuses_unmatched_pause_history(self, token):
        from src.db.mixins.identity import ArchivedPausePending

        db, conn, _ = _mock_transactional_db(
            row={"agent_status": "archived", "identity_status": "archived", "pause_token": token,
                 "events": [{"event": "paused", "timestamp": "original"}]},
            execute_results=("UPDATE 1", "UPDATE 1"),
        )
        with pytest.raises(ArchivedPausePending):
            await db.reactivate_archived_agent("agent-1")
        conn.execute.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_updates_metadata_and_status(self):
        db = _mock_db()
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import update_agent
            result = await update_agent(
                "agent-1",
                status="paused",
                tags=["updated"],
                notes="new notes",
                purpose="new purpose",
            )

        assert result is True
        db.update_agent_fields.assert_awaited_once()
        db.update_identity_metadata.assert_awaited_once()
        db.update_identity_status.assert_awaited_once()

        # Check metadata merge args
        meta_call = db.update_identity_metadata.call_args
        metadata_arg = meta_call[0][1] if len(meta_call[0]) > 1 else meta_call.kwargs.get("metadata")
        assert metadata_arg is not None

    @pytest.mark.asyncio
    async def test_status_archived_sets_disabled_at(self):
        db = _mock_db()
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import update_agent
            await update_agent("agent-1", status="archived")

        status_call = db.update_identity_status.call_args
        assert status_call[1].get("status") or status_call[0][1] == "archived"
        # disabled_at should be set
        disabled_at = status_call[1].get("disabled_at") or (status_call[0][2] if len(status_call[0]) > 2 else None)
        assert disabled_at is not None

    @pytest.mark.asyncio
    async def test_status_deleted_sets_disabled_at(self):
        db = _mock_db()
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import update_agent
            await update_agent("agent-1", status="deleted")

        status_call = db.update_identity_status.call_args
        disabled_at = status_call[1].get("disabled_at") or (status_call[0][2] if len(status_call[0]) > 2 else None)
        assert disabled_at is not None

    @pytest.mark.asyncio
    async def test_active_status_no_disabled_at(self):
        db = _mock_db()
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import update_agent
            await update_agent("agent-1", status="active")

        status_call = db.update_identity_status.call_args
        # For active status, disabled_at should be None
        disabled_at = status_call.kwargs.get("disabled_at")
        if disabled_at is None and len(status_call.args) > 2:
            disabled_at = status_call.args[2]
        assert disabled_at is None

    @pytest.mark.asyncio
    async def test_no_status_update_skips_update_identity_status(self):
        db = _mock_db()
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import update_agent
            await update_agent("agent-1", tags=["only-tags"])

        db.update_identity_status.assert_not_awaited()
        db.update_identity_metadata.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_skips_update_agent_fields_when_missing(self):
        db = _mock_db()
        del db.update_agent_fields
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import update_agent
            result = await update_agent("agent-1", notes="ok")
            assert result is True

    @pytest.mark.asyncio
    async def test_metadata_updates_include_updated_at(self):
        db = _mock_db()
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import update_agent
            await update_agent("agent-1", notes="timestamped")

        meta_call = db.update_identity_metadata.call_args
        metadata_arg = meta_call[0][1] if len(meta_call[0]) > 1 else meta_call.kwargs.get("metadata")
        assert "updated_at" in metadata_arg

    @pytest.mark.asyncio
    async def test_parent_and_spawn_reason(self):
        db = _mock_db()
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import update_agent
            await update_agent("agent-1", parent_agent_id="parent-2", spawn_reason="forked")

        fields_call = db.update_agent_fields.call_args
        assert fields_call.kwargs.get("parent_agent_id") == "parent-2"
        assert fields_call.kwargs.get("spawn_reason") == "forked"


# ---------------------------------------------------------------------------
# authoritative pause publication, binding, and exact-generation resume
# ---------------------------------------------------------------------------

class TestPauseAgentWithToken:

    @pytest.mark.asyncio
    async def test_pause_publishes_token_event_and_both_statuses_atomically(self):
        old_event = {"event": "onboarded"}
        pause_event = {"event": "paused", "actuation_id": "act-1"}
        db, conn, transaction = _mock_transactional_db(
            row={
                "agent_status": "active",
                "identity_status": "active",
                "metadata": {"lifecycle_events": [old_event]},
            },
            execute_results=("UPDATE 1", "UPDATE 1"),
        )
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import pause_agent_with_token

            result = await pause_agent_with_token(
                "agent-1",
                pause_token="pause-1",
                lifecycle_event=pause_event,
            )

        assert result == {"applied": True, "pause_token": "pause-1"}
        assert transaction.exit_exc_type is None
        assert conn.execute.await_count == 2
        agent_update, identity_update = conn.execute.await_args_list
        assert "status = 'paused'" in agent_update.args[0]
        assert agent_update.args[1:] == ("agent-1", "active")
        assert "status = 'paused'" in identity_update.args[0]
        assert identity_update.args[1] == "agent-1"
        assert json.loads(identity_update.args[2]) == {
            "paused_at": "pause-1",
            "lifecycle_events": [old_event, pause_event],
        }
        assert identity_update.args[3] == "active"

    @pytest.mark.asyncio
    async def test_same_committed_generation_is_idempotent(self):
        db, conn, transaction = _mock_transactional_db(row={
            "agent_status": "paused",
            "identity_status": "paused",
            "metadata": {"paused_at": "pause-1"},
        })
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import pause_agent_with_token

            result = await pause_agent_with_token(
                "agent-1",
                pause_token="pause-1",
                lifecycle_event={"event": "paused"},
            )

        assert result == {
            "applied": True,
            "idempotent": True,
            "pause_token": "pause-1",
        }
        conn.execute.assert_not_awaited()
        assert transaction.exit_exc_type is None

    @pytest.mark.asyncio
    async def test_status_disagreement_is_atomically_repaired_by_new_pause(self):
        db, conn, transaction = _mock_transactional_db(
            row={
            "agent_status": "active",
            "identity_status": "paused",
            "metadata": {"paused_at": "pause-1"},
            },
            execute_results=("UPDATE 1", "UPDATE 1"),
        )
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import pause_agent_with_token

            result = await pause_agent_with_token(
                "agent-1",
                pause_token="pause-2",
                lifecycle_event={"event": "paused"},
            )

        assert result == {
            "applied": True,
            "pause_token": "pause-2",
            "reconciled_status_mismatch": True,
            "previous_agent_status": "active",
            "previous_identity_status": "paused",
        }
        assert conn.execute.await_count == 2
        assert transaction.exit_exc_type is None

    @pytest.mark.asyncio
    async def test_terminal_status_disagreement_still_refuses_without_writes(self):
        db, conn, transaction = _mock_transactional_db(row={
            "agent_status": "active",
            "identity_status": "archived",
            "metadata": {},
        })
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import pause_agent_with_token

            result = await pause_agent_with_token(
                "agent-1",
                pause_token="pause-2",
                lifecycle_event={"event": "paused"},
            )

        assert result == {
            "applied": False,
            "reason": "terminal_agent_status",
            "agent_status": "active",
            "identity_status": "archived",
        }
        conn.execute.assert_not_awaited()
        assert transaction.exit_exc_type is None

    @pytest.mark.asyncio
    async def test_paused_rows_without_a_token_are_repaired_by_new_pause(self):
        db, conn, transaction = _mock_transactional_db(
            row={
                "agent_status": "paused",
                "identity_status": "paused",
                "metadata": {},
            },
            execute_results=("UPDATE 1", "UPDATE 1"),
        )
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import pause_agent_with_token

            result = await pause_agent_with_token(
                "agent-1",
                pause_token="pause-2",
                lifecycle_event={"event": "paused"},
            )

        assert result["applied"] is True
        assert result["pause_token"] == "pause-2"
        assert result["repaired_missing_pause_token"] is True
        assert conn.execute.await_count == 2
        assert transaction.exit_exc_type is None

    @pytest.mark.asyncio
    async def test_second_update_failure_exits_transaction_with_exception(self):
        db, conn, transaction = _mock_transactional_db(
            row={
                "agent_status": "active",
                "identity_status": "active",
                "metadata": {},
            },
            execute_results=("UPDATE 1", "UPDATE 0"),
        )
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import pause_agent_with_token

            with pytest.raises(RuntimeError, match="CAS lost on core.identities"):
                await pause_agent_with_token(
                    "agent-1",
                    pause_token="pause-1",
                    lifecycle_event={"event": "paused"},
                )

        assert conn.execute.await_count == 2
        assert transaction.exit_exc_type is RuntimeError


class TestReadAuthoritativePauseBinding:

    @pytest.mark.asyncio
    async def test_paused_status_binds_exact_generation_token(self):
        db, conn, _transaction = _mock_transactional_db(
            row={
                "agent_status": "paused",
                "identity_status": "paused",
                "pause_token": "pause-2026-10-16T10:00:00Z",
            }
        )
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import read_authoritative_pause_binding

            result = await read_authoritative_pause_binding("agent-1")

        assert result == {
            "pause_effect_required": True,
            "pause_token": "pause-2026-10-16T10:00:00Z",
            "status": "paused",
        }
        sql, bound_agent_id = conn.fetchrow.await_args.args
        assert "JOIN core.identities" in sql
        assert bound_agent_id == "agent-1"

    @pytest.mark.asyncio
    async def test_active_status_records_explicit_no_op_binding(self):
        db, _conn, _transaction = _mock_transactional_db(
            row={
                "agent_status": "active",
                "identity_status": "active",
                "pause_token": None,
            }
        )
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import read_authoritative_pause_binding

            result = await read_authoritative_pause_binding("agent-1")

        assert result == {
            "pause_effect_required": False,
            "pause_token": None,
            "status": "active",
        }

    @pytest.mark.asyncio
    async def test_active_status_ignores_stale_metadata_pause_token(self):
        """Old active rows can retain an expired token; status is authoritative."""
        db, _conn, _transaction = _mock_transactional_db(
            row={
                "agent_status": "active",
                "identity_status": "active",
                "pause_token": "stale-pause-token",
            }
        )
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import read_authoritative_pause_binding

            result = await read_authoritative_pause_binding("agent-1")

        assert result == {
            "pause_effect_required": False,
            "pause_token": None,
            "status": "active",
        }

    @pytest.mark.asyncio
    async def test_status_disagreement_fails_closed(self):
        db, _conn, _transaction = _mock_transactional_db(
            row={
                "agent_status": "paused",
                "identity_status": "active",
                "pause_token": "pause-1",
            }
        )
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import read_authoritative_pause_binding

            with pytest.raises(RuntimeError, match="status copies disagree"):
                await read_authoritative_pause_binding("agent-1")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("pause_token", [None, "", "   "])
    async def test_paused_status_without_generation_token_fails_closed(
        self, pause_token
    ):
        db, _conn, _transaction = _mock_transactional_db(
            row={
                "agent_status": "paused",
                "identity_status": "paused",
                "pause_token": pause_token,
            }
        )
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import read_authoritative_pause_binding

            with pytest.raises(RuntimeError, match="no pause generation token"):
                await read_authoritative_pause_binding("agent-1")


class TestResumeAgentIfPauseToken:

    @pytest.mark.asyncio
    @pytest.mark.parametrize("event", ["dialectic_resumed", "safety_net_resumed"])
    async def test_exact_token_merges_locked_conditions_and_updates_both_statuses(self, event):
        existing_condition = {"condition": "preserve durable condition"}
        added_condition = {"condition": "add reviewer condition"}
        old_event = {"event": "paused"}
        resume_event = {"event": event, "timestamp": "resume-stamp"}
        db, conn, transaction = _mock_transactional_db(
            row={
                "agent_status": "paused",
                "identity_status": "paused",
                "metadata": {
                    "paused_at": "pause-1",
                    "dialectic_conditions": [existing_condition],
                    "lifecycle_events": [old_event],
                    "recent_update_timestamps": ["pre-pause"],
                    "recent_decisions": ["pause"],
                },
            },
            execute_results=("UPDATE 1", "UPDATE 1"),
        )
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import resume_agent_if_pause_token

            result = await resume_agent_if_pause_token(
                "agent-1",
                expected_pause_token="pause-1",
                dialectic_condition_additions=[added_condition],
                lifecycle_event=resume_event,
            )

        assert result == {
            "applied": True,
            "pause_token": "pause-1",
            "dialectic_conditions": [existing_condition, added_condition],
        }
        assert transaction.exit_exc_type is None
        assert conn.execute.await_count == 2
        agent_update, identity_update = conn.execute.await_args_list
        assert "UPDATE core.agents" in agent_update.args[0]
        assert "status = 'active'" in agent_update.args[0]
        assert agent_update.args[1:] == ("agent-1",)
        assert "UPDATE core.identities" in identity_update.args[0]
        assert "status = 'active'" in identity_update.args[0]
        assert identity_update.args[1] == "agent-1"
        metadata_patch = json.loads(identity_update.args[2])
        if event == "safety_net_resumed":
            assert metadata_patch.pop("recent_update_timestamps", None) == []
            assert metadata_patch.pop("recent_decisions", None) == []
        assert metadata_patch == {
            "paused_at": None,
            "loop_cooldown_until": None,
            "loop_detected_at": None,
            "loop_clear_id": "resume-stamp",
            "lifecycle_events": [old_event, resume_event],
            "dialectic_conditions": [existing_condition, added_condition],
        }
        assert identity_update.args[3] == "pause-1"

    @pytest.mark.asyncio
    async def test_condition_cap_returns_exact_newest_twenty(self):
        existing = [{"condition": f"old-{index}"} for index in range(20)]
        additions = [{"condition": f"new-{index}"} for index in range(15)]
        expected = (existing + additions)[-20:]
        db, conn, _transaction = _mock_transactional_db(
            row={
                "agent_status": "paused",
                "identity_status": "paused",
                "metadata": {
                    "paused_at": "pause-1",
                    "dialectic_conditions": existing,
                },
            },
            execute_results=("UPDATE 1", "UPDATE 1"),
        )
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import resume_agent_if_pause_token

            result = await resume_agent_if_pause_token(
                "agent-1",
                expected_pause_token="pause-1",
                dialectic_condition_additions=additions,
                lifecycle_event={"event": "dialectic_resumed"},
            )

        assert result["dialectic_conditions"] == expected
        identity_update = conn.execute.await_args_list[1]
        metadata_patch = json.loads(identity_update.args[2])
        assert metadata_patch["dialectic_conditions"] == expected

    @pytest.mark.asyncio
    async def test_token_mismatch_refuses_without_writes(self):
        db, conn, transaction = _mock_transactional_db(
            row={
                "agent_status": "paused",
                "identity_status": "paused",
                "metadata": {"paused_at": "pause-new"},
            }
        )
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import resume_agent_if_pause_token

            result = await resume_agent_if_pause_token(
                "agent-1",
                expected_pause_token="pause-old",
                dialectic_condition_additions=[],
                lifecycle_event={"event": "dialectic_resumed"},
            )

        assert result == {
            "applied": False,
            "reason": "pause_generation_superseded",
            "agent_status": "paused",
            "identity_status": "paused",
            "current_pause_token": "pause-new",
        }
        conn.execute.assert_not_awaited()
        assert transaction.exit_exc_type is None

    @pytest.mark.asyncio
    async def test_status_mismatch_refuses_without_writes(self):
        db, conn, transaction = _mock_transactional_db(
            row={
                "agent_status": "paused",
                "identity_status": "active",
                "metadata": {"paused_at": "pause-1"},
            }
        )
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import resume_agent_if_pause_token

            result = await resume_agent_if_pause_token(
                "agent-1",
                expected_pause_token="pause-1",
                dialectic_condition_additions=[],
                lifecycle_event={"event": "dialectic_resumed"},
            )

        assert result["applied"] is False
        assert result["reason"] == "durable_status_mismatch"
        assert result["agent_status"] == "paused"
        assert result["identity_status"] == "active"
        conn.execute.assert_not_awaited()
        assert transaction.exit_exc_type is None

    @pytest.mark.asyncio
    async def test_second_update_failure_exits_transaction_with_exception(self):
        db, conn, transaction = _mock_transactional_db(
            row={
                "agent_status": "paused",
                "identity_status": "paused",
                "metadata": {"paused_at": "pause-1"},
            },
            execute_results=("UPDATE 1", "UPDATE 0"),
        )
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import resume_agent_if_pause_token

            with pytest.raises(RuntimeError, match="CAS lost on core.identities"):
                await resume_agent_if_pause_token(
                    "agent-1",
                    expected_pause_token="pause-1",
                    dialectic_condition_additions=[],
                    lifecycle_event={"event": "dialectic_resumed"},
                )

        assert conn.execute.await_count == 2
        assert transaction.exit_exc_type is RuntimeError


class TestExpirePauseIfToken:

    @pytest.mark.asyncio
    async def test_exact_paused_generation_expires_atomically(self):
        old_event = {"event": "paused"}
        expiry_event = {"event": "pause_auto_expired", "timestamp": "expiry-stamp"}
        db, conn, transaction = _mock_transactional_db(
            row={
                "agent_status": "paused",
                "identity_status": "paused",
                "metadata": {
                    "paused_at": "pause-1",
                    "lifecycle_events": [old_event],
                },
            },
            execute_results=("UPDATE 1", "UPDATE 1"),
        )
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import expire_pause_if_token

            result = await expire_pause_if_token(
                "agent-1",
                expected_pause_token="pause-1",
                lifecycle_event=expiry_event,
            )

        assert result == {"applied": True, "pause_token": "pause-1"}
        agent_update, identity_update = conn.execute.await_args_list
        assert agent_update.args[1:] == ("agent-1", "paused")
        assert identity_update.args[3:] == ("pause-1", "paused")
        metadata_patch = json.loads(identity_update.args[2])
        assert metadata_patch == {
            "paused_at": None,
            "loop_cooldown_until": None,
            "loop_detected_at": None,
            "loop_clear_id": "expiry-stamp",
            "lifecycle_events": [old_event, expiry_event],
        }
        assert transaction.exit_exc_type is None

    @pytest.mark.asyncio
    async def test_matching_active_statuses_without_token_are_authoritative(
        self,
    ):
        db, conn, transaction = _mock_transactional_db(
            row={
                "agent_status": "active",
                "identity_status": "active",
                "metadata": {"paused_at": None},
            }
        )
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import expire_pause_if_token

            result = await expire_pause_if_token(
                "agent-1",
                expected_pause_token="pause-local",
                lifecycle_event={"event": "pause_auto_expired"},
            )

        assert result == {
            "applied": True,
            "already_active": True,
            "pause_token": "pause-local",
            "current_pause_token": None,
        }
        conn.execute.assert_not_awaited()
        assert transaction.exit_exc_type is None

    @pytest.mark.asyncio
    async def test_matching_active_statuses_clean_exact_stale_token(self):
        old_event = {"event": "paused"}
        expiry_event = {"event": "pause_auto_expired"}
        db, conn, transaction = _mock_transactional_db(
            row={
                "agent_status": "active",
                "identity_status": "active",
                "metadata": {
                    "paused_at": "pause-local",
                    "lifecycle_events": [old_event],
                },
            },
            execute_results=("UPDATE 1",),
        )
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import expire_pause_if_token

            result = await expire_pause_if_token(
                "agent-1",
                expected_pause_token="pause-local",
                lifecycle_event=expiry_event,
            )

        assert result == {
            "applied": True,
            "pause_token": "pause-local",
            "repaired_stale_pause_token": True,
        }
        identity_update = conn.execute.await_args
        assert identity_update.args[3:] == ("pause-local", "active")
        metadata_patch = json.loads(identity_update.args[2])
        assert metadata_patch["paused_at"] is None
        assert metadata_patch["lifecycle_events"][0] == old_event
        assert metadata_patch["lifecycle_events"][1]["event"] == (
            "pause_metadata_reconciled"
        )
        assert transaction.exit_exc_type is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("stale_token", ["pause-other", ""])
    async def test_active_statuses_clean_any_stale_string_token(
        self, stale_token
    ):
        db, conn, transaction = _mock_transactional_db(
            row={
                "agent_status": "active",
                "identity_status": "active",
                "metadata": {"paused_at": stale_token},
            },
            execute_results=("UPDATE 1",),
        )
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import expire_pause_if_token

            result = await expire_pause_if_token(
                "agent-1",
                expected_pause_token="pause-old",
                lifecycle_event={"event": "pause_auto_expired"},
            )

        assert result == {
            "applied": True,
            "pause_token": "pause-old",
            "repaired_stale_pause_token": True,
        }
        identity_update = conn.execute.await_args
        assert identity_update.args[3:] == (stale_token, "active")
        metadata_patch = json.loads(identity_update.args[2])
        assert metadata_patch["paused_at"] is None
        assert metadata_patch["lifecycle_events"][0]["event"] == (
            "pause_metadata_reconciled"
        )
        assert transaction.exit_exc_type is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("agent_status", "identity_status"),
        [("active", "paused"), ("paused", "active")],
    )
    async def test_exact_token_repairs_active_paused_split(
        self, agent_status, identity_status
    ):
        db, conn, transaction = _mock_transactional_db(
            row={
                "agent_status": agent_status,
                "identity_status": identity_status,
                "metadata": {"paused_at": "pause-1"},
            },
            execute_results=("UPDATE 1", "UPDATE 1"),
        )
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import expire_pause_if_token

            result = await expire_pause_if_token(
                "agent-1",
                expected_pause_token="pause-1",
                lifecycle_event={"event": "pause_auto_expired"},
            )

        assert result["applied"] is True
        assert result["reconciled_status_mismatch"] is True
        assert result["previous_agent_status"] == agent_status
        assert result["previous_identity_status"] == identity_status
        agent_update, identity_update = conn.execute.await_args_list
        assert agent_update.args[1:] == ("agent-1", agent_status)
        assert identity_update.args[3:] == (
            "pause-1", identity_status
        )
        assert transaction.exit_exc_type is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("durable_token", [None, "pause-new"])
    async def test_unbound_status_split_requires_operator_reconciliation(
        self, durable_token
    ):
        db, conn, transaction = _mock_transactional_db(
            row={
                "agent_status": "active",
                "identity_status": "paused",
                "metadata": {"paused_at": durable_token},
            }
        )
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import expire_pause_if_token

            result = await expire_pause_if_token(
                "agent-1",
                expected_pause_token="pause-old",
                lifecycle_event={"event": "pause_auto_expired"},
            )

        assert result["applied"] is False
        assert result["reason"] == "operator_reconciliation_required"
        assert result["current_pause_token"] == durable_token
        conn.execute.assert_not_awaited()
        assert transaction.exit_exc_type is None

    @pytest.mark.asyncio
    async def test_missing_durable_identity_requires_repair(self):
        db, conn, transaction = _mock_transactional_db(row=None)
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import expire_pause_if_token

            result = await expire_pause_if_token(
                "agent-1",
                expected_pause_token="pause-1",
                lifecycle_event={"event": "pause_auto_expired"},
            )

        assert result == {
            "applied": False,
            "reason": "durable_identity_missing",
        }
        conn.execute.assert_not_awaited()
        assert transaction.exit_exc_type is None

    @pytest.mark.asyncio
    async def test_terminal_status_never_reactivates(self):
        db, conn, transaction = _mock_transactional_db(
            row={
                "agent_status": "archived",
                "identity_status": "archived",
                "metadata": {"paused_at": "pause-1"},
            }
        )
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import expire_pause_if_token

            result = await expire_pause_if_token(
                "agent-1",
                expected_pause_token="pause-1",
                lifecycle_event={"event": "pause_auto_expired"},
            )

        assert result["applied"] is False
        assert result["reason"] == "terminal_agent_status"
        conn.execute.assert_not_awaited()
        assert transaction.exit_exc_type is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("pause_token", [None, "", "   "])
    async def test_missing_expected_token_refuses_before_read(self, pause_token):
        db, conn, transaction = _mock_transactional_db(row=None)
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import expire_pause_if_token

            result = await expire_pause_if_token(
                "agent-1",
                expected_pause_token=pause_token,
                lifecycle_event={"event": "pause_auto_expired"},
            )

        assert result == {"applied": False, "reason": "pause_token_missing"}
        conn.fetchrow.assert_not_awaited()
        conn.execute.assert_not_awaited()
        assert transaction.exit_exc_type is None

    @pytest.mark.asyncio
    async def test_unrelated_nonterminal_status_refuses_without_writes(self):
        db, conn, transaction = _mock_transactional_db(
            row={
                "agent_status": "waiting_input",
                "identity_status": "paused",
                "metadata": {"paused_at": "pause-1"},
            }
        )
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import expire_pause_if_token

            result = await expire_pause_if_token(
                "agent-1",
                expected_pause_token="pause-1",
                lifecycle_event={"event": "pause_auto_expired"},
            )

        assert result["applied"] is False
        assert result["reason"] == "operator_reconciliation_required"
        conn.execute.assert_not_awaited()
        assert transaction.exit_exc_type is None

    @pytest.mark.asyncio
    async def test_second_update_failure_rolls_back_expiry(self):
        db, conn, transaction = _mock_transactional_db(
            row={
                "agent_status": "paused",
                "identity_status": "paused",
                "metadata": {"paused_at": "pause-1"},
            },
            execute_results=("UPDATE 1", "UPDATE 0"),
        )
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import expire_pause_if_token

            with pytest.raises(
                RuntimeError, match="pause expiry CAS lost on core.identities"
            ):
                await expire_pause_if_token(
                    "agent-1",
                    expected_pause_token="pause-1",
                    lifecycle_event={"event": "pause_auto_expired"},
                )

        assert conn.execute.await_count == 2
        assert transaction.exit_exc_type is RuntimeError


# ---------------------------------------------------------------------------
# archive_agent
# ---------------------------------------------------------------------------

class TestArchiveAgent:

    @pytest.mark.asyncio
    async def test_sets_archived_status(self):
        db = _mock_db()
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import archive_agent
            result = await archive_agent("agent-1")

        assert result is True
        db.archive_agent.assert_awaited_once()
        key, stamp = db.archive_agent.await_args.args
        assert key == "agent-1" and stamp.tzinfo == timezone.utc
        db.update_identity_status.assert_not_awaited()
        db.update_agent_fields.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("results", [("UPDATE 0",), ("UPDATE 1", "UPDATE 0"), ("UPDATE 1", "UPDATE 1")])
    async def test_archive_requires_both_rows(self, results):
        db, conn, transaction = _mock_transactional_db(row=None, execute_results=results)
        stamp = datetime.now(timezone.utc)
        if results == ("UPDATE 1", "UPDATE 0"):
            with pytest.raises(RuntimeError, match="identity update failed"):
                await db.archive_agent("agent-1", stamp)
            assert transaction.exit_exc_type is RuntimeError
        else:
            assert await db.archive_agent("agent-1", stamp) is (len(results) == 2)
        assert conn.execute.await_count == len(results)
        assert "archived_at = $2" in conn.execute.await_args_list[0].args[0]
        if len(results) == 2:
            assert "disabled_at = $2" in conn.execute.await_args_list[1].args[0]
        for call in conn.execute.await_args_list:
            assert "status = 'archived'" in call.args[0]
            assert call.args[1:] == ("agent-1", stamp)


# ---------------------------------------------------------------------------
# delete_agent
# ---------------------------------------------------------------------------

class TestDeleteAgent:

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failure_step", ["update_identity_status", "update_agent_fields"])
    @pytest.mark.parametrize("raises", [True, False])
    async def test_failed_write_does_not_publish_memory(self, failure_step, raises):
        db = _mock_db()
        db.update_identity_status = AsyncMock(return_value=True)
        db.update_agent_fields = AsyncMock(return_value=True)
        failed = getattr(db, failure_step)
        failed.return_value = False
        if raises:
            failed.side_effect = RuntimeError("database unavailable")
        with patch("src.agent_storage.get_db", return_value=db), \
             patch("src.agent_metadata_persistence.mirror_status_to_dict") as mirror:
            from src.agent_storage import delete_agent
            if raises:
                with pytest.raises(RuntimeError, match="database unavailable"):
                    await delete_agent("agent-1")
            else:
                assert await delete_agent("agent-1") is False
            mirror.assert_not_called()
            if failure_step == "update_identity_status":
                db.update_agent_fields.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_memory_is_published_after_both_writes(self):
        db = _mock_db()
        with patch("src.agent_metadata_persistence.agent_metadata", {"agent-1": MagicMock(_registry_version=1)}), \
             patch("src.agent_storage.get_db", return_value=db), \
             patch("src.agent_metadata_persistence.mirror_status_to_dict") as mirror:
            async def write_fields(**kwargs):
                db.update_identity_status.assert_awaited_once()
                mirror.assert_not_called()
                return True
            db.update_identity_status = AsyncMock(return_value=True)
            db.update_agent_fields = AsyncMock(side_effect=write_fields)
            from src.agent_storage import delete_agent
            assert await delete_agent("agent-1") is True
            mirror.assert_called_once_with("agent-1", "deleted")

    @pytest.mark.asyncio
    async def test_sets_deleted_status(self):
        db = _mock_db()
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import delete_agent
            result = await delete_agent("agent-1")

        assert result is True
        db.update_identity_status.assert_awaited_once()
        call_kwargs = db.update_identity_status.call_args.kwargs
        assert call_kwargs.get("status") == "deleted"
        assert call_kwargs.get("disabled_at") is not None

    @pytest.mark.asyncio
    async def test_also_updates_agent_fields(self):
        db = _mock_db()
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import delete_agent
            await delete_agent("agent-1")

        db.update_agent_fields.assert_awaited_once()
        fields_call = db.update_agent_fields.call_args
        assert fields_call.kwargs.get("status") == "deleted"

    @pytest.mark.asyncio
    async def test_skips_update_agent_fields_when_missing(self):
        db = _mock_db()
        del db.update_agent_fields
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import delete_agent
            result = await delete_agent("agent-1")
            assert result is True


# ---------------------------------------------------------------------------
# list_agents
# ---------------------------------------------------------------------------

class TestListAgents:

    @pytest.mark.asyncio
    async def test_returns_empty_list_when_no_agents(self):
        db = _mock_db(list_identities=[])
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import list_agents
            result = await list_agents()
            assert result == []

    @pytest.mark.asyncio
    async def test_returns_active_agents(self):
        identities = [
            _make_identity("a1", identity_id=1, metadata={"tags": ["t1"]}),
            _make_identity("a2", identity_id=2, metadata={"tags": ["t2"]}),
        ]
        db = _mock_db(list_identities=identities, get_latest_agent_state=None)
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import list_agents
            result = await list_agents()

        assert len(result) == 2
        assert result[0].agent_id == "a1"
        assert result[1].agent_id == "a2"

    @pytest.mark.asyncio
    async def test_filters_archived_by_default(self):
        identities = [
            _make_identity("active-1", identity_id=1),
            _make_identity("archived-1", identity_id=2, status="archived"),
        ]
        db = _mock_db(list_identities=identities, get_latest_agent_state=None)
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import list_agents
            result = await list_agents()

        assert len(result) == 1
        assert result[0].agent_id == "active-1"

    @pytest.mark.asyncio
    async def test_includes_archived_when_requested(self):
        identities = [
            _make_identity("active-1", identity_id=1),
            _make_identity("archived-1", identity_id=2, status="archived"),
        ]
        db = _mock_db(list_identities=identities, get_latest_agent_state=None)
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import list_agents
            result = await list_agents(include_archived=True)

        assert len(result) == 2

    @pytest.mark.asyncio
    async def test_filters_deleted_by_default(self):
        identities = [
            _make_identity("active-1", identity_id=1),
            _make_identity("deleted-1", identity_id=2, status="deleted"),
        ]
        db = _mock_db(list_identities=identities, get_latest_agent_state=None)
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import list_agents
            result = await list_agents()

        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_includes_deleted_when_requested(self):
        identities = [
            _make_identity("active-1", identity_id=1),
            _make_identity("deleted-1", identity_id=2, status="deleted"),
        ]
        db = _mock_db(list_identities=identities, get_latest_agent_state=None)
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import list_agents
            result = await list_agents(include_deleted=True)

        assert len(result) == 2

    @pytest.mark.asyncio
    async def test_passes_status_limit_offset(self):
        db = _mock_db(list_identities=[])
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import list_agents
            await list_agents(status="paused", limit=50, offset=10)

        db.list_identities.assert_awaited_once_with(
            status="paused", limit=50, offset=10, participated_only=True
        )

    @pytest.mark.asyncio
    async def test_health_from_state(self):
        identity = _make_identity("a1", identity_id=1)
        state = _make_state(state_json={"health_status": "degraded"})
        db = _mock_db(list_identities=[identity], get_latest_agent_state=state)
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import list_agents
            result = await list_agents()

        assert result[0].health_status == "degraded"

    @pytest.mark.asyncio
    async def test_health_fallback_on_exception(self):
        identity = _make_identity("a1", identity_id=1, metadata={"health_status": "warning"})
        db = _mock_db(list_identities=[identity])
        db.get_latest_agent_state = AsyncMock(side_effect=Exception("bad column"))
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import list_agents
            result = await list_agents()

        assert result[0].health_status == "warning"

    @pytest.mark.asyncio
    async def test_label_merged_from_pool_query(self):
        identity = _make_identity("a1", identity_id=1, metadata={"tags": []})

        # Build a mock acquire() that returns a connection with label rows
        mock_row = {"id": "a1", "label": "My Agent"}
        mock_conn = AsyncMock()
        mock_conn.fetch = AsyncMock(return_value=[mock_row])
        mock_acquire = MagicMock(return_value=AsyncMock(
            __aenter__=AsyncMock(return_value=mock_conn),
            __aexit__=AsyncMock(return_value=False),
        ))

        db = _mock_db(list_identities=[identity], get_latest_agent_state=None, acquire=mock_acquire)
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import list_agents
            result = await list_agents()

        assert result[0].metadata.get("label") == "My Agent"

    @pytest.mark.asyncio
    async def test_label_fetch_failure_is_silent(self):
        """If the acquire() call for labels fails, agents still return."""
        identity = _make_identity("a1", identity_id=1)

        mock_acquire = MagicMock(side_effect=Exception("pool gone"))

        db = _mock_db(list_identities=[identity], get_latest_agent_state=None, acquire=mock_acquire)
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import list_agents
            result = await list_agents()

        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_acquire_returns_empty_labels_gracefully(self):
        """If acquire() returns no label rows, agents still load without labels."""
        identity = _make_identity("a1", identity_id=1)
        # Default mock_db already returns empty rows from acquire()
        db = _mock_db(list_identities=[identity], get_latest_agent_state=None)
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import list_agents
            result = await list_agents()

        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_no_state_lookup_for_zero_identity_id(self):
        """identity_id=0 should skip state lookup."""
        identity = _make_identity("a1", identity_id=0)
        db = _mock_db(list_identities=[identity], get_latest_agent_state=None)
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import list_agents
            result = await list_agents()

        assert result[0].health_status == "unknown"
        db.get_latest_agent_state.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_defaults_to_participated_only(self):
        """list_agents() defaults to participated_only=True at the DB layer."""
        db = _mock_db(list_identities=[])
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import list_agents
            await list_agents()
        _, kwargs = db.list_identities.await_args
        assert kwargs["participated_only"] is True

    @pytest.mark.asyncio
    async def test_include_unparticipated_disables_participated_filter(self):
        """include_unparticipated=True passes participated_only=False through."""
        db = _mock_db(list_identities=[])
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import list_agents
            await list_agents(include_unparticipated=True)
        _, kwargs = db.list_identities.await_args
        assert kwargs["participated_only"] is False


# ---------------------------------------------------------------------------
# record_agent_state
# ---------------------------------------------------------------------------

class TestRecordAgentState:

    @pytest.mark.asyncio
    async def test_records_state_successfully(self):
        identity = _make_identity(identity_id=42)
        db = _mock_db(get_identity=identity, record_agent_state=99)
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import record_agent_state
            state_id = await record_agent_state(
                "agent-1",
                E=0.7, I=0.8, S=0.15, V=-0.01,
                regime="EXPLORATION",
                coherence=0.5,
                health_status="healthy",
            )

        assert state_id == 99
        db.record_agent_state.assert_awaited_once()
        call_kwargs = db.record_agent_state.call_args.kwargs
        assert call_kwargs["identity_id"] == 42
        assert call_kwargs["entropy"] == 0.15
        assert call_kwargs["integrity"] == 0.8
        # Retired column is not written at all (migration 058) — a hardcoded
        # float here would land in the DB looking like a measurement.
        assert "stability_index" not in call_kwargs
        assert call_kwargs["void"] == -0.01
        assert call_kwargs["regime"] == "EXPLORATION"
        assert call_kwargs["coherence"] == 0.5
        assert call_kwargs["epistemic_class"] == "agent_report"
        assert call_kwargs["state_json"]["health_status"] == "healthy"
        assert call_kwargs["state_json"]["E"] == 0.7
        assert call_kwargs["state_json"]["epistemic_class"] == "agent_report"
        # No behavioral_eisv passed → key absent (backward compatible)
        assert "behavioral_eisv" not in call_kwargs["state_json"]
        # Same for sensor_eisv_source: absent unless explicitly supplied
        assert "sensor_eisv_source" not in call_kwargs["state_json"]
        assert "eisv_telemetry" not in call_kwargs["state_json"]
        # A regime that is already allowed is not flagged as coerced.
        assert "regime_raw" not in call_kwargs["state_json"]

    @pytest.mark.asyncio
    async def test_unknown_regime_coerced_but_raw_value_preserved(self):
        """An out-of-set regime must stay recoverable.

        As of migration 063 the sink is 'unknown', which has no other producer
        — so a stored 'unknown' is a coercion event by construction, unlike the
        old 'nominal' sink which collided with a legitimate bootstrap value.
        Coercion still happens (the CHECK constraint is why), but the original
        survives in state_json.
        """
        identity = _make_identity(identity_id=42)
        db = _mock_db(get_identity=identity, record_agent_state=1)
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import record_agent_state
            await record_agent_state(
                "agent-1",
                E=0.4, I=0.6, S=0.2, V=-0.1,
                regime="TOTALLY_UNKNOWN",
                coherence=0.3,
            )

        call_kwargs = db.record_agent_state.call_args.kwargs
        assert call_kwargs["regime"] == "unknown"
        assert call_kwargs["state_json"]["regime_raw"] == "TOTALLY_UNKNOWN"

    @pytest.mark.asyncio
    async def test_transition_passes_through_uncoerced(self):
        """TRANSITION is a real basin the detector emits (monitor_regime.py:
        "S falling while I rising", i.e. recovering). Pre-063 it was silently
        collapsed into 'nominal' on every check-in — the single largest source
        of manufactured regime flips (31% of all transitions). It must now
        store as itself, with no regime_raw marker.
        """
        identity = _make_identity(identity_id=42)
        db = _mock_db(get_identity=identity, record_agent_state=1)
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import record_agent_state
            await record_agent_state(
                "agent-1",
                E=0.4, I=0.6, S=0.2, V=-0.1,
                regime="TRANSITION",
                coherence=0.3,
            )

        call_kwargs = db.record_agent_state.call_args.kwargs
        assert call_kwargs["regime"] == "TRANSITION"
        assert "regime_raw" not in call_kwargs["state_json"]

    @pytest.mark.asyncio
    async def test_genuine_nominal_is_not_marked_coerced(self):
        """'nominal' passed in explicitly is a real value, not a fallback.

        Without this distinction, every coerced row and every genuine 'nominal'
        row look identical after the fact.
        """
        identity = _make_identity(identity_id=42)
        db = _mock_db(get_identity=identity, record_agent_state=1)
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import record_agent_state
            await record_agent_state(
                "agent-1",
                E=0.4, I=0.6, S=0.2, V=-0.1,
                regime="nominal",
                coherence=0.3,
            )

        call_kwargs = db.record_agent_state.call_args.kwargs
        assert call_kwargs["regime"] == "nominal"
        assert "regime_raw" not in call_kwargs["state_json"]

    @pytest.mark.asyncio
    async def test_coercion_is_logged(self):
        """The coercion was previously silent — no log, no error, value gone."""
        identity = _make_identity(identity_id=42)
        db = _mock_db(get_identity=identity, record_agent_state=1)
        import src.agent_storage as storage
        storage._WARNED_REGIMES.discard("drifting")
        with patch("src.agent_storage.get_db", return_value=db), \
             patch("src.agent_storage.logger") as mock_logger:
            await storage.record_agent_state(
                "agent-1",
                E=0.4, I=0.6, S=0.2, V=-0.1,
                regime="drifting",
                coherence=0.3,
            )

        mock_logger.warning.assert_called_once()
        assert "drifting" in str(mock_logger.warning.call_args)

    @pytest.mark.asyncio
    async def test_repeat_coercion_logs_once_per_value(self):
        """A caller emitting the same out-of-set value on every check-in must
        not flood the log — a muted log defeats the purpose of making the
        coercion visible. Warn once per distinct value; keep coercing and
        preserving every time. (Pre-063 the flood case was TRANSITION itself;
        that now passes through, but the lowercase CIRS/phase vocabularies
        still coerce.)
        """
        identity = _make_identity(identity_id=42)
        db = _mock_db(get_identity=identity, record_agent_state=1)
        import src.agent_storage as storage
        storage._WARNED_REGIMES.discard("transition")
        with patch("src.agent_storage.get_db", return_value=db), \
             patch("src.agent_storage.logger") as mock_logger:
            for _ in range(5):
                await storage.record_agent_state(
                    "agent-1",
                    E=0.4, I=0.6, S=0.2, V=-0.1,
                    regime="transition",
                    coherence=0.3,
                )

        # Logged once...
        mock_logger.warning.assert_called_once()
        # ...but every single row still coerces and still preserves the raw value.
        assert db.record_agent_state.await_count == 5
        for call in db.record_agent_state.call_args_list:
            assert call.kwargs["regime"] == "unknown"
            assert call.kwargs["state_json"]["regime_raw"] == "transition"

    @pytest.mark.asyncio
    async def test_persists_behavioral_eisv_into_state_json(self):
        """behavioral_eisv, when supplied, lands in state_json so a DB-hydrate
        restart can restore baseline maturity (2026-06-03 fleet starvation fix)."""
        identity = _make_identity(identity_id=42)
        db = _mock_db(get_identity=identity, record_agent_state=1)
        beh = {"updates": 30, "warmup": {"is_baselined": True}, "E": 0.31}
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import record_agent_state
            await record_agent_state(
                "agent-1",
                E=0.31, I=0.81, S=0.24, V=-0.45,
                regime="CONVERGENCE", coherence=0.29,
                behavioral_eisv=beh,
            )
        call_kwargs = db.record_agent_state.call_args.kwargs
        assert call_kwargs["state_json"]["behavioral_eisv"] == beh

    @pytest.mark.asyncio
    @pytest.mark.parametrize("source", ["physical", "behavioral"])
    async def test_persists_sensor_eisv_source_into_state_json(self, source):
        """Which instrument produced the row must be recoverable from stored data.

        phases.py gates the behavioral sensor on the absence of a caller-published
        sensor_data["eisv"], so a row is one instrument or the other -- but the tag
        lived only in the in-request ctx and was never written. Downstream analysis
        therefore could not tell a mixed-instrument cohort from a single-instrument
        one, which is exactly what made the 2026-07 individuality cohort
        uninterpretable (Pi-sensor and behavioral agents differed by 0.40 in mean E
        against 0.028 within-block spread, with nothing in the row to say so).
        """
        identity = _make_identity(identity_id=42)
        db = _mock_db(get_identity=identity, record_agent_state=1)
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import record_agent_state
            await record_agent_state(
                "agent-1",
                E=0.34, I=0.78, S=0.25, V=-0.4,
                regime="CONVERGENCE", coherence=0.5,
                sensor_eisv_source=source,
            )
        call_kwargs = db.record_agent_state.call_args.kwargs
        assert call_kwargs["state_json"]["sensor_eisv_source"] == source

    @pytest.mark.asyncio
    async def test_persists_versioned_eisv_telemetry_into_state_json(self):
        identity = _make_identity(identity_id=42)
        db = _mock_db(get_identity=identity, record_agent_state=1)
        envelope = {
            "schema": "eisv.telemetry.v1",
            "measurement_id": "measurement-1",
            "measurement": {"primary": {"source": "behavioral"}},
            "policy_evaluation": {"action": "proceed"},
            "enforcement": {"requested": False, "applied": False},
        }
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import record_agent_state
            await record_agent_state(
                "agent-1",
                E=0.7, I=0.8, S=0.15, V=-0.01,
                regime="EXPLORATION", coherence=0.5,
                eisv_telemetry=envelope,
            )

        state_json = db.record_agent_state.call_args.kwargs["state_json"]
        assert state_json["eisv_telemetry"] == envelope

    @pytest.mark.asyncio
    async def test_sensor_eisv_source_does_not_disturb_eisv_values(self):
        """Provenance only: tagging must not perturb any recorded quantity."""
        identity = _make_identity(identity_id=42)
        db = _mock_db(get_identity=identity, record_agent_state=1)
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import record_agent_state
            await record_agent_state(
                "agent-1",
                E=0.7, I=0.8, S=0.15, V=-0.01,
                regime="EXPLORATION", coherence=0.5,
                health_status="healthy",
            )
            base = dict(db.record_agent_state.call_args.kwargs)
            db.record_agent_state.reset_mock()
            await record_agent_state(
                "agent-1",
                E=0.7, I=0.8, S=0.15, V=-0.01,
                regime="EXPLORATION", coherence=0.5,
                health_status="healthy",
                sensor_eisv_source="behavioral",
            )
            tagged = dict(db.record_agent_state.call_args.kwargs)

        for field in ("entropy", "integrity", "void",
                      "regime", "coherence", "risk_score", "epistemic_class"):
            assert base[field] == tagged[field], f"{field} perturbed by tagging"
        base_sj = dict(base["state_json"])
        tagged_sj = dict(tagged["state_json"])
        assert tagged_sj.pop("sensor_eisv_source") == "behavioral"
        assert base_sj == tagged_sj

    @pytest.mark.asyncio
    async def test_raises_when_agent_not_found(self):
        db = _mock_db(get_identity=None)
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import record_agent_state
            with pytest.raises(ValueError, match="not found"):
                await record_agent_state(
                    "nonexistent",
                    E=0.5, I=0.5, S=0.5, V=0.0,
                    regime="nominal", coherence=1.0,
                )

    @pytest.mark.asyncio
    async def test_unknown_regime_maps_to_unknown_sink(self):
        """Sink moved from 'nominal' to 'unknown' in migration 063 — 'nominal'
        collided with the legitimate bootstrap value, which is what made
        coerced rows unrecognizable for the entire pre-063 history."""
        identity = _make_identity()
        db = _mock_db(get_identity=identity, record_agent_state=1)
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import record_agent_state
            await record_agent_state(
                "agent-1",
                E=0.5, I=0.5, S=0.5, V=0.0,
                regime="TOTALLY_UNKNOWN",
                coherence=1.0,
            )

        call_kwargs = db.record_agent_state.call_args.kwargs
        assert call_kwargs["regime"] == "unknown"

    @pytest.mark.asyncio
    async def test_allowed_regimes_pass_through(self):
        """All allowed regime values should pass through unchanged."""
        allowed = [
            "nominal", "warning", "critical", "recovery",
            "EXPLORATION", "CONVERGENCE", "DIVERGENCE", "STABLE",
            "TRANSITION", "unknown",
        ]
        identity = _make_identity()
        for regime in allowed:
            db = _mock_db(get_identity=identity, record_agent_state=1)
            with patch("src.agent_storage.get_db", return_value=db):
                from src.agent_storage import record_agent_state
                await record_agent_state(
                    "agent-1",
                    E=0.5, I=0.5, S=0.5, V=0.0,
                    regime=regime, coherence=1.0,
                )
            call_kwargs = db.record_agent_state.call_args.kwargs
            assert call_kwargs["regime"] == regime, f"Regime {regime} should pass through"

    @pytest.mark.asyncio
    async def test_optional_fields_in_state_json(self):
        identity = _make_identity()
        db = _mock_db(get_identity=identity, record_agent_state=1)
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import record_agent_state
            await record_agent_state(
                "agent-1",
                E=0.5, I=0.5, S=0.5, V=0.0,
                regime="nominal", coherence=1.0,
                risk_score=0.3, phi=0.42, verdict="safe",
            )

        state_json = db.record_agent_state.call_args.kwargs["state_json"]
        assert state_json["risk_score"] == 0.3
        assert state_json["risk_score_source"] == "resolved"
        assert state_json["phi"] == 0.42
        assert state_json["verdict"] == "safe"

    @pytest.mark.asyncio
    async def test_epistemic_class_persisted_to_column_and_state_json(self):
        identity = _make_identity()
        db = _mock_db(get_identity=identity, record_agent_state=1)
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import record_agent_state
            await record_agent_state(
                "agent-1",
                E=0.5, I=0.5, S=0.5, V=0.0,
                regime="nominal", coherence=1.0,
                epistemic_class="substrate_interpretation",
            )

        call_kwargs = db.record_agent_state.call_args.kwargs
        assert call_kwargs["epistemic_class"] == "substrate_interpretation"
        assert call_kwargs["state_json"]["epistemic_class"] == "substrate_interpretation"

    @pytest.mark.asyncio
    async def test_provenance_context_in_state_json(self):
        identity = _make_identity()
        db = _mock_db(get_identity=identity, record_agent_state=1)
        context = {
            "schema": "s22.write_context.v1",
            "harness_type": "codex-cli",
            "comparison_key": "h5-bounded-task",
        }
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import record_agent_state
            await record_agent_state(
                "agent-1",
                E=0.5, I=0.5, S=0.5, V=0.0,
                regime="nominal", coherence=1.0,
                provenance_context=context,
            )

        state_json = db.record_agent_state.call_args.kwargs["state_json"]
        assert state_json["provenance_context"] == context

    @pytest.mark.asyncio
    async def test_optional_fields_omitted_when_none(self):
        identity = _make_identity()
        db = _mock_db(get_identity=identity, record_agent_state=1)
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import record_agent_state
            await record_agent_state(
                "agent-1",
                E=0.5, I=0.5, S=0.5, V=0.0,
                regime="nominal", coherence=1.0,
            )

        state_json = db.record_agent_state.call_args.kwargs["state_json"]
        assert "risk_score" not in state_json
        assert "risk_score_source" not in state_json
        assert "phi" not in state_json
        assert "verdict" not in state_json

    @pytest.mark.asyncio
    async def test_stability_index_never_written(self):
        """The retired stability_index column is never written.

        Regression guard for migration 058. The column was retired in
        20684dd1 but the writer kept sending a hardcoded 0.0, so every row
        since April carried a float that reads as a measurement and was
        never one — `SELECT avg(stability_index)` answered 0.0 with sd 0.0
        instead of admitting it had no data. Omitting the column lets it
        land as NULL. Reintroducing any value here, including 0.0,
        re-creates the defect.
        """
        identity = _make_identity()
        db = _mock_db(get_identity=identity, record_agent_state=1)
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import record_agent_state
            await record_agent_state(
                "agent-1",
                E=0.5, I=0.5, S=0.0, V=0.0,
                regime="nominal", coherence=1.0,
            )

        assert "stability_index" not in db.record_agent_state.call_args.kwargs


# ---------------------------------------------------------------------------
# get_agent_state_history
# ---------------------------------------------------------------------------

class TestGetAgentStateHistory:

    @pytest.mark.asyncio
    async def test_returns_empty_when_no_agent(self):
        db = _mock_db(get_identity=None)
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import get_agent_state_history
            result = await get_agent_state_history("nonexistent")
            assert result == []

    @pytest.mark.asyncio
    async def test_returns_history(self):
        identity = _make_identity(identity_id=42)
        states = [_make_state(state_id=i) for i in range(3)]
        db = _mock_db(get_identity=identity, get_agent_state_history=states)
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import get_agent_state_history
            result = await get_agent_state_history("agent-1", limit=50)

        assert len(result) == 3
        db.get_agent_state_history.assert_awaited_once_with(42, limit=50)

    @pytest.mark.asyncio
    async def test_default_limit_is_100(self):
        identity = _make_identity(identity_id=42)
        db = _mock_db(get_identity=identity, get_agent_state_history=[])
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import get_agent_state_history
            await get_agent_state_history("agent-1")

        db.get_agent_state_history.assert_awaited_once_with(42, limit=100)


# ---------------------------------------------------------------------------
# get_latest_agent_state
# ---------------------------------------------------------------------------

class TestGetLatestAgentState:

    @pytest.mark.asyncio
    async def test_returns_none_when_no_agent(self):
        db = _mock_db(get_identity=None)
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import get_latest_agent_state
            result = await get_latest_agent_state("nonexistent")
            assert result is None

    @pytest.mark.asyncio
    async def test_returns_latest_state(self):
        identity = _make_identity(identity_id=42)
        state = _make_state(state_id=999)
        db = _mock_db(get_identity=identity, get_latest_agent_state=state)
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import get_latest_agent_state
            result = await get_latest_agent_state("agent-1")

        assert result is not None
        assert result.state_id == 999
        db.get_latest_agent_state.assert_awaited_once_with(42)

    @pytest.mark.asyncio
    async def test_returns_none_when_no_state(self):
        identity = _make_identity(identity_id=42)
        db = _mock_db(get_identity=identity, get_latest_agent_state=None)
        with patch("src.agent_storage.get_db", return_value=db):
            from src.agent_storage import get_latest_agent_state
            result = await get_latest_agent_state("agent-1")
            assert result is None


# ---------------------------------------------------------------------------
# AgentRecord dataclass
# ---------------------------------------------------------------------------

class TestAgentRecord:

    def test_defaults(self):
        from src.agent_storage import AgentRecord
        rec = AgentRecord(agent_id="x", api_key="k", api_key_hash="h")
        assert rec.status == "active"
        assert rec.tags == []
        assert rec.notes is None
        assert rec.purpose is None
        assert rec.parent_agent_id is None
        assert rec.spawn_reason is None
        assert rec.health_status == "unknown"
        assert rec.identity_id is None
        assert rec.metadata == {}
        assert rec.created_at is None
        assert rec.updated_at is None

    def test_full_construction(self):
        from src.agent_storage import AgentRecord
        now = datetime.now(timezone.utc)
        rec = AgentRecord(
            agent_id="a",
            api_key="k",
            api_key_hash="h",
            status="paused",
            created_at=now,
            updated_at=now,
            tags=["x"],
            notes="n",
            purpose="p",
            parent_agent_id="parent",
            spawn_reason="fork",
            health_status="healthy",
            identity_id=7,
            metadata={"extra": True},
        )
        assert rec.agent_id == "a"
        assert rec.status == "paused"
        assert rec.identity_id == 7
        assert rec.metadata == {"extra": True}


@pytest.mark.asyncio
async def test_registry_loaders_accept_later_commit_with_earlier_timestamp(monkeypatch):
    """The first transaction starts before the cached write but commits after it."""
    from contextlib import asynccontextmanager
    from src import agent_metadata_persistence as p, agent_storage
    from tests.test_migration_093_registry_commit_versions import _cleanup, _live_db, _new_agent

    async with _live_db() as connect:
        a, b = await connect(), await connect()

        class Registry(IdentityMixin):
            @asynccontextmanager
            async def acquire(self):
                yield b

        db = Registry()
        db.get_latest_agent_state = AsyncMock(return_value=None)
        db.get_agent_label = AsyncMock(return_value=None)
        monkeypatch.setattr(agent_storage, "get_db", lambda: db)
        monkeypatch.setattr("src.db.get_db", lambda: db)
        cache = {}
        monkeypatch.setattr(p, "agent_metadata", cache)
        key = await _new_agent(a)
        first = a.transaction()
        try:
            await first.start()
            await a.fetchval("SELECT now()")
            async with b.transaction():
                await b.execute("UPDATE core.identities SET status='waiting_input' WHERE agent_id=$1", key)
            before = await db.get_identity(key)
            cache[key] = await p.load_agent_metadata_from_postgres(key)
            await a.execute("UPDATE core.identities SET status='paused' WHERE agent_id=$1", key)
            await first.commit()
            after = await db.get_identity(key)
            assert after.updated_at < before.updated_at
            latest = await p.load_agent_metadata_from_postgres(key)
            page = await agent_storage.list_agents(status="paused", include_unparticipated=True)
            bulk = p._metadata_from_agent_record(next(row for row in page if row.agent_id == key), "now")
            assert latest.status == bulk.status == "paused"
            assert latest._registry_version == bulk._registry_version == cache[key]._registry_version + 1
            assert not await p._refresh_changed_rows(p._Refresh(), {key: bulk})
        finally:
            await _cleanup(a, key, first)


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["archive", "update", "same_stamp"])
async def test_reactivation_does_not_lift_a_mirrored_rearchive(monkeypatch, method):
    from src import agent_metadata_persistence as p, agent_storage
    from src.agent_metadata_model import AgentMetadata

    db = _mock_db()
    monkeypatch.setattr(agent_storage, "get_db", lambda: db)
    old = "2025-01-01T00:00:00+00:00"
    live = AgentMetadata(agent_id="agent", api_key="k", status="archived", created_at=old, last_update=old, archived_at=old)
    live._registry_version = 1
    monkeypatch.setattr(p, "agent_metadata", {"agent": live})
    observed = p.cached_lifecycle(live)
    if method == "update":
        await agent_storage.update_agent("agent", status="archived")
        stamp = db.update_identity_status.await_args.args[2]
    else:
        await agent_storage.archive_agent("agent", archived_at=old if method == "same_stamp" else None)
        stamp = db.archive_agent.await_args.args[1]
    assert live.archived_at == stamp.isoformat()
    read = AsyncMock(return_value=live)
    monkeypatch.setattr(p, "load_agent_metadata_from_postgres", read)
    assert not await p.publish_reactivation("agent", observed)
    read.assert_awaited_once_with("agent")
    assert live.status == "archived"


@pytest.mark.asyncio
async def test_sweep_archive_restores_durable_pause_and_allows_recovery(monkeypatch):
    from contextlib import asynccontextmanager
    from src import agent_metadata_persistence as p, agent_storage
    from src.db.mixins.agent import AgentMixin
    from src.mcp_handlers.lifecycle.helpers import _archive_one_agent
    from tests.test_migration_093_registry_commit_versions import _cleanup, _live_db, _new_agent

    async with _live_db() as connect:
        conn = await connect()

        class Registry(IdentityMixin, AgentMixin):
            @asynccontextmanager
            async def acquire(self):
                yield conn

        db = Registry()
        db.get_latest_agent_state = AsyncMock(return_value=None)
        monkeypatch.setattr(agent_storage, "get_db", lambda: db)
        monkeypatch.setattr("src.db.get_db", lambda: db)
        monkeypatch.setattr(p, "agent_metadata", {})
        monkeypatch.setattr(p._model, "_emit_lifecycle_event", MagicMock())
        key = await _new_agent(conn)
        token = datetime.now(timezone.utc).isoformat()
        event = {"event": "paused", "timestamp": token, "reason": "circuit breaker"}
        try:
            assert (await db.pause_agent_with_token(key, pause_token=token, lifecycle_event=event))["applied"]
            meta = p.agent_metadata[key] = await p.load_agent_metadata_from_postgres(key)
            assert await _archive_one_agent(key, meta, "Inactive for 72 hours")
            assert (await db.get_identity(key)).status == "archived"
            restored_status = await db.reactivate_archived_agent(key)
            assert restored_status == "paused"
            from src.services.identity_payloads import build_onboard_response_data
            from tests.test_identity_payloads import _onboard_kwargs

            payload = build_onboard_response_data(**_onboard_kwargs(
                agent_uuid=key, is_new=False, was_archived=True, restored_status=restored_status,
            ))
            assert payload["auto_resumed"] is False
            assert "still paused" in payload["welcome"]
            assert "self_recovery" in payload["welcome_message"]
            # A second caller observed the same archive before the first
            # committed. Its locked read must succeed without another write.
            version = "SELECT version FROM core.registry_versions WHERE agent_id = $1"
            restored = await conn.fetchval(version, key)
            assert await db.reactivate_archived_agent(key) == "paused"
            assert await conn.fetchval(version, key) == restored
            row = await conn.fetchrow(
                """SELECT a.status, i.status, a.archived_at, i.disabled_at, i.metadata->>'paused_at'
                     FROM core.agents a JOIN core.identities i ON i.agent_id = a.id WHERE a.id=$1""", key,
            )
            assert tuple(row) == ("paused", "paused", None, None, token)
            assert (await db.get_identity(key)).metadata["lifecycle_events"] == [event]
            assert await db.transition_response_state(
                key, transition="resume_paused", expected_pause_token=token,
                lifecycle_event={"event": "quick_resumed", "timestamp": datetime.now(timezone.utc).isoformat()},
            ) == "paused"
            assert (await db.get_identity(key)).status == "active"
            # A later racing resume sees the winner's completed response.
            assert await db.transition_response_state(
                key, transition="complete",
                lifecycle_event={"event": "response_completed", "timestamp": datetime.now(timezone.utc).isoformat()},
            ) == "active"
            completed = await conn.fetchval(version, key)
            assert await db.reactivate_archived_agent(key) == "waiting_input"
            assert await conn.fetchval(version, key) == completed
        finally:
            await _cleanup(conn, key)


@pytest.mark.asyncio
async def test_archive_refused_keeps_live_agent_and_monitor(monkeypatch):
    from src import agent_metadata_persistence as p, agent_storage
    from src.mcp_handlers.lifecycle.helpers import _archive_one_agent

    db = _mock_db()
    db.archive_agent.return_value = False
    meta = MagicMock(_registry_version=1, status="active")
    monitors = {"agent": object()}
    monkeypatch.setattr(agent_storage, "get_db", lambda: db)
    monkeypatch.setattr(p, "agent_metadata", {"agent": meta})
    with p._track_read() as read:
        assert not await _archive_one_agent("agent", meta, "inactive", monitors=monitors)
    assert not read.generations
    assert meta.status == "active" and "agent" in monitors
    db.update_agent_fields.assert_not_awaited()
    meta.add_lifecycle_event.assert_not_called()


@pytest.mark.asyncio
async def test_archive_rolls_back_both_rows_on_second_write_failure(monkeypatch):
    from contextlib import asynccontextmanager
    from src import agent_storage
    from src.db.mixins.agent import AgentMixin
    from tests.test_migration_093_registry_commit_versions import _live_db, _new_agent

    async with _live_db() as connect:
        conn = await connect()
        outer = conn.transaction()
        await outer.start()
        try:
            key = await _new_agent(conn)
            query = """SELECT a.status, i.status, a.archived_at, i.disabled_at
                         FROM core.agents a JOIN core.identities i ON i.agent_id = a.id
                        WHERE a.id = $1"""
            before = tuple(await conn.fetchrow(query, key))
            writes = []

            async def execute(sql, *args):
                writes.append(sql)
                if len(writes) == 2:
                    raise RuntimeError("second write failed")
                return await conn.execute(sql, *args)

            class Registry(IdentityMixin, AgentMixin):
                @asynccontextmanager
                async def acquire(self):
                    yield MagicMock(wraps=conn, execute=execute)

            monkeypatch.setattr(agent_storage, "get_db", lambda: Registry())
            try:
                archived = await agent_storage.archive_agent(key)
            except RuntimeError as exc:
                assert str(exc) == "second write failed"
            else:
                assert not archived
            assert len(writes) == 2
            assert tuple(await conn.fetchrow(query, key)) == before
        finally:
            await outer.rollback()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation,failed", [
    ("update", "update_agent_fields"),
    ("update", "update_identity_metadata"),
    ("update", "update_identity_status"),
    ("delete", "update_agent_fields"),
    ("create", "upsert_agent"),
    ("create", "upsert_identity"),
])
@pytest.mark.parametrize("raises", [False, True])
async def test_partial_registry_write_evicts_both_caches(monkeypatch, operation, failed, raises):
    from src import agent_metadata_persistence as p, agent_storage

    db = _mock_db()
    redis = AsyncMock()
    live = MagicMock(_registry_version=1, status="active")
    cache = {"agent": live}
    monkeypatch.setattr(agent_storage, "get_db", lambda: db)
    monkeypatch.setattr(p, "agent_metadata", cache)
    monkeypatch.setattr("src.cache.get_metadata_cache", lambda: redis)
    if raises:
        getattr(db, failed).side_effect = RuntimeError("write failed")
    else:
        getattr(db, failed).return_value = False
    if operation == "delete":
        call = agent_storage.delete_agent("agent")
    elif operation == "create":
        call = agent_storage.create_agent("agent", "test-key")
    else:
        call = agent_storage.update_agent("agent", status="archived")
    if raises or operation == "create":
        with pytest.raises(RuntimeError):
            await call
    else:
        assert not await call
    if failed == "upsert_agent":
        db.upsert_identity.assert_not_awaited()
    if (operation, failed) in {("update", "update_agent_fields"), ("create", "upsert_agent")}:
        assert cache["agent"] is live
        redis.invalidate.assert_not_awaited()
    else:
        assert "agent" not in cache
        redis.invalidate.assert_awaited_once_with("agent")
    assert not any(read.agent_id == "agent" for read in p._refresh_changes.values())
