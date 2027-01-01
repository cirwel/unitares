"""
Comprehensive tests for src/mcp_handlers/identity_v2.py.

Covers the full identity resolution pipeline:
- resolve_session_identity() 3-tier: Redis -> PostgreSQL -> Create new
- derive_session_key() unified async + _derive_session_key() deprecated sync wrapper
- _validate_session_key() / sanitization within resolve_session_identity
- persist_identity via ensure_agent_persisted()
- get_agent_label / _get_agent_label
- _agent_exists_in_postgres
- _find_agent_by_label
- _get_agent_id_from_metadata
- _generate_agent_id (pure function)
- _normalize_model_type (pure function)
- set_agent_label
- _cache_session
- _extract_base_fingerprint
- ua_hash_from_header
- lookup_onboard_pin / set_onboard_pin
- handle_identity_v2 (tool handler)
- ensure_agent_persisted (lazy creation)

All external I/O (Redis, PostgreSQL, MCP server) is mocked.
"""

import pytest
import json
import sys
import os
import uuid
import re
from pathlib import Path
from unittest.mock import patch, MagicMock, AsyncMock, PropertyMock
from types import SimpleNamespace
from datetime import datetime, timedelta, timezone

project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

from tests.helpers import parse_result


# ============================================================================
# Shared Fixtures
# ============================================================================

@pytest.fixture
def mock_db():
    """Mock PostgreSQL database with all methods used by identity_v2."""
    db = AsyncMock()
    db.init = AsyncMock()
    db.get_session = AsyncMock(return_value=None)
    db.get_identity = AsyncMock(return_value=None)
    db.get_agent = AsyncMock(return_value=None)
    db.get_agent_label = AsyncMock(return_value=None)
    db.upsert_agent = AsyncMock()
    db.upsert_identity = AsyncMock()
    db.create_session = AsyncMock()
    db.update_session_activity = AsyncMock()
    db.find_agent_by_label = AsyncMock(return_value=None)
    db.update_agent_fields = AsyncMock(return_value=True)
    db.get_agent_thread_info = AsyncMock(return_value=None)
    db.create_or_get_thread = AsyncMock(return_value={"thread_id": "t-test", "created": True})
    db.claim_thread_position = AsyncMock(return_value=1)
    db.get_thread_nodes = AsyncMock(return_value=[])
    db.get_active_sessions_for_identity = AsyncMock(return_value=[])
    db.get_last_inactive_session = AsyncMock(return_value=None)
    db.get_latest_agent_state = AsyncMock(return_value=None)
    db.get_agent_state_history = AsyncMock(return_value=[])
    db.kg_query = AsyncMock(return_value=[])
    return db


@pytest.fixture
def mock_redis():
    """Mock Redis session cache (SessionCache interface)."""
    cache = AsyncMock()
    cache.get = AsyncMock(return_value=None)
    cache.bind = AsyncMock()
    return cache


@pytest.fixture
def mock_raw_redis():
    """Mock raw Redis client for setex/expire/get operations."""
    r = AsyncMock()
    r.setex = AsyncMock()
    r.expire = AsyncMock()
    r.get = AsyncMock(return_value=None)
    return r


@pytest.fixture
def patch_all_deps(mock_db, mock_redis, mock_raw_redis):
    """
    Patch all identity_v2 external dependencies: Redis, PostgreSQL, raw Redis.

    This fixture resets the module-level _redis_cache so _get_redis() re-initializes,
    and patches get_db, get_session_cache, and raw get_redis.
    """
    async def _get_raw():
        return mock_raw_redis

    with patch("src.mcp_handlers.identity.persistence._redis_cache", None), \
         patch("src.cache.get_session_cache", return_value=mock_redis), \
         patch("src.mcp_handlers.identity.resolution.get_db", return_value=mock_db), \
         patch("src.mcp_handlers.identity.persistence.get_db", return_value=mock_db), \
         patch("src.mcp_handlers.identity.handlers.get_db", return_value=mock_db), \
         patch("src.cache.redis_client.get_redis", new=_get_raw):
        yield


@pytest.fixture
def patch_no_redis(mock_db):
    """Patch dependencies with Redis unavailable (cache returns None)."""
    with patch("src.mcp_handlers.identity.persistence._redis_cache", False), \
         patch("src.mcp_handlers.identity.resolution.get_db", return_value=mock_db), \
         patch("src.mcp_handlers.identity.persistence.get_db", return_value=mock_db), \
         patch("src.mcp_handlers.identity.handlers.get_db", return_value=mock_db):
        yield


@pytest.fixture
def patch_mcp_server():
    """Patch get_mcp_server to return a mock with agent_metadata dict."""
    mock_server = MagicMock()
    mock_server.agent_metadata = {}
    with patch("src.mcp_handlers.shared.get_mcp_server", return_value=mock_server):
        yield mock_server


# ============================================================================
# _generate_agent_id (pure function - no I/O)
# ============================================================================

class TestEnsureAgentPersisted:

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", ["active", "paused", "archived", "deleted", "unknown", None, "missing"])
    async def test_fresh_persistence_registers_only_verified_active_identity(self, monkeypatch, status):
        from src import agent_metadata_persistence as metadata
        from src.mcp_handlers.identity import persistence

        registry = {}
        monkeypatch.setattr(metadata, "agent_metadata", registry)
        monkeypatch.setattr(persistence, "mcp_server", SimpleNamespace(agent_metadata=registry))
        monkeypatch.setattr(persistence, "_get_redis", lambda: None)
        db = AsyncMock()
        db.get_agent.return_value = None
        db.get_identity.side_effect = [
            None,
            None if status == "missing" else SimpleNamespace(identity_id=123, status=status, metadata={}),
        ]
        monkeypatch.setattr(persistence, "get_db", lambda: db)

        await persistence.ensure_agent_persisted(
            "fresh-uuid", "fresh-session", parent_agent_id="parent",
            spawn_reason="subagent", thread_id="thread", thread_position=2,
        )

        if status == "active":
            assert registry["fresh-uuid"].status == "active"
            assert registry["fresh-uuid"].parent_agent_id == "parent"
            assert registry["fresh-uuid"].thread_id == "thread"
            assert registry["fresh-uuid"].node_index == 2
            assert registry["fresh-uuid"].total_updates == 0
        else:
            assert registry == {}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", ["active", "paused", "archived", "deleted"])
    @pytest.mark.parametrize("agent_exists,identity_exists", [(True, True), (True, False), (False, True)])
    async def test_existing_durable_rows_do_not_seed_runtime_registry(self, monkeypatch, agent_exists, identity_exists, status):
        from src import agent_metadata_persistence as metadata
        from src.mcp_handlers.identity import persistence

        registry = {}
        monkeypatch.setattr(metadata, "agent_metadata", registry)
        monkeypatch.setattr(persistence, "mcp_server", SimpleNamespace(agent_metadata=registry))
        monkeypatch.setattr(persistence, "_get_redis", lambda: None)
        db = AsyncMock()
        identity = SimpleNamespace(identity_id=123, status=status, metadata={})
        db.get_agent.return_value = {"id": "existing-uuid", "status": status} if agent_exists else None
        db.get_identity.side_effect = [identity if identity_exists else None, identity]
        monkeypatch.setattr(persistence, "get_db", lambda: db)

        await persistence.ensure_agent_persisted("existing-uuid", "existing-session")

        assert registry == {}

    @pytest.mark.asyncio
    async def test_failed_identity_write_does_not_register_agent(self, monkeypatch):
        from src import agent_metadata_persistence as metadata
        from src.mcp_handlers.identity import persistence

        registry = {}
        monkeypatch.setattr(metadata, "agent_metadata", registry)
        monkeypatch.setattr(persistence, "mcp_server", SimpleNamespace(agent_metadata=registry))
        monkeypatch.setattr(persistence, "_get_redis", lambda: None)
        db = AsyncMock()
        db.get_agent.return_value = None
        db.get_identity.return_value = None
        db.upsert_identity.side_effect = RuntimeError("write failed")
        monkeypatch.setattr(persistence, "get_db", lambda: db)

        assert await persistence.ensure_agent_persisted("failed-uuid", "session") is False
        assert registry == {}

    @pytest.mark.asyncio
    async def test_fresh_registration_preserves_concurrent_lifecycle_entry(self, monkeypatch):
        from src import agent_metadata_persistence as metadata
        from src.agent_metadata_model import AgentMetadata
        from src.mcp_handlers.identity import persistence

        registry = {}
        monkeypatch.setattr(metadata, "agent_metadata", registry)
        monkeypatch.setattr(persistence, "mcp_server", SimpleNamespace(agent_metadata=registry))
        monkeypatch.setattr(persistence, "_get_redis", lambda: None)
        db = AsyncMock()
        db.get_agent.return_value = None
        paused = AgentMetadata(
            agent_id="fresh-uuid", status="paused", created_at="2026-01-01",
            last_update="2026-01-01", paused_at="2026-01-01",
            total_updates=4, dialectic_conditions=["review required"],
        )
        reads = 0

        async def read_identity(_agent_id):
            nonlocal reads
            reads += 1
            if reads == 1:
                return None
            registry["fresh-uuid"] = paused
            return SimpleNamespace(identity_id=123, status="active", metadata={})

        db.get_identity.side_effect = read_identity
        monkeypatch.setattr(persistence, "get_db", lambda: db)

        await persistence.ensure_agent_persisted("fresh-uuid", "session")

        assert registry["fresh-uuid"] is paused
        assert paused.status == "paused"
        assert paused.total_updates == 4
        assert paused.dialectic_conditions == ["review required"]

    @pytest.mark.asyncio
    async def test_persists_new_agent(self):
        """When agent doesn't exist in PG, persists and returns True."""
        from src.mcp_handlers.identity.handlers import ensure_agent_persisted

        mock_db = AsyncMock()
        mock_db.init = AsyncMock()
        mock_db.get_agent.return_value = None
        # First call: not persisted. After upsert: return identity for session creation.
        mock_db.get_identity.side_effect = [
            None,  # First check: not persisted
            SimpleNamespace(identity_id="new-ident", metadata={}),  # After upsert: for session creation
        ]
        mock_db.upsert_agent = AsyncMock()
        mock_db.upsert_identity = AsyncMock()
        mock_db.create_session = AsyncMock()

        with patch("src.mcp_handlers.identity.persistence.get_db", return_value=mock_db):
            result = await ensure_agent_persisted("uuid-lazy", "session-lazy")

        assert result is True
        mock_db.upsert_agent.assert_called_once()
        mock_db.upsert_identity.assert_called_once()
        mock_db.create_session.assert_called_once()

    @pytest.mark.asyncio
    async def test_skips_already_persisted(self):
        """An existing row keeps its original onboard provenance."""
        from src.mcp_handlers.identity.handlers import ensure_agent_persisted

        mock_db = AsyncMock()
        mock_db.init = AsyncMock()
        mock_db.get_agent.return_value = {"id": "uuid-existing"}
        mock_db.get_identity.return_value = SimpleNamespace(
            identity_id="existing-ident",
            metadata={"onboard_origin": "harness_backstop"},
        )

        with patch("src.mcp_handlers.identity.persistence.get_db", return_value=mock_db):
            result = await ensure_agent_persisted(
                "uuid-existing", "session-existing", onboard_origin="agent"
            )

        assert result is False
        mock_db.upsert_agent.assert_not_called()
        mock_db.upsert_identity.assert_not_called()

    @pytest.mark.asyncio
    async def test_persists_onboard_origin_without_reinterpreting_source(self):
        """Creation origin and persistence timing are separate metadata axes."""
        from src.mcp_handlers.identity.handlers import ensure_agent_persisted

        mock_db = AsyncMock()
        mock_db.get_agent.return_value = None
        mock_db.get_identity.side_effect = [
            None,
            SimpleNamespace(identity_id="new-ident", metadata={}),
        ]
        mock_db.create_session.return_value = True

        with patch("src.mcp_handlers.identity.persistence.get_db", return_value=mock_db):
            result = await ensure_agent_persisted(
                "uuid-backstop",
                "session-backstop",
                onboard_origin="harness_backstop",
                onboard_origin_basis="explicit_argument",
            )

        assert result is True
        metadata = mock_db.upsert_identity.await_args.kwargs["metadata"]
        assert metadata["source"] == "lazy_creation"
        assert metadata["onboard_origin"] == "harness_backstop"
        assert metadata["onboard_origin_basis"] == "explicit_argument"

    @pytest.mark.asyncio
    async def test_repairs_missing_agent_row_when_identity_exists(self):
        """Identity-only persistence should recreate the missing core.agents row."""
        from src.mcp_handlers.identity.handlers import ensure_agent_persisted

        mock_db = AsyncMock()
        mock_db.init = AsyncMock()
        mock_db.get_agent.return_value = None
        mock_db.get_identity.return_value = SimpleNamespace(
            identity_id="existing-ident", metadata={}
        )
        mock_db.upsert_agent = AsyncMock()
        mock_db.upsert_identity = AsyncMock()
        mock_db.create_session = AsyncMock()

        with patch("src.mcp_handlers.identity.persistence.get_db", return_value=mock_db):
            result = await ensure_agent_persisted("uuid-missing-agent", "session-missing-agent")

        assert result is True
        mock_db.upsert_agent.assert_called_once()
        mock_db.upsert_identity.assert_not_called()
        mock_db.create_session.assert_called_once()

    @pytest.mark.asyncio
    async def test_returns_false_on_exception(self):
        """On exception, returns False (non-fatal)."""
        from src.mcp_handlers.identity.handlers import ensure_agent_persisted

        mock_db = AsyncMock()
        mock_db.init = AsyncMock()
        mock_db.get_identity.side_effect = Exception("DB error")

        with patch("src.mcp_handlers.identity.persistence.get_db", return_value=mock_db):
            result = await ensure_agent_persisted("uuid-error", "session-error")

        assert result is False

    @pytest.mark.asyncio
    async def test_persists_public_identity_handles_from_runtime_metadata(self):
        """Lazy persistence should carry structured/public identity info into metadata."""
        from src.mcp_handlers.identity.handlers import ensure_agent_persisted

        mock_db = AsyncMock()
        mock_db.init = AsyncMock()
        mock_db.get_agent.return_value = None
        mock_db.get_identity.side_effect = [
            None,
            SimpleNamespace(identity_id="new-ident", metadata={}),
        ]
        mock_db.upsert_agent = AsyncMock()
        mock_db.upsert_identity = AsyncMock()
        mock_db.create_session = AsyncMock()

        mock_server = MagicMock()
        mock_server.agent_metadata = {
            "uuid-lazy": SimpleNamespace(structured_id="mcp_20260404", label="Codex Agent")
        }

        with patch("src.mcp_handlers.identity.persistence.get_db", return_value=mock_db), \
             patch("src.mcp_handlers.identity.persistence.mcp_server", mock_server):
            result = await ensure_agent_persisted("uuid-lazy", "session-lazy")

        assert result is True
        metadata = mock_db.upsert_identity.await_args.kwargs["metadata"]
        assert metadata["public_agent_id"] == "mcp_20260404"
        assert metadata["structured_id"] == "mcp_20260404"
        assert metadata["label"] == "Codex Agent"

    @pytest.mark.asyncio
    async def test_persists_public_identity_handles_from_session_cache(self):
        """Lazy persistence should recover cached display_agent_id when runtime metadata is absent."""
        from src.mcp_handlers.identity.handlers import ensure_agent_persisted

        mock_db = AsyncMock()
        mock_db.init = AsyncMock()
        mock_db.get_agent.return_value = None
        mock_db.get_identity.side_effect = [
            None,
            SimpleNamespace(identity_id="new-ident", metadata={}),
        ]
        mock_db.upsert_agent = AsyncMock()
        mock_db.upsert_identity = AsyncMock()
        mock_db.create_session = AsyncMock()

        mock_cache = AsyncMock()
        mock_cache.get.return_value = {
            "agent_id": "uuid-lazy",
            "display_agent_id": "mcp_20260404",
            "label": "Codex Agent",
        }

        mock_server = MagicMock()
        mock_server.agent_metadata = {}

        with patch("src.mcp_handlers.identity.persistence.get_db", return_value=mock_db), \
             patch("src.mcp_handlers.identity.persistence._get_redis", return_value=mock_cache), \
             patch("src.mcp_handlers.identity.persistence.mcp_server", mock_server):
            result = await ensure_agent_persisted("uuid-lazy", "session-lazy")

        assert result is True
        metadata = mock_db.upsert_identity.await_args.kwargs["metadata"]
        assert metadata["public_agent_id"] == "mcp_20260404"
        assert metadata["label"] == "Codex Agent"

    @pytest.mark.asyncio
    async def test_persists_public_identity_handles_from_in_memory_session_cache(self):
        """Lazy persistence should recover public identity handles from in-memory session bindings when Redis is unavailable."""
        from src.mcp_handlers.identity.handlers import ensure_agent_persisted

        mock_db = AsyncMock()
        mock_db.init = AsyncMock()
        mock_db.get_agent.return_value = None
        mock_db.get_identity.side_effect = [
            None,
            SimpleNamespace(identity_id="new-ident", metadata={}),
        ]
        mock_db.upsert_agent = AsyncMock()
        mock_db.upsert_identity = AsyncMock()
        mock_db.create_session = AsyncMock()

        mock_server = MagicMock()
        mock_server.agent_metadata = {}
        in_memory_bindings = {
            "session-lazy": {
                "bound_agent_id": "uuid-lazy",
                "display_agent_id": "mcp_20260404",
                "agent_label": "Codex Agent",
            }
        }

        with patch("src.mcp_handlers.identity.persistence.get_db", return_value=mock_db), \
             patch("src.mcp_handlers.identity.persistence._get_redis", return_value=None), \
             patch("src.mcp_handlers.identity.persistence.mcp_server", mock_server), \
             patch("src.mcp_handlers.identity.shared._session_identities", in_memory_bindings):
            result = await ensure_agent_persisted("uuid-lazy", "session-lazy")

        assert result is True
        metadata = mock_db.upsert_identity.await_args.kwargs["metadata"]
        assert metadata["public_agent_id"] == "mcp_20260404"
        assert metadata["label"] == "Codex Agent"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode_fixture", ["patch_all_deps", "patch_no_redis"])
    async def test_session_binding_parity_between_redis_and_degraded_local(
        self,
        request,
        mode_fixture,
        mock_db,
    ):
        """Redis-backed and degraded-local modes should persist the same public identity handles."""
        from src.mcp_handlers.identity.handlers import _cache_session, ensure_agent_persisted

        request.getfixturevalue(mode_fixture)
        mock_db.get_agent.return_value = None
        mock_db.get_identity.side_effect = [
            None,
            SimpleNamespace(identity_id="new-ident", metadata={}),
        ]
        mock_db.upsert_agent = AsyncMock()
        mock_db.upsert_identity = AsyncMock()
        mock_db.create_session = AsyncMock()

        mock_server = MagicMock()
        mock_server.agent_metadata = {}
        session_bindings = {}

        with patch("src.mcp_handlers.identity.persistence.mcp_server", mock_server), \
             patch("src.mcp_handlers.identity.shared._session_identities", session_bindings):
            await _cache_session(
                "session-parity",
                "uuid-lazy",
                display_agent_id="mcp_20260404",
                label="Codex Agent",
            )
            assert session_bindings["session-parity"]["public_agent_id"] == "mcp_20260404"
            assert session_bindings["session-parity"]["agent_label"] == "Codex Agent"

            result = await ensure_agent_persisted("uuid-lazy", "session-parity")

        assert result is True
        metadata = mock_db.upsert_identity.await_args.kwargs["metadata"]
        assert metadata["public_agent_id"] == "mcp_20260404"
        assert metadata["agent_id"] == "mcp_20260404"
        assert metadata["label"] == "Codex Agent"

        client_info = mock_db.create_session.await_args.kwargs["client_info"]
        assert client_info["agent_id"] == "uuid-lazy"
        assert client_info["agent_uuid"] == "uuid-lazy"
        assert client_info["public_agent_id"] == "mcp_20260404"


# ============================================================================
# set_agent_label
# ============================================================================

class TestOnboardPin:

    @pytest.mark.asyncio
    async def test_set_and_lookup_pin(self):
        """Pin can be set and looked up."""
        from src.mcp_handlers.identity.handlers import set_onboard_pin, lookup_onboard_pin

        mock_raw = AsyncMock()
        stored_data = {}

        async def mock_setex(key, ttl, value):
            stored_data[key] = value

        async def mock_get(key):
            return stored_data.get(key)

        async def mock_expire(key, ttl):
            pass

        mock_raw.setex = mock_setex
        mock_raw.get = mock_get
        mock_raw.expire = mock_expire

        async def _get_raw():
            return mock_raw

        with patch("src.cache.redis_client.get_redis", new=_get_raw):
            set_result = await set_onboard_pin("ua:d20c2f", "uuid-123", "agent-uuid-123456")
            assert set_result is True

            lookup_result = await lookup_onboard_pin("ua:d20c2f")
            assert lookup_result == "agent-uuid-123456"

    @pytest.mark.asyncio
    async def test_set_pin_no_fingerprint(self):
        """set_onboard_pin with empty fingerprint returns False."""
        from src.mcp_handlers.identity.handlers import set_onboard_pin
        result = await set_onboard_pin("", "uuid-1", "sess-1")
        assert result is False

    @pytest.mark.asyncio
    async def test_set_pin_none_fingerprint(self):
        """set_onboard_pin with None fingerprint returns False."""
        from src.mcp_handlers.identity.handlers import set_onboard_pin
        result = await set_onboard_pin(None, "uuid-1", "sess-1")
        assert result is False

    @pytest.mark.asyncio
    async def test_lookup_pin_none_fingerprint(self):
        """lookup_onboard_pin with None fingerprint returns None."""
        from src.mcp_handlers.identity.handlers import lookup_onboard_pin
        result = await lookup_onboard_pin(None)
        assert result is None

    @pytest.mark.asyncio
    async def test_lookup_pin_empty_fingerprint(self):
        """lookup_onboard_pin with empty fingerprint returns None."""
        from src.mcp_handlers.identity.handlers import lookup_onboard_pin
        result = await lookup_onboard_pin("")
        assert result is None

    @pytest.mark.asyncio
    async def test_lookup_pin_no_redis(self):
        """lookup_onboard_pin returns None when Redis is unavailable."""
        from src.mcp_handlers.identity.handlers import lookup_onboard_pin

        async def _get_no_redis():
            return None

        with patch("src.cache.redis_client.get_redis", new=_get_no_redis):
            result = await lookup_onboard_pin("ua:test")
            assert result is None

    @pytest.mark.asyncio
    async def test_set_pin_no_redis(self):
        """set_onboard_pin returns False when Redis is unavailable."""
        from src.mcp_handlers.identity.handlers import set_onboard_pin

        async def _get_no_redis():
            return None

        with patch("src.cache.redis_client.get_redis", new=_get_no_redis):
            result = await set_onboard_pin("ua:test", "uuid-1", "sess-1")
            assert result is False


def _nx_fake_redis(stored_data, set_calls=None):
    """Dict-backed raw-Redis fake supporting setex, get, expire, and
    SET NX (the if_absent path). ``set_calls`` (optional list) records
    (key, ex, nx) per set() call so tests can assert TTL is carried on
    the NX path too."""
    mock_raw = AsyncMock()

    async def mock_setex(key, ttl, value):
        stored_data[key] = value

    async def mock_set(key, value, ex=None, nx=False):
        if set_calls is not None:
            set_calls.append((key, ex, nx))
        if nx and key in stored_data:
            return None  # redis-py returns None when NX blocks the write
        stored_data[key] = value
        return True

    async def mock_get(key):
        return stored_data.get(key)

    async def mock_expire(key, ttl):
        pass

    mock_raw.setex = mock_setex
    mock_raw.set = mock_set
    mock_raw.get = mock_get
    mock_raw.expire = mock_expire
    return mock_raw


class TestSubagentPinCapture:
    """Incident 2026-06-10: every subagent onboard displaced the driver's
    fingerprint pin (unconditional SETEX, last-writer-wins on a
    host-shared key), so the driver's argument-less calls resolved to
    the most recently onboarded subagent — ~50 driver check-ins
    scattered across seven subagent identities in one session. Subagent
    onboards now write the pin only-if-absent."""

    @pytest.mark.asyncio
    async def test_subagent_if_absent_does_not_displace_driver_pin(self):
        """THE incident shape: driver pins, subagent onboards, driver's
        fingerprint must still resolve to the driver."""
        from src.mcp_handlers.identity.handlers import (
            lookup_onboard_pin,
            set_onboard_pin,
        )

        stored = {}

        async def _get_raw():
            return _nx_fake_redis(stored)

        with patch("src.cache.redis_client.get_redis", new=_get_raw):
            assert await set_onboard_pin(
                "ua:d20c2f", "driver-uuid", "agent-driver-123456"
            ) is True
            claimed = await set_onboard_pin(
                "ua:d20c2f", "subagent-uuid", "agent-subagent-9999",
                if_absent=True,
            )
            assert claimed is False
            assert await lookup_onboard_pin("ua:d20c2f") == "agent-driver-123456"

    @pytest.mark.asyncio
    async def test_subagent_if_absent_claims_empty_slot(self):
        """No standing pin (subagent on a fresh fingerprint) → the
        subagent may claim it, preserving its own continuity. The NX
        write must carry the same TTL as the SETEX path."""
        from src.mcp_handlers.identity.handlers import (
            lookup_onboard_pin,
            set_onboard_pin,
        )
        from src.mcp_handlers.identity.session import _PIN_TTL

        stored = {}
        set_calls = []

        async def _get_raw():
            return _nx_fake_redis(stored, set_calls)

        with patch("src.cache.redis_client.get_redis", new=_get_raw):
            claimed = await set_onboard_pin(
                "ua:fresh1", "subagent-uuid", "agent-subagent-9999",
                if_absent=True,
            )
            assert claimed is True
            assert await lookup_onboard_pin("ua:fresh1") == "agent-subagent-9999"
        assert set_calls, "NX path must go through set(), not setex()"
        for _key, ex, nx in set_calls:
            assert nx is True
            assert ex == _PIN_TTL

    @pytest.mark.asyncio
    async def test_driver_onboard_still_displaces(self):
        """Driver succession is preserved: a later non-subagent onboard
        (fresh driver session on the same host) takes the pin."""
        from src.mcp_handlers.identity.handlers import (
            lookup_onboard_pin,
            set_onboard_pin,
        )

        stored = {}

        async def _get_raw():
            return _nx_fake_redis(stored)

        with patch("src.cache.redis_client.get_redis", new=_get_raw):
            await set_onboard_pin("ua:d20c2f", "old-driver", "agent-old-111111")
            await set_onboard_pin("ua:d20c2f", "new-driver", "agent-new-222222")
            assert await lookup_onboard_pin("ua:d20c2f") == "agent-new-222222"

    def test_spawn_reason_set_membership(self):
        """The NX set covers the Agent-tool dispatch convention."""
        from src.mcp_handlers.identity.session import (
            DISPATCHED_CHILD_PIN_NX_SPAWN_REASONS,
        )

        assert "subagent" in DISPATCHED_CHILD_PIN_NX_SPAWN_REASONS
        assert "dialectic_reviewer" in DISPATCHED_CHILD_PIN_NX_SPAWN_REASONS
        assert "dispatch" in DISPATCHED_CHILD_PIN_NX_SPAWN_REASONS
        # Driver-shaped spawn reasons must NOT be in the set — a fresh
        # driver session declaring lineage uses new_session and must be
        # able to take over the host fingerprint.
        assert "new_session" not in DISPATCHED_CHILD_PIN_NX_SPAWN_REASONS
        assert None not in DISPATCHED_CHILD_PIN_NX_SPAWN_REASONS


# ============================================================================
# handle_identity_v2 (tool handler, not the decorator adapter)
# ============================================================================

class TestHandleIdentityV2:

    @pytest.mark.asyncio
    async def test_basic_identity_resolution(self, patch_all_deps, mock_db):
        """Basic identity() call resolves and returns identity."""
        from src.mcp_handlers.identity.handlers import handle_identity_v2

        result = await handle_identity_v2(
            arguments={},
            session_key="handle-test-session",
        )

        assert result["success"] is True
        assert "agent_id" in result
        assert "agent_uuid" in result
        assert result["bound"] is True

    @pytest.mark.asyncio
    async def test_identity_with_model_type(self, patch_all_deps, mock_db):
        """identity(model_type=...) uses model in agent_id generation."""
        from src.mcp_handlers.identity.handlers import handle_identity_v2

        result = await handle_identity_v2(
            arguments={"model_type": "claude-opus-4"},
            session_key="model-type-session",
            model_type="claude-opus-4",
        )

        assert result["success"] is True
        assert "Claude_Opus_4" in result["agent_id"]

    @pytest.mark.asyncio
    async def test_identity_with_name_sets_label(self, patch_all_deps, mock_db):
        """identity(name='X') sets the agent label."""
        from src.mcp_handlers.identity.handlers import handle_identity_v2

        mock_db.find_agent_by_label.return_value = None
        mock_db.update_agent_fields.return_value = True
        mock_db.get_identity.return_value = SimpleNamespace(identity_id="i1", metadata={})
        mock_db.upsert_agent = AsyncMock()
        mock_db.upsert_identity = AsyncMock()
        mock_db.create_session = AsyncMock()

        with patch("src.mcp_handlers.shared.get_mcp_server", side_effect=Exception("no server")):
            result = await handle_identity_v2(
                arguments={"name": "TestBot"},
                session_key="name-set-session",
            )

        assert result["success"] is True
        assert result.get("label") == "TestBot"
        assert result.get("display_name") == "TestBot"




class TestIdentityResolutionIntegration:

    @pytest.mark.asyncio
    async def test_redis_miss_pg_miss_creates_new(self, patch_all_deps, mock_redis, mock_db):
        """Full pipeline: Redis miss -> PG miss -> Create new."""
        from src.mcp_handlers.identity.handlers import resolve_session_identity

        mock_redis.get.return_value = None
        mock_db.get_session.return_value = None

        result = await resolve_session_identity(
            session_key="integration-test-1",
            model_type="claude-opus-4",
        )

        assert result["created"] is True
        assert result["source"] == "memory_only"
        assert result["agent_id"].startswith("Claude_Opus_4_")

    @pytest.mark.asyncio
    async def test_consistent_uuid_on_second_call_via_redis(self, patch_all_deps, mock_redis, mock_db, mock_raw_redis):
        """Second call should get same UUID back from Redis cache."""
        from src.mcp_handlers.identity.handlers import resolve_session_identity

        # First call: creates new agent (Redis and PG both miss)
        mock_redis.get.return_value = None
        mock_db.get_session.return_value = None

        first = await resolve_session_identity(session_key="consistency-test")
        first_uuid = first["agent_uuid"]

        # Simulate Redis cache being populated: second call returns cached data
        mock_redis.get.return_value = {
            "agent_id": first_uuid,
            "display_agent_id": first["agent_id"],
        }
        mock_db.get_identity.return_value = None  # Not persisted

        second = await resolve_session_identity(session_key="consistency-test", resume=True)

        assert second["agent_uuid"] == first_uuid
        assert second["source"] == "redis"
        assert second["created"] is False

    @pytest.mark.asyncio
    async def test_ephemeral_then_persisted_via_ensure(self, patch_all_deps, mock_db):
        """Agent starts ephemeral, then gets persisted via ensure_agent_persisted."""
        from src.mcp_handlers.identity.handlers import resolve_session_identity, ensure_agent_persisted

        # Create ephemeral
        result = await resolve_session_identity(session_key="ephemeral-test")
        assert result["persisted"] is False
        agent_uuid = result["agent_uuid"]

        # Now persist
        mock_db.get_identity.side_effect = [
            None,  # Not yet persisted
            SimpleNamespace(identity_id="new-ident", metadata={}),  # After upsert
        ]

        newly_persisted = await ensure_agent_persisted(agent_uuid, "ephemeral-test")
        assert newly_persisted is True
        mock_db.upsert_agent.assert_called_once()

    @pytest.mark.asyncio
    async def test_all_redis_and_pg_down_still_creates(self):
        """Even when both Redis and PG are down, a new identity is created."""
        from src.mcp_handlers.identity.handlers import resolve_session_identity

        mock_db = AsyncMock()
        mock_db.init = AsyncMock()
        mock_db.get_session.side_effect = Exception("PG down")
        mock_db.find_agent_by_label.return_value = None

        with patch("src.mcp_handlers.identity.persistence._redis_cache", False), \
             patch("src.mcp_handlers.identity.resolution.get_db", return_value=mock_db):
            result = await resolve_session_identity(session_key="all-down-test")

        assert result["created"] is True
        assert result["source"] == "memory_only"
        assert len(result["agent_uuid"]) == 36


# ============================================================================
# Edge cases
# ============================================================================

class TestEdgeCases:

    @pytest.mark.asyncio
    async def test_legacy_non_uuid_in_redis_cache(self, patch_all_deps, mock_redis, mock_db):
        """Legacy Redis entries with model+date format (not UUID) are handled."""
        from src.mcp_handlers.identity.handlers import resolve_session_identity

        # Legacy format: agent_id is model+date, not UUID
        mock_redis.get.return_value = {"agent_id": "Claude_Opus_20260205"}
        mock_db.get_agent.return_value = SimpleNamespace(
            label="LegacyAgent", status="active"
        )
        mock_db.get_identity.return_value = SimpleNamespace(
            identity_id="i1", metadata={"agent_uuid": "legacy-uuid-1234"}
        )

        result = await resolve_session_identity(session_key="legacy-redis-test", resume=True)

        assert result["source"] == "redis"
        assert result["agent_id"] == "Claude_Opus_20260205"

    @pytest.mark.asyncio
    async def test_legacy_non_uuid_in_pg(self, patch_no_redis, mock_db):
        """Legacy PG entries with model+date format session.agent_id are handled."""
        from src.mcp_handlers.identity.handlers import resolve_session_identity

        # Legacy PG: agent_id stored as model+date
        mock_db.get_session.return_value = SimpleNamespace(
            agent_id="Gemini_Pro_20260101"
        )
        mock_db.get_agent.return_value = SimpleNamespace(
            label="LegacyPGAgent", status="active"
        )
        mock_db.get_identity.return_value = SimpleNamespace(
            identity_id="i1", metadata={"agent_uuid": "legacy-pg-uuid"}
        )
        mock_db.get_agent_label.return_value = "LegacyPGAgent"

        result = await resolve_session_identity(session_key="legacy-pg-test", resume=True)

        assert result["source"] == "postgres"
        assert result["agent_id"] == "Gemini_Pro_20260101"

    @pytest.mark.asyncio
    async def test_session_key_with_only_colons(self, patch_all_deps):
        """Session key with only colons is valid (allowed chars)."""
        from src.mcp_handlers.identity.handlers import resolve_session_identity

        result = await resolve_session_identity(session_key=":::")
        assert result["created"] is True

    @pytest.mark.asyncio
    async def test_session_key_at_exact_max_length(self, patch_all_deps):
        """Session key at exactly 256 chars passes without truncation."""
        from src.mcp_handlers.identity.handlers import resolve_session_identity

        key = "a" * 256
        result = await resolve_session_identity(session_key=key)
        assert result["created"] is True

    @pytest.mark.asyncio
    async def test_session_key_at_257_chars_truncated(self, patch_all_deps):
        """Session key at 257 chars is truncated to 256."""
        from src.mcp_handlers.identity.handlers import resolve_session_identity

        key = "a" * 257
        result = await resolve_session_identity(session_key=key)
        assert result["created"] is True


# ============================================================================
# GovernanceConfig import fallback (lines 41-45)
# ============================================================================

class TestGovernanceConfigFallback:
    """Test that GovernanceConfig has expected constants available."""

    def test_session_ttl_seconds_exists(self):
        """GovernanceConfig.SESSION_TTL_SECONDS is available."""
        from config.governance_config import GovernanceConfig
        assert hasattr(GovernanceConfig, "SESSION_TTL_SECONDS")
        assert isinstance(GovernanceConfig.SESSION_TTL_SECONDS, int)

    def test_session_ttl_hours_exists(self):
        """GovernanceConfig.SESSION_TTL_HOURS is available."""
        from config.governance_config import GovernanceConfig
        assert hasattr(GovernanceConfig, "SESSION_TTL_HOURS")


# ============================================================================
# _get_redis exception path (lines 62-64)
# ============================================================================

class TestOnboardPinExceptionPaths:

    @pytest.mark.asyncio
    async def test_lookup_pin_redis_exception_returns_none(self):
        """lookup_onboard_pin returns None when Redis throws (lines 1138-1140)."""
        from src.mcp_handlers.identity.handlers import lookup_onboard_pin

        async def _get_error_redis():
            raise Exception("Connection reset")

        with patch("src.cache.redis_client.get_redis", new=_get_error_redis):
            result = await lookup_onboard_pin("ua:test123")

        assert result is None

    @pytest.mark.asyncio
    async def test_set_pin_redis_exception_returns_false(self):
        """set_onboard_pin returns False when Redis throws (lines 1173-1175)."""
        from src.mcp_handlers.identity.handlers import set_onboard_pin

        async def _get_error_redis():
            raise Exception("Connection reset")

        with patch("src.cache.redis_client.get_redis", new=_get_error_redis):
            result = await set_onboard_pin("ua:test456", "uuid-1", "sess-1")

        assert result is False

    @pytest.mark.asyncio
    async def test_lookup_pin_with_bytes_data(self):
        """lookup_onboard_pin handles bytes data from Redis."""
        from src.mcp_handlers.identity.handlers import lookup_onboard_pin

        mock_raw = AsyncMock()
        pin_data = json.dumps({"client_session_id": "agent-abc123", "agent_uuid": "uuid-123"})
        mock_raw.get.return_value = pin_data.encode("utf-8")  # bytes, not str
        mock_raw.expire = AsyncMock()

        async def _get_raw():
            return mock_raw

        with patch("src.cache.redis_client.get_redis", new=_get_raw):
            result = await lookup_onboard_pin("ua:bytes-test")

        assert result == "agent-abc123"

    @pytest.mark.asyncio
    async def test_lookup_pin_no_refresh_ttl(self):
        """lookup_onboard_pin with refresh_ttl=False does not call expire."""
        from src.mcp_handlers.identity.handlers import lookup_onboard_pin

        mock_raw = AsyncMock()
        pin_data = json.dumps({"client_session_id": "agent-norefresh", "agent_uuid": "uuid-123"})
        mock_raw.get.return_value = pin_data
        mock_raw.expire = AsyncMock()

        async def _get_raw():
            return mock_raw

        with patch("src.cache.redis_client.get_redis", new=_get_raw):
            result = await lookup_onboard_pin("ua:norefresh", refresh_ttl=False)

        assert result == "agent-norefresh"
        mock_raw.expire.assert_not_called()

    @pytest.mark.asyncio
    async def test_lookup_pin_no_data_returns_none(self):
        """lookup_onboard_pin returns None when no pin data at key."""
        from src.mcp_handlers.identity.handlers import lookup_onboard_pin

        mock_raw = AsyncMock()
        mock_raw.get.return_value = None

        async def _get_raw():
            return mock_raw

        with patch("src.cache.redis_client.get_redis", new=_get_raw):
            result = await lookup_onboard_pin("ua:nodata")

        assert result is None


# ============================================================================
# handle_bind_session - explicit binding guardrails
# ============================================================================

class TestHandleBindSession:

    @pytest.fixture(autouse=True)
    def _caller_owns_target(self):
        """These tests cover the destination rules. Proof that the caller owns
        the target agent is what the real resolver records for a session the
        caller sent; it is tested in tests/test_credential_issuance.py."""
        from unittest.mock import patch as _patch
        with _patch(
            "src.mcp_handlers.identity.credential_issuance.credentials_issuable",
            return_value=(True, "test_caller_owns_target"),
        ):
            yield

    @pytest.mark.asyncio
    async def test_bind_session_accepts_matching_agent_id(self):
        """bind_session succeeds when expected agent_id matches resolved identity."""
        from src.mcp_handlers.identity.handlers import handle_bind_session

        target_uuid = str(uuid.uuid4())
        target_agent_id = "GPT_5_3_20260315"
        resolved = {
            "agent_uuid": target_uuid,
            "agent_id": target_agent_id,
            "label": "TestAgent",
            "created": False,
        }
        mock_db = AsyncMock()
        mock_db.get_identity.return_value = SimpleNamespace(identity_id="ident-1")
        mock_db.create_session = AsyncMock()

        with patch("src.mcp_handlers.identity.handlers.resolve_session_identity", new=AsyncMock(return_value=resolved)), \
             patch("src.mcp_handlers.identity.handlers.derive_session_key", new=AsyncMock(return_value="mcp:test-session")), \
             patch("src.mcp_handlers.identity.handlers.derive_session_key_with_source", new=AsyncMock(return_value=("mcp:test-session", "mcp_session_id"))), \
             patch("src.mcp_handlers.identity.handlers._cache_session", new=AsyncMock()), \
             patch("src.mcp_handlers.identity.handlers.get_db", return_value=mock_db), \
             patch("src.mcp_handlers.context.get_session_signals", return_value=SimpleNamespace(user_agent="test")):
            result = await handle_bind_session({
                "client_session_id": "agent-abc123",
                "agent_id": target_agent_id,
                "resume": True,
            })
        data = parse_result(result)

        assert data["success"] is True
        assert data["bound"] is True
        assert data["agent_uuid"] == target_uuid

    @pytest.mark.asyncio
    async def test_bind_session_accepts_structured_alias(self):
        """bind_session strict mode should accept structured/public aliases for the target UUID."""
        from src.mcp_handlers.identity.handlers import handle_bind_session

        target_uuid = str(uuid.uuid4())
        resolved = {
            "agent_uuid": target_uuid,
            "agent_id": "Gpt_5_Codex_20260404",
            "label": "DogfoodIdentity",
            "created": False,
        }
        mock_db = AsyncMock()
        mock_db.get_identity.return_value = SimpleNamespace(
            identity_id="ident-1",
            metadata={
                "public_agent_id": "Gpt_5_Codex_20260404",
                "structured_id": "mcp_20260404_5",
                "label": "DogfoodIdentity",
            },
        )
        mock_db.create_session = AsyncMock()

        with patch("src.mcp_handlers.identity.handlers.resolve_session_identity", new=AsyncMock(return_value=resolved)), \
             patch("src.mcp_handlers.identity.handlers.derive_session_key", new=AsyncMock(return_value="mcp:test-session")), \
             patch("src.mcp_handlers.identity.handlers.derive_session_key_with_source", new=AsyncMock(return_value=("mcp:test-session", "mcp_session_id"))), \
             patch("src.mcp_handlers.identity.handlers._cache_session", new=AsyncMock()), \
             patch("src.mcp_handlers.identity.handlers.get_db", return_value=mock_db), \
             patch("src.mcp_handlers.context.get_session_signals", return_value=SimpleNamespace(user_agent="test")):
            result = await handle_bind_session({
                "client_session_id": "agent-abc123",
                "agent_id": "mcp_20260404_5",
                "strict": True,
            })
        data = parse_result(result)

        assert data["success"] is True
        assert data["bound"] is True
        assert data["agent_uuid"] == target_uuid

    @pytest.mark.asyncio
    async def test_bind_session_rejects_agent_id_mismatch(self):
        """bind_session fails fast when expected agent_id doesn't match target."""
        from src.mcp_handlers.identity.handlers import handle_bind_session

        resolved = {
            "agent_uuid": str(uuid.uuid4()),
            "agent_id": "Claude_Code_20260315",
            "label": "ExistingAgent",
            "created": False,
        }

        with patch("src.mcp_handlers.identity.handlers.resolve_session_identity", new=AsyncMock(return_value=resolved)), \
             patch("src.mcp_handlers.identity.handlers.derive_session_key", new=AsyncMock(return_value="mcp:test-session")), \
             patch("src.mcp_handlers.identity.handlers.derive_session_key_with_source", new=AsyncMock(return_value=("mcp:test-session", "mcp_session_id"))), \
             patch("src.mcp_handlers.context.get_session_signals", return_value=SimpleNamespace(user_agent="test")):
            result = await handle_bind_session({
                "client_session_id": "agent-abc123",
                "agent_id": "GPT_Code_20260315",
                "resume": True,
            })
        data = parse_result(result)

        assert data["success"] is False
        assert "mismatch" in data["error"]

    @pytest.mark.asyncio
    async def test_bind_session_strict_requires_agent_id(self):
        """strict=true requires agent_id to prevent accidental cross-binding."""
        from src.mcp_handlers.identity.handlers import handle_bind_session

        result = await handle_bind_session({
            "client_session_id": "agent-abc123",
            "strict": True,
        })
        data = parse_result(result)

        assert data["success"] is False
        assert "requires agent_id" in data["error"]

    @pytest.mark.asyncio
    async def test_bind_session_requires_explicit_resume(self):
        """bind_session rejects silent reattach without resume=true or strict=true."""
        from src.mcp_handlers.identity.handlers import handle_bind_session

        result = await handle_bind_session({
            "client_session_id": "agent-abc123",
        })
        data = parse_result(result)

        assert data["success"] is False
        assert "resume=true" in data["error"]

    @pytest.mark.asyncio
    async def test_bind_session_rejects_token_only_continuity_before_resolution(self):
        """S1-c: bind_session rejects token-only binding before resolution."""
        from src.mcp_handlers.identity import session as session_mod
        from src.mcp_handlers.identity.handlers import handle_bind_session

        issued_at = 1_700_000_000
        token_agent_uuid = str(uuid.uuid4())
        resolve_identity = AsyncMock(return_value={
            "agent_uuid": token_agent_uuid,
            "agent_id": "ExpiredTokenAgent",
            "label": "ExpiredTokenAgent",
            "created": False,
        })
        derive_session = AsyncMock(return_value="mcp:test-session")

        with patch.dict("os.environ", {"UNITARES_CONTINUITY_TOKEN_SECRET": "test-secret"}, clear=False):
            with patch("src.mcp_handlers.identity.session.time.time", return_value=issued_at):
                token = session_mod.create_continuity_token(
                    token_agent_uuid,
                    "agent-bind-test",
                )

            assert token is not None

            with patch("src.mcp_handlers.identity.handlers.resolve_session_identity", new=resolve_identity), \
                 patch("src.mcp_handlers.identity.handlers.derive_session_key", new=derive_session), \
                 patch("src.mcp_handlers.identity.handlers.derive_session_key_with_source", new=AsyncMock(return_value=("mcp:test-session", "mcp_session_id"))), \
                 patch("src.mcp_handlers.context.get_session_signals", return_value=SimpleNamespace(user_agent="test")):
                result = await handle_bind_session({
                    "continuity_token": token,
                    "resume": True,
                })

        data = parse_result(result)

        assert data["success"] is False
        assert data["status"] == "continuity_token_resume_rejected"
        assert data["tool"] == "bind_session"
        assert data["recovery"]["reason"] == "continuity_token_resume_retired"
        resolve_identity.assert_not_awaited()
        derive_session.assert_not_awaited()


# ============================================================================
# handle_identity_adapter - full decorator-wrapped handler (lines 1208-1410)
# ============================================================================

class TestHandleIdentityAdapter:

    @pytest.fixture
    def patch_identity_deps(self, mock_db, mock_redis, mock_raw_redis):
        """Patch all deps for handle_identity_adapter tests."""
        async def _get_raw():
            return mock_raw_redis

        mock_server = MagicMock()
        mock_server.agent_metadata = {}

        with patch("src.mcp_handlers.identity.persistence._redis_cache", None), \
             patch("src.cache.get_session_cache", return_value=mock_redis), \
             patch("src.mcp_handlers.identity.handlers.get_db", return_value=mock_db), \
             patch("src.mcp_handlers.identity.resolution.get_db", return_value=mock_db), \
             patch("src.mcp_handlers.identity.persistence.get_db", return_value=mock_db), \
             patch("src.cache.redis_client.get_redis", new=_get_raw), \
             patch("src.mcp_handlers.context.get_mcp_session_id", return_value=None), \
             patch("src.mcp_handlers.context.get_context_session_key", return_value=None), \
             patch("src.mcp_handlers.context.get_context_agent_id", return_value=None), \
             patch("src.mcp_handlers.context.update_context_agent_id"), \
             patch("src.mcp_handlers.shared.get_mcp_server", return_value=mock_server):
            yield mock_server

    @pytest.mark.asyncio
    async def test_nameless_identity_is_visible_without_reload_or_label_write(
        self, patch_identity_deps, mock_db, monkeypatch,
    ):
        """The next read must see a durable identity minted by identity()."""
        from src import agent_metadata_persistence as metadata
        from src.mcp_handlers import core
        from src.mcp_handlers.identity import handlers

        registry = patch_identity_deps.agent_metadata
        monkeypatch.setattr(metadata, "agent_metadata", registry)
        identities = {}
        agents = {}

        async def write_identity(agent_id, **kwargs):
            identities[agent_id] = SimpleNamespace(
                agent_id=agent_id, identity_id=123, status="active",
                metadata=kwargs.get("metadata", {}),
            )

        async def write_agent(agent_id, **kwargs):
            agents[agent_id] = {"id": agent_id, **kwargs}

        mock_db.get_identity.side_effect = lambda aid: identities.get(aid)
        mock_db.get_agent.side_effect = lambda aid: agents.get(aid)
        mock_db.upsert_identity.side_effect = write_identity
        mock_db.upsert_agent.side_effect = write_agent
        mock_db.get_agent_label.return_value = None
        reload_metadata = AsyncMock()
        monkeypatch.setattr("src.agent_state.load_metadata_async", reload_metadata)

        result = parse_result(await handlers.handle_identity_adapter({
            "client_session_id": "fresh-nameless-registry-regression",
        }))

        assert result["success"] is True
        uid = result["uuid"]
        assert uid in identities and uid in agents
        assert await core.metrics_agent_is_known(uid) is True
        reload_metadata.assert_not_awaited()
        mock_db.update_agent_fields.assert_not_awaited()
        assert registry[uid].total_updates == 0
        assert registry[uid].public_agent_id == result["agent_id"]
        mock_db.record_agent_state.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_basic_identity_call(self, patch_identity_deps, mock_db, mock_redis):
        """Basic identity() call with no arguments returns identity info."""
        from src.mcp_handlers.identity.handlers import handle_identity_adapter

        mock_redis.get.return_value = None
        mock_db.get_session.return_value = None

        result = await handle_identity_adapter({"client_session_id": "test-sess-1"})
        data = parse_result(result)

        assert data["success"] is True
        assert "uuid" in data
        assert "agent_id" in data
        assert "client_session_id" in data
        assert "session_resolution_source" in data
        assert "continuity_token_supported" in data
        assert data["identity_status"] == "created"
        assert data["identity_resolution_outcome"] == "minted_after_resume_miss"
        assert data["bound_identity"]["uuid"] == data["uuid"]
        assert data["bound_identity"]["agent_id"] == data["agent_id"]
        # identity_summary, quick_reference, session_continuity moved behind verbose=true
        assert "identity_summary" not in data
        assert "quick_reference" not in data
        assert "session_continuity" not in data

    @pytest.mark.asyncio
    async def test_identity_uses_middleware_resolved_identity(
        self, patch_identity_deps, mock_db, mock_redis,
    ):
        """S21-b item 5: identity() must not re-resolve the same request."""
        from src.mcp_handlers.identity import handlers as identity_handlers

        agent_uuid = "77777777-7777-4777-8777-777777777777"
        middleware_identity = {
            "agent_uuid": agent_uuid,
            "agent_id": "Gpt_5_Codex_20260429",
            "public_agent_id": "Gpt_5_Codex_20260429",
            "label": "Codex_77777777",
            "display_name": "Codex_77777777",
            "created": False,
            "persisted": True,
            "source": "postgres",
            "identity_resolution_outcome": "resumed",
            "core_agent_row_status": "active",
        }

        resolve_spy = AsyncMock(side_effect=AssertionError("handler re-resolved"))
        with patch.object(
            identity_handlers,
            "derive_session_key",
            new_callable=AsyncMock,
            return_value="agent-pre-resolved",
        ), patch.object(identity_handlers, "resolve_session_identity", resolve_spy):
            result = await identity_handlers.handle_identity_adapter({
                "client_session_id": "agent-pre-resolved",
                "_middleware_identity_session_key": "agent-pre-resolved",
                "_middleware_identity_result": middleware_identity,
            })

        data = parse_result(result)
        assert data["success"] is True
        assert data["uuid"] == agent_uuid
        assert data["identity_status"] == "resumed"
        resolve_spy.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_identity_returns_stable_client_session_id_for_existing_identity(self, patch_identity_deps, mock_db, mock_redis):
        """identity() should always return the stable agent-... session handle, not the transport key."""
        from src.mcp_handlers.identity.handlers import handle_identity_adapter

        test_uuid = str(uuid.uuid4())
        mock_redis.get.return_value = {
            "agent_id": test_uuid,
            "display_agent_id": "Gpt_5_Codex_20260404",
            "label": "DogfoodIdentity",
        }
        mock_db.get_identity.return_value = SimpleNamespace(
            identity_id="i1",
            metadata={"public_agent_id": "Gpt_5_Codex_20260404"},
        )
        mock_db.get_agent_label.return_value = "DogfoodIdentity"
        mock_db.get_agent_status = AsyncMock(return_value="active")

        result = await handle_identity_adapter({"client_session_id": "transport-derived-key", "resume": True})
        data = parse_result(result)

        assert data["success"] is True
        assert data["uuid"] == test_uuid
        assert data["client_session_id"] == f"agent-{test_uuid[:12]}"
        assert data["client_session_id"] != "transport-derived-key"

    @pytest.mark.asyncio
    async def test_identity_preserves_public_agent_id_over_structured_id(self, patch_identity_deps, mock_db, mock_redis):
        """identity() should surface canonical public_agent_id even when structured_id also exists."""
        from src.mcp_handlers.identity.handlers import handle_identity_adapter

        test_uuid = str(uuid.uuid4())
        mock_redis.get.return_value = {
            "agent_id": test_uuid,
            "display_agent_id": "Gpt_5_Codex_20260404",
            "label": "DogfoodIdentity",
        }
        mock_db.get_identity.return_value = SimpleNamespace(
            identity_id="i1",
            metadata={
                "public_agent_id": "Gpt_5_Codex_20260404",
                "agent_id": "Gpt_5_Codex_20260404",
                "structured_id": "mcp_20260404_5",
            },
        )
        mock_db.get_agent_label.return_value = "DogfoodIdentity"
        mock_db.get_agent_status = AsyncMock(return_value="active")
        patch_identity_deps.agent_metadata[test_uuid] = SimpleNamespace(
            public_agent_id="Gpt_5_Codex_20260404",
            structured_id="mcp_20260404_5",
            label="DogfoodIdentity",
        )

        result = await handle_identity_adapter({"client_session_id": "transport-derived-key", "resume": True})
        data = parse_result(result)

        assert data["success"] is True
        assert data["agent_id"] == "Gpt_5_Codex_20260404"



    @pytest.mark.asyncio
    async def test_identity_resumes_existing_agent(self, patch_identity_deps, mock_db, mock_redis, mock_raw_redis):
        """identity() auto-resumes existing agent under base key."""
        from src.mcp_handlers.identity.handlers import handle_identity_adapter

        test_uuid = str(uuid.uuid4())
        mock_redis.get.return_value = {
            "agent_id": test_uuid,
            "display_agent_id": "Claude_20260207",
        }
        mock_db.get_identity.return_value = SimpleNamespace(identity_id="i1", metadata={})
        mock_db.get_agent_label.return_value = "ExistingAgent"

        result = await handle_identity_adapter({"client_session_id": "resume-test", "resume": True})
        data = parse_result(result)

        assert data["success"] is True
        assert data["uuid"] == test_uuid
        assert data.get("resumed") is True
        assert data["identity_resolution_outcome"] == "resumed"
        assert "agent_signature" not in data

    @pytest.mark.asyncio
    async def test_identity_archived_session_warning_uses_lite_response(self, patch_identity_deps, mock_db, mock_redis, mock_raw_redis):
        """Archived identity warning should not reattach a contradictory agent_signature."""
        from src.mcp_handlers.identity.handlers import handle_identity_adapter

        test_uuid = str(uuid.uuid4())
        mock_redis.get.return_value = {
            "agent_id": test_uuid,
            "display_agent_id": "Claude_20260207",
        }
        mock_db.get_identity.return_value = SimpleNamespace(identity_id="i1", metadata={}, status="archived")
        mock_db.get_agent_label.return_value = "ArchivedAgent"

        result = await handle_identity_adapter({"client_session_id": "resume-archived-test", "resume": True})
        data = parse_result(result)

        assert data["success"] is True
        assert data["uuid"] == test_uuid
        assert data.get("archived") is True
        assert data.get("resumed") is False
        assert "agent_signature" not in data

    @pytest.mark.asyncio
    async def test_identity_with_model_type_new_agent(self, patch_identity_deps, mock_db, mock_redis):
        """identity(model_type='claude-opus-4') for new agent uses model differentiation (lines 1262-1277)."""
        from src.mcp_handlers.identity.handlers import handle_identity_adapter

        mock_redis.get.return_value = None
        mock_db.get_session.return_value = None
        mock_db.find_agent_by_label.return_value = None

        result = await handle_identity_adapter({
            "client_session_id": "model-new-test",
            "model_type": "claude-opus-4",
        })
        data = parse_result(result)

        assert data["success"] is True
        assert "Claude_Opus_4" in data.get("agent_id", "")

    @pytest.mark.asyncio
    async def test_identity_with_model_type_gemini(self, patch_identity_deps, mock_db, mock_redis):
        """Model normalization works for gemini (lines 1267-1268)."""
        from src.mcp_handlers.identity.handlers import handle_identity_adapter

        mock_redis.get.return_value = None
        mock_db.get_session.return_value = None
        mock_db.find_agent_by_label.return_value = None

        result = await handle_identity_adapter({
            "client_session_id": "gemini-test",
            "model_type": "gemini-pro-1.5",
        })
        data = parse_result(result)

        assert data["success"] is True

    @pytest.mark.asyncio
    async def test_identity_with_model_type_gpt(self, patch_identity_deps, mock_db, mock_redis):
        """Model normalization works for gpt (lines 1269-1270)."""
        from src.mcp_handlers.identity.handlers import handle_identity_adapter

        mock_redis.get.return_value = None
        mock_db.get_session.return_value = None
        mock_db.find_agent_by_label.return_value = None

        result = await handle_identity_adapter({
            "client_session_id": "gpt-test",
            "model_type": "gpt-4-turbo",
        })
        data = parse_result(result)

        assert data["success"] is True

    @pytest.mark.asyncio
    async def test_identity_with_model_type_composer(self, patch_identity_deps, mock_db, mock_redis):
        """Model normalization works for composer/cursor (lines 1271-1272)."""
        from src.mcp_handlers.identity.handlers import handle_identity_adapter

        mock_redis.get.return_value = None
        mock_db.get_session.return_value = None
        mock_db.find_agent_by_label.return_value = None

        result = await handle_identity_adapter({
            "client_session_id": "composer-test",
            "model_type": "cursor-composer",
        })
        data = parse_result(result)

        assert data["success"] is True

    @pytest.mark.asyncio
    async def test_identity_with_model_type_llama(self, patch_identity_deps, mock_db, mock_redis):
        """Model normalization works for llama (lines 1273-1274)."""
        from src.mcp_handlers.identity.handlers import handle_identity_adapter

        mock_redis.get.return_value = None
        mock_db.get_session.return_value = None
        mock_db.find_agent_by_label.return_value = None

        result = await handle_identity_adapter({
            "client_session_id": "llama-test",
            "model_type": "llama-3.1-70b",
        })
        data = parse_result(result)

        assert data["success"] is True

    @pytest.mark.asyncio
    async def test_identity_force_new(self, patch_identity_deps, mock_db, mock_redis):
        """identity(force_new=true) skips existing check and creates new."""
        from src.mcp_handlers.identity.handlers import handle_identity_adapter

        mock_redis.get.return_value = None
        mock_db.get_session.return_value = None
        mock_db.find_agent_by_label.return_value = None

        result = await handle_identity_adapter({
            "client_session_id": "force-new-adapter",
            "force_new": True,
        })
        data = parse_result(result)

        assert data["success"] is True

    @pytest.mark.asyncio
    async def test_identity_model_type_in_response(self, patch_identity_deps, mock_db, mock_redis):
        """model_type is included in response when provided (line 1361)."""
        from src.mcp_handlers.identity.handlers import handle_identity_adapter

        mock_redis.get.return_value = None
        mock_db.get_session.return_value = None
        mock_db.find_agent_by_label.return_value = None

        result = await handle_identity_adapter({
            "client_session_id": "model-response-test",
            "model_type": "claude-opus-4",
        })
        data = parse_result(result)

        assert data.get("model_type") == "claude-opus-4"

    @pytest.mark.asyncio
    async def test_identity_none_arguments_handled(self, patch_identity_deps, mock_db, mock_redis):
        """identity() with None arguments does not crash (line 1407-1408)."""
        from src.mcp_handlers.identity.handlers import handle_identity_adapter

        mock_redis.get.return_value = None
        mock_db.get_session.return_value = None

        # The decorator passes arguments=arguments, so None would come from decorator
        # but the function defaults to {} if None. Test with empty dict.
        result = await handle_identity_adapter({})
        data = parse_result(result)

        assert data["success"] is True

    @pytest.mark.asyncio
    async def test_identity_existing_under_model_key_resumes(self, patch_identity_deps, mock_db, mock_redis, mock_raw_redis):
        """When no base key match but model-suffixed key matches, resumes (lines 1281-1303)."""
        from src.mcp_handlers.identity.handlers import handle_identity_adapter

        test_uuid = str(uuid.uuid4())

        call_count = [0]
        original_get = mock_redis.get

        async def side_effect_get(*args, **kwargs):
            call_count[0] += 1
            if call_count[0] == 1:
                # First call (base key): miss (created=True in resolve)
                return None
            else:
                # Second call (model-suffixed key): hit
                return {"agent_id": test_uuid, "display_agent_id": "Claude_20260207"}

        mock_redis.get.side_effect = side_effect_get
        mock_db.get_session.return_value = None
        mock_db.find_agent_by_label.return_value = None
        mock_db.get_identity.return_value = SimpleNamespace(identity_id="i1", metadata={})
        mock_db.get_agent_label.return_value = "ModelAgent"

        result = await handle_identity_adapter({
            "client_session_id": "model-key-resume",
            "model_type": "claude-opus-4",
            "resume": True,
        })
        data = parse_result(result)

        assert data["success"] is True

    @pytest.mark.asyncio
    async def test_identity_update_label_on_resume(self, patch_identity_deps, mock_db, mock_redis, mock_raw_redis):
        """identity(name='X') updates label on existing resumed agent (lines 1246-1249, 1291-1294)."""
        from src.mcp_handlers.identity.handlers import handle_identity_adapter

        test_uuid = str(uuid.uuid4())
        mock_redis.get.return_value = {
            "agent_id": test_uuid,
            "display_agent_id": "Claude_20260207",
        }
        mock_db.get_identity.return_value = SimpleNamespace(identity_id="i1", metadata={})
        mock_db.get_agent_label.return_value = "OldName"
        mock_db.find_agent_by_label.return_value = None
        mock_db.update_agent_fields.return_value = True

        result = await handle_identity_adapter({
            "client_session_id": "label-update-test",
            "name": "NewName",
            "resume": True,
        })
        data = parse_result(result)

        assert data["success"] is True

    @pytest.mark.asyncio
    async def test_identity_persists_newly_created_agent(self, patch_identity_deps, mock_db, mock_redis):
        """
        When identity() creates a new agent, it MUST persist it before returning.

        Otherwise the continuity_token we emit references a UUID that only
        exists in-memory, and PATH 2.8 rebind fails with `agent not active`
        the next time the caller tries to resume. That failure mode produced
        the ghost identity proliferation that earlier fixes (718ccd3,
        d4d4370) were still papering over.

        Regression test for the "identity() is lazy" bug caught in dogfood
        on 2026-04-14.
        """
        from src.mcp_handlers.identity import handlers as identity_handlers

        # Fresh session — no prior identity. resolve_session_identity will
        # reach PATH 3 and mint a new UUID in-memory.
        mock_redis.get.return_value = None
        mock_db.get_session.return_value = None
        mock_db.get_identity.return_value = None
        mock_db.get_agent.return_value = None

        # Spy on ensure_agent_persisted so we can assert the handler calls it.
        spy = AsyncMock(return_value=True)
        with patch.object(identity_handlers, "ensure_agent_persisted", spy):
            result = await identity_handlers.handle_identity_adapter({
                "client_session_id": "test-fresh-identity-persist",
            })

        data = parse_result(result)
        assert data["success"] is True
        assert data["identity_status"] == "created"
        # The emitted token must reference an agent that was persisted.
        assert spy.await_count == 1, "ensure_agent_persisted must be called once for a fresh identity"
        call_args = spy.await_args
        persisted_uuid = call_args.args[0] if call_args.args else call_args.kwargs.get("agent_uuid")
        assert persisted_uuid == data["uuid"], (
            "persistence must happen for the same UUID returned to the caller — "
            "otherwise the continuity_token is a promise we can't keep"
        )

    @pytest.mark.asyncio
    async def test_identity_binds_returned_stable_client_session_id(self, patch_identity_deps, mock_db, mock_redis):
        """Fresh identity() must bind the stable client_session_id it returns."""
        from src.mcp_handlers.identity import handlers as identity_handlers

        mock_redis.get.return_value = None
        mock_db.get_session.return_value = None
        mock_db.get_identity.return_value = None
        mock_db.get_agent.return_value = None

        persist_spy = AsyncMock(return_value=True)
        bind_spy = AsyncMock(return_value={"bound": True})
        with patch.object(identity_handlers, "ensure_agent_persisted", persist_spy), \
             patch.object(identity_handlers, "_perform_session_bind", bind_spy):
            result = await identity_handlers.handle_identity_adapter({
                "client_session_id": "transport-session",
                "force_new": True,
            })

        data = parse_result(result)
        assert data["success"] is True
        assert data["client_session_id"] == f"agent-{data['uuid'][:12]}"
        bind_spy.assert_any_await(
            agent_uuid=data["uuid"],
            session_key=data["client_session_id"],
            display_agent_id=data["agent_id"],
            source="identity_stable_session",
        )

    @pytest.mark.asyncio
    async def test_identity_stable_bind_passes_the_ownership_check(self, patch_identity_deps, mock_db, mock_redis):
        """#2147: the helper now checks ownership itself. identity()'s stable
        bind hands it a key derived from the agent's own uuid, so it must
        still bind, through the REAL helper."""
        from src.mcp_handlers.identity import handlers as identity_handlers

        mock_redis.get.return_value = None
        mock_db.get_session.return_value = None
        mock_db.get_identity.return_value = None
        mock_db.get_agent.return_value = None

        real_bind = identity_handlers._perform_session_bind
        outcomes = []

        async def _observe(*args, **kwargs):
            outcome = await real_bind(*args, **kwargs)
            outcomes.append((kwargs.get("source"), outcome))
            return outcome

        with patch.object(identity_handlers, "ensure_agent_persisted", AsyncMock(return_value=True)), \
             patch.object(identity_handlers, "_perform_session_bind", _observe):
            result = await identity_handlers.handle_identity_adapter({
                "client_session_id": "transport-session",
                "force_new": True,
            })

        data = parse_result(result)
        assert data["success"] is True
        assert [source for source, _ in outcomes] == ["identity_stable_session"]
        assert outcomes[0][1]["bound"] is True
        assert "bind_refused" not in outcomes[0][1]

    @pytest.mark.asyncio
    async def test_identity_does_not_re_persist_existing_agent(self, patch_identity_deps, mock_db, mock_redis):
        """
        identity() for an already-persisted agent must not redundantly call
        ensure_agent_persisted — the agent is already in PG, and re-upsert
        would churn last_update timestamps without cause.
        """
        from src.mcp_handlers.identity import handlers as identity_handlers

        test_uuid = str(uuid.uuid4())
        mock_redis.get.return_value = {
            "agent_id": test_uuid,
            "display_agent_id": "Preexisting",
            "label": "Preexisting",
        }
        mock_db.get_identity.return_value = SimpleNamespace(
            identity_id="i1",
            metadata={"public_agent_id": "Preexisting"},
        )
        mock_db.get_agent_label.return_value = "Preexisting"
        mock_db.get_agent_status = AsyncMock(return_value="active")

        spy = AsyncMock(return_value=False)
        with patch.object(identity_handlers, "ensure_agent_persisted", spy):
            result = await identity_handlers.handle_identity_adapter({
                "client_session_id": "preexisting-session",
                "resume": True,
            })

        data = parse_result(result)
        assert data["success"] is True
        assert data["uuid"] == test_uuid
        assert spy.await_count == 0, "must not re-persist an already-resumed identity"

    # ------------------------------------------------------------------
    # PATH 0 characterization (UUID-direct resume, pre-refactor snapshot).
    # These lock in the fast-path / slow-path / error semantics so the
    # per-PATH extraction refactor stays behavior-preserving.
    # Part C gate (token ownership) is covered in test_identity_honesty_partc.py;
    # these tests use log-mode to exercise the resolution paths without
    # reconstructing tokens.
    # ------------------------------------------------------------------

    @pytest.mark.asyncio
    async def test_path0_monitor_cache_hit_skips_db(self, monkeypatch):
        """PATH 0 FAST: UUID in monitor cache returns source=monitor_cache without a DB call."""
        monkeypatch.setenv("UNITARES_IDENTITY_STRICT", "log")
        from src.mcp_handlers.identity import handlers as identity_handlers

        agent_uuid = "aaaaaaaa-1111-2222-3333-444444444444"
        fake_server = MagicMock(
            monitors={agent_uuid: MagicMock()},
            agent_metadata={},
        )
        db_spy = AsyncMock(return_value=True)
        status_spy = AsyncMock(return_value="active")

        with patch("src.mcp_handlers.shared.get_mcp_server", return_value=fake_server), \
             patch.object(identity_handlers, "_agent_exists_in_postgres", db_spy), \
             patch.object(identity_handlers, "_get_agent_status", status_spy):
            result = await identity_handlers.handle_identity_adapter({
                "agent_uuid": agent_uuid,
                "resume": True,
            })

        data = parse_result(result)
        assert data["success"] is True
        assert data["uuid"] == agent_uuid
        assert data.get("source") == "monitor_cache", (
            f"Monitor-cache hit must not hit DB; got source={data.get('source')!r}"
        )
        assert db_spy.await_count == 0, "Monitor-cache hit must not query _agent_exists_in_postgres"
        assert status_spy.await_count == 0, "Monitor-cache hit must not query _get_agent_status"

    @pytest.mark.asyncio
    async def test_path0_db_slow_path_when_not_in_monitors(self, monkeypatch):
        """PATH 0 slow path: UUID absent from monitors falls through to DB-backed verification."""
        monkeypatch.setenv("UNITARES_IDENTITY_STRICT", "log")
        from src.mcp_handlers.identity import handlers as identity_handlers

        agent_uuid = "bbbbbbbb-1111-2222-3333-444444444444"
        fake_server = MagicMock(monitors={}, agent_metadata={})
        db_spy = AsyncMock(return_value=True)
        status_spy = AsyncMock(return_value="active")
        meta_spy = AsyncMock(return_value="Slow_Path_Agent")
        label_spy = AsyncMock(return_value="SlowPathLabel")
        cache_spy = AsyncMock()

        with patch("src.mcp_handlers.shared.get_mcp_server", return_value=fake_server), \
             patch.object(identity_handlers, "_agent_exists_in_postgres", db_spy), \
             patch.object(identity_handlers, "_get_agent_status", status_spy), \
             patch.object(identity_handlers, "_get_agent_id_from_metadata", meta_spy), \
             patch.object(identity_handlers, "_get_agent_label", label_spy), \
             patch.object(identity_handlers, "_cache_session", cache_spy):
            result = await identity_handlers.handle_identity_adapter({
                "agent_uuid": agent_uuid,
                "resume": True,
            })

        data = parse_result(result)
        assert data["success"] is True
        assert data["uuid"] == agent_uuid
        assert data.get("resumed") is True
        assert data.get("resumed_by_uuid") is True
        assert data.get("source") != "monitor_cache", "Slow path must not claim monitor_cache"
        assert db_spy.await_count == 1, "Slow path must verify existence in DB"
        assert status_spy.await_count == 1, "Slow path must verify agent is active"

    @pytest.mark.asyncio
    async def test_path0_uuid_not_found_returns_error(self, monkeypatch):
        """PATH 0 slow path: UUID absent from DB returns uuid_not_found error (no ghost creation)."""
        monkeypatch.setenv("UNITARES_IDENTITY_STRICT", "log")
        from src.mcp_handlers.identity import handlers as identity_handlers

        agent_uuid = "cccccccc-1111-2222-3333-444444444444"
        fake_server = MagicMock(monitors={}, agent_metadata={})

        with patch("src.mcp_handlers.shared.get_mcp_server", return_value=fake_server), \
             patch.object(identity_handlers, "_agent_exists_in_postgres", AsyncMock(return_value=False)):
            result = await identity_handlers.handle_identity_adapter({
                "agent_uuid": agent_uuid,
                "resume": True,
            })

        data = parse_result(result)
        assert data.get("success") is False
        assert data.get("error_code") == "UUID_NOT_FOUND" or "not found" in (data.get("error") or "").lower()
        recovery = data.get("recovery") or {}
        assert recovery.get("reason") == "uuid_not_found"
        assert recovery.get("agent_uuid") == agent_uuid

    @pytest.mark.asyncio
    async def test_path0_uuid_not_active_returns_error(self, monkeypatch):
        """PATH 0 slow path: UUID in DB but status != active returns error (no silent archive resume)."""
        monkeypatch.setenv("UNITARES_IDENTITY_STRICT", "log")
        from src.mcp_handlers.identity import handlers as identity_handlers

        agent_uuid = "dddddddd-1111-2222-3333-444444444444"
        fake_server = MagicMock(monitors={}, agent_metadata={})

        with patch("src.mcp_handlers.shared.get_mcp_server", return_value=fake_server), \
             patch.object(identity_handlers, "_agent_exists_in_postgres", AsyncMock(return_value=True)), \
             patch.object(identity_handlers, "_get_agent_status", AsyncMock(return_value="archived")):
            result = await identity_handlers.handle_identity_adapter({
                "agent_uuid": agent_uuid,
                "resume": True,
            })

        data = parse_result(result)
        assert data.get("success") is False
        assert "not active" in (data.get("error") or "").lower()
        recovery = data.get("recovery") or {}
        assert recovery.get("reason") == "uuid_not_found"
        assert recovery.get("status") == "archived"

    @pytest.mark.asyncio
    async def test_resume_failed_branch_returns_error(self, patch_identity_deps, mock_db, mock_redis):
        """resolve_session_identity returning resume_failed must propagate as explicit error, not silent fork."""
        from src.mcp_handlers.identity import handlers as identity_handlers

        fake_token_uuid = "eeeeeeee-1111-2222-3333-444444444444"

        async def _fake_resolve(session_key, persist, resume, token_agent_uuid=None):
            return {
                "resume_failed": True,
                "message": "agent_not_active",
                "token_agent_uuid": fake_token_uuid,
            }

        with patch.object(identity_handlers, "resolve_session_identity", side_effect=_fake_resolve):
            result = await identity_handlers.handle_identity_adapter({
                "client_session_id": "resume-failed-test",
                "resume": True,
            })

        data = parse_result(result)
        assert data.get("success") is False
        assert "agent_not_active" in (data.get("error") or "") or "resume" in (data.get("error") or "").lower()
        recovery = data.get("recovery") or {}
        assert recovery.get("reason") == "resume_failed"
        assert recovery.get("token_agent_uuid") == fake_token_uuid

    # ------------------------------------------------------------------
    # Post-refactor coverage gaps (KG 2026-04-19T02:22:37).
    # Branch 7: Part C gate rejects a token whose `aid` claim does not
    # match the requested agent_uuid (the "wrong owner" case, distinct
    # from the bare-UUID case already covered in Part C tests).
    # Branch 22: parent_agent_id / spawn_reason flow from adapter args
    # into ensure_agent_persisted on the create path.
    # ------------------------------------------------------------------

    @pytest.mark.asyncio
    async def test_path0_partc_mismatched_token_strict_rejects(self, monkeypatch):
        """Part C: token minted for uuid-A cannot authorize agent_uuid=uuid-B (strict mode).

        The bare-UUID case is covered by test_identity_honesty_partc.py. This
        locks in the mismatched-token case: a caller who holds a valid token
        for their own UUID cannot use it to resurrect someone else's UUID.
        Same invariant (#4: UUIDs are not lookup keys in disguise), distinct
        code path (_partc_owned fails because token_aid != _direct_uuid, not
        because token is absent).
        """
        monkeypatch.setenv("UNITARES_IDENTITY_STRICT", "strict")
        monkeypatch.setenv("UNITARES_CONTINUITY_TOKEN_SECRET", "test-secret-mismatch")

        from src.mcp_handlers.identity.session import create_continuity_token
        from src.mcp_handlers.identity.handlers import handle_identity_adapter

        uuid_legitimate = "aaaaaaaa-0000-1111-2222-333333333333"
        uuid_victim     = "bbbbbbbb-0000-1111-2222-333333333333"

        # Token honestly minted for uuid_legitimate.
        token = create_continuity_token(uuid_legitimate, "test-session")
        assert token is not None, "token creation prerequisite"

        fake_server = MagicMock(monitors={}, agent_metadata={})
        with patch("src.mcp_handlers.shared.get_mcp_server", return_value=fake_server):
            result = await handle_identity_adapter({
                "agent_uuid": uuid_victim,       # trying to resume someone else's UUID
                "continuity_token": token,        # with a token we legitimately hold
                "resume": True,
            })

        data = parse_result(result)
        assert data.get("success") is False, (
            f"Strict mode must reject mismatched-owner tokens. Got: {data}"
        )
        recovery = data.get("recovery") or {}
        assert recovery.get("reason") == "bare_uuid_resume_denied", (
            f"Expected bare_uuid_resume_denied for mismatched-owner case; got {recovery!r}"
        )
        assert recovery.get("agent_uuid") == uuid_victim

    @pytest.mark.asyncio
    async def test_identity_forwards_parent_and_spawn_reason_to_persist(
        self, patch_identity_deps, mock_db, mock_redis,
    ):
        """identity(parent_agent_id=..., spawn_reason=...) must forward to ensure_agent_persisted.

        Subagent / spawned-agent lineage depends on this — if the forwarding
        breaks, lineage drops silently and new identities land as root agents
        in core.identities instead of carrying a parent link. No test
        currently exercises this path through the adapter; coverage gap
        tracked in KG 2026-04-19T02:22:37 (Branch 22).
        """
        from src.mcp_handlers.identity import handlers as identity_handlers

        mock_redis.get.return_value = None
        mock_db.get_session.return_value = None
        mock_db.get_identity.return_value = None
        mock_db.get_agent.return_value = None

        parent_uuid = "11111111-2222-3333-4444-555555555555"
        spawn_reason = "subagent"

        spy = AsyncMock(return_value=True)
        with patch.object(identity_handlers, "ensure_agent_persisted", spy):
            result = await identity_handlers.handle_identity_adapter({
                "client_session_id": "lineage-forward-test",
                "parent_agent_id": parent_uuid,
                "spawn_reason": spawn_reason,
            })

        data = parse_result(result)
        assert data["success"] is True
        assert data["identity_status"] == "created"
        assert spy.await_count == 1, "ensure_agent_persisted must be called for a fresh identity"

        call = spy.await_args
        kwargs = call.kwargs or {}
        assert kwargs.get("parent_agent_id") == parent_uuid, (
            f"parent_agent_id must forward through the adapter; got {kwargs!r}"
        )
        assert kwargs.get("spawn_reason") == spawn_reason, (
            f"spawn_reason must forward through the adapter; got {kwargs!r}"
        )


# ============================================================================
# handle_onboard_v2 - full flow (lines 1480-1857)
# ============================================================================

class TestHandleOnboardV2:

    @pytest.fixture
    def patch_onboard_deps(self, mock_db, mock_redis, mock_raw_redis):
        """Patch all deps for handle_onboard_v2 tests."""
        async def _get_raw():
            return mock_raw_redis

        def _discard_task(coro, **kwargs):
            try:
                coro.close()
            except Exception:
                pass
            task = MagicMock()
            task.cancel = MagicMock()
            return task

        mock_server = MagicMock()
        mock_server.agent_metadata = {}

        with patch("src.mcp_handlers.identity.persistence._redis_cache", None), \
             patch("src.cache.get_session_cache", return_value=mock_redis), \
             patch("src.mcp_handlers.identity.handlers.get_db", return_value=mock_db), \
             patch("src.mcp_handlers.identity.resolution.get_db", return_value=mock_db), \
             patch("src.mcp_handlers.identity.persistence.get_db", return_value=mock_db), \
             patch("src.cache.redis_client.get_redis", new=_get_raw), \
             patch("src.mcp_handlers.context.get_mcp_session_id", return_value=None), \
             patch("src.mcp_handlers.context.get_context_session_key", return_value="test-ctx-key"), \
             patch("src.mcp_handlers.context.get_context_agent_id", return_value=None), \
             patch("src.mcp_handlers.context.get_context_client_hint", return_value="test"), \
             patch("src.mcp_handlers.context.update_context_agent_id"), \
             patch("asyncio.create_task", side_effect=_discard_task), \
             patch("src.mcp_handlers.shared.get_mcp_server", return_value=mock_server), \
             patch("src.mcp_handlers.identity.shared._register_uuid_prefix"):
            yield mock_server

    @pytest.mark.legacy_identity_defaults
    @pytest.mark.asyncio
    async def test_basic_onboard_new_agent(self, patch_onboard_deps, mock_db, mock_redis):
        """Basic onboard() creates a new agent."""
        from src.mcp_handlers.identity.handlers import handle_onboard_v2

        mock_redis.get.return_value = None
        mock_db.get_session.return_value = None
        mock_db.find_agent_by_label.return_value = None
        # For ensure_agent_persisted
        mock_db.get_identity.side_effect = [
            None,  # resolve_session_identity PG lookup
            None,  # ensure_agent_persisted check
            SimpleNamespace(identity_id="new-ident", metadata={}),  # after upsert
            SimpleNamespace(
                identity_id="new-ident",
                metadata={
                    "onboard_origin": "harness_backstop",
                    "onboard_origin_basis": "explicit_argument",
                },
            ),  # response reads durable provenance
        ]

        result = await handle_onboard_v2({
            "client_session_id": "onboard-new",
            "onboard_origin": "harness_backstop",
        })
        data = parse_result(result)

        # #734: onboard now defaults to response_mode="minimal" — a lean
        # envelope with a single identity_assurance block and no nested
        # ontology / descriptive extras.
        assert data["success"] is True
        assert data["is_new"] is True
        assert data["identity_resolution_outcome"] == "minted_after_resume_miss"
        assert data["response_mode"] == "minimal"
        assert "uuid" in data
        assert "client_session_id" in data
        assert "identity_assurance" in data
        assert "next_step" in data
        assert data["onboard_origin"] == "harness_backstop"
        assert data["onboard_origin_basis"] == "explicit_argument"
        identity_writes = [
            call.kwargs["metadata"]
            for call in mock_db.upsert_identity.await_args_list
            if call.kwargs.get("metadata", {}).get("source") == "lazy_creation"
        ]
        assert len(identity_writes) == 1
        assert identity_writes[0]["onboard_origin"] == "harness_backstop"
        assert identity_writes[0]["onboard_origin_basis"] == "explicit_argument"
        # Descriptive ontology + extras moved behind response_mode="full".
        assert "identity_context" not in data
        assert "session_resolution_source" not in data
        assert "continuity_token_supported" not in data
        assert "date_context" not in data
        # next_calls, session_continuity, workflow are verbose/full-only.
        assert "next_calls" not in data
        assert "session_continuity" not in data
        assert "workflow" not in data
        assert "what_this_does" not in data

    @staticmethod
    def _fresh_mint_db(mock_db, mock_redis):
        mock_redis.get.return_value = None
        mock_db.get_session.return_value = None
        mock_db.find_agent_by_label.return_value = None
        mock_db.get_identity.side_effect = [
            None,
            None,
            SimpleNamespace(identity_id="new-ident", metadata={}),
            SimpleNamespace(identity_id="new-ident", metadata={}),
        ]

    @pytest.mark.legacy_identity_defaults
    @pytest.mark.asyncio
    async def test_onboard_records_declared_host_session_on_fresh_identity(
        self, patch_onboard_deps, mock_db, mock_redis
    ):
        from src.mcp_handlers.identity.handlers import handle_onboard_v2

        self._fresh_mint_db(mock_db, mock_redis)
        result = await handle_onboard_v2({
            "client_session_id": "onboard-host-session",
            "onboard_origin": "harness_backstop",
            "host_session": {
                "harness": "claude-code",
                "session_id": "36fb66eb-7f82-41e8-a965-b91dbf03039f",
                "workspace": "/srv/work/project",
            },
        })
        data = parse_result(result)

        assert data["success"] is True and data["is_new"] is True
        writes = [
            call.args[1]["host_session"]
            for call in mock_db.update_identity_metadata.await_args_list
            if "host_session" in call.args[1]
        ]
        assert len(writes) == 1
        assert writes[0]["harness"] == "claude-code"
        assert writes[0]["session_id"] == "36fb66eb-7f82-41e8-a965-b91dbf03039f"
        assert writes[0]["workspace"] == "/srv/work/project"
        assert writes[0]["source"] == "caller_declared"

    @pytest.mark.legacy_identity_defaults
    @pytest.mark.asyncio
    async def test_onboard_ignores_malformed_host_session(
        self, patch_onboard_deps, mock_db, mock_redis
    ):
        from src.mcp_handlers.identity.handlers import handle_onboard_v2

        self._fresh_mint_db(mock_db, mock_redis)
        result = await handle_onboard_v2({
            "client_session_id": "onboard-bad-host-session",
            "host_session": {"harness": "claude-code", "session_id": "x; rm -rf /"},
        })
        data = parse_result(result)

        assert data["success"] is True and data["is_new"] is True
        assert not any(
            "host_session" in call.args[1]
            for call in mock_db.update_identity_metadata.await_args_list
        )

    # --- harness onboarding policy (src.identity.harness_onboarding) ---

    @pytest.mark.legacy_identity_defaults
    @pytest.mark.asyncio
    @pytest.mark.parametrize("arguments", [
        # The harness backstop asks outright for a new identity.
        {"force_new": True, "onboard_origin": "harness_backstop"},
        {"resume": False},
        # An orchestrated resume that finds nothing to resume.
        {"client_session_id": "agent:/thread-4242", "orchestrated": True,
         "onboard_origin": "orchestrated_resume"},
        {},
    ])
    async def test_agent_only_server_creates_nothing_for_a_harness_request(
        self, patch_onboard_deps, mock_db, mock_redis, monkeypatch, arguments
    ):
        from src.mcp_handlers.identity.handlers import handle_onboard_v2

        monkeypatch.setenv("UNITARES_HARNESS_ONBOARDING", "agent_only")
        self._fresh_mint_db(mock_db, mock_redis)
        result = await handle_onboard_v2({
            "client_session_id": "harness-declined", **arguments, "harness_request": True,
        })
        data = parse_result(result)

        assert data["refused"] is True
        assert data["status"] == "harness_onboarding_declined"
        assert "uuid" not in data and "agent_uuid" not in data
        mock_db.upsert_identity.assert_not_awaited()
        mock_db.upsert_agent.assert_not_awaited()
        mock_db.update_identity_metadata.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("arguments", [
        {"harness_request": True},
        {"harness_request": True, "resume": False},
        {"harness_request": True, "onboard_origin": "orchestrated_resume"},
    ])
    async def test_strict_server_tells_a_harness_it_is_declined_not_to_force_new(
        self, patch_onboard_deps, mock_db, mock_redis, monkeypatch, arguments
    ):
        """Under strict identity, the shipped default, a bare call is refused
        with advice to retry with force_new=true. For a harness on an
        agent_only server that advice leads straight to a decline, so it is
        told the decline."""
        from src.mcp_handlers.identity.handlers import handle_onboard_v2

        monkeypatch.setenv("UNITARES_HARNESS_ONBOARDING", "agent_only")
        self._fresh_mint_db(mock_db, mock_redis)
        data = parse_result(await handle_onboard_v2(dict(arguments)))

        assert data["status"] == "harness_onboarding_declined"
        mock_db.upsert_identity.assert_not_awaited()
        mock_db.upsert_agent.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_strict_refusal_is_unchanged_on_a_welcoming_server(
        self, patch_onboard_deps, mock_db, mock_redis, monkeypatch
    ):
        from src.mcp_handlers.identity.handlers import handle_onboard_v2

        monkeypatch.setenv("UNITARES_HARNESS_ONBOARDING", "welcome")
        self._fresh_mint_db(mock_db, mock_redis)
        data = parse_result(await handle_onboard_v2({"harness_request": True}))
        assert data["status"] == "lineage_declaration_required"

    @pytest.mark.legacy_identity_defaults
    @pytest.mark.asyncio
    async def test_agent_only_declines_an_identity_the_resolver_minted_on_a_lookup_error(
        self, patch_onboard_deps, mock_db, mock_redis, monkeypatch
    ):
        """A database error on the session lookup makes the resolver return a
        new in-memory identity without reporting a miss. The decline must
        still happen, nothing may be persisted, and the session entry the
        resolver cached for it must go, or the next call would resume it."""
        from src.mcp_handlers.identity import handlers as identity_handlers
        from src.mcp_handlers.identity.shared import _session_identities

        monkeypatch.setenv("UNITARES_HARNESS_ONBOARDING", "agent_only")
        minted = str(uuid.uuid4())
        key = "agent:/thread-lookup-error"

        async def fake_resolve(session_key, **kwargs):
            _session_identities[session_key] = {"bound_agent_id": minted}
            return {
                "agent_uuid": minted, "agent_id": "Claude_20261121",
                "created": True, "persisted": False, "source": "memory_only",
            }

        monkeypatch.setattr(identity_handlers, "resolve_session_identity", fake_resolve)
        try:
            data = parse_result(await identity_handlers.handle_onboard_v2({
                "client_session_id": key, "harness_request": True, "orchestrated": True,
            }))
            assert data["status"] == "harness_onboarding_declined"
            assert "uuid" not in data
            mock_db.upsert_identity.assert_not_awaited()
            mock_db.upsert_agent.assert_not_awaited()
            assert not any(
                isinstance(held, dict) and held.get("bound_agent_id") == minted
                for held in _session_identities.values()
            )
        finally:
            for stale in [k for k, v in _session_identities.items()
                          if isinstance(v, dict) and v.get("bound_agent_id") == minted]:
                _session_identities.pop(stale, None)

    @pytest.mark.asyncio
    async def test_a_stalled_cache_does_not_cost_the_decline(self, monkeypatch):
        """Dropping the cached session is best effort. A cache that never
        answers is given up on, and the caller still gets its decline."""
        import asyncio as _asyncio
        from src.mcp_handlers.identity import handlers as identity_handlers

        class _Stalled:
            async def get(self, key):
                await _asyncio.sleep(30)

            async def unbind(self, key):
                await _asyncio.sleep(30)

        from src.mcp_handlers.identity.shared import _session_identities, make_client_session_id

        monkeypatch.setattr("src.mcp_handlers.identity.persistence._REDIS_WRITE_TIMEOUT", 0.05)
        monkeypatch.setattr("src.cache.get_session_cache", lambda: _Stalled())
        minted = str(uuid.uuid4())
        keys = ["agent:/thread-stalled", make_client_session_id(minted)]
        for key in keys:
            _session_identities[key] = {"bound_agent_id": minted}
        try:
            await _asyncio.wait_for(
                identity_handlers._forget_unpersisted_identity(minted, keys[0]), timeout=2,
            )
            # Both in-process entries are gone whichever key the cache stalled on.
            assert not any(key in _session_identities for key in keys)
        finally:
            for key in keys:
                _session_identities.pop(key, None)

    @pytest.mark.asyncio
    async def test_forgetting_a_declined_identity_leaves_other_identities_alone(self, monkeypatch):
        from src.mcp_handlers.identity import handlers as identity_handlers
        from src.mcp_handlers.identity.shared import _session_identities

        unbound = []

        class _Cache:
            async def get(self, key):
                return {"agent_id": "someone-else"}

            async def unbind(self, key):
                unbound.append(key)

        monkeypatch.setattr("src.cache.get_session_cache", lambda: _Cache())
        key = "agent:/thread-shared"
        _session_identities[key] = {"bound_agent_id": "someone-else"}
        try:
            await identity_handlers._forget_unpersisted_identity(str(uuid.uuid4()), key)
            assert _session_identities[key] == {"bound_agent_id": "someone-else"}
            assert unbound == []
        finally:
            _session_identities.pop(key, None)

    @pytest.mark.asyncio
    async def test_agent_only_server_still_resumes_an_identity_for_a_harness(
        self, patch_onboard_deps, mock_db, mock_redis, mock_raw_redis, monkeypatch
    ):
        """Resuming creates nothing, so the policy has nothing to decline. A
        conversation the agent bound itself keeps its identity when a later
        turn's hook resumes it."""
        from src.mcp_handlers.identity.handlers import handle_onboard_v2

        monkeypatch.setenv("UNITARES_HARNESS_ONBOARDING", "agent_only")
        existing_uuid = str(uuid.uuid4())
        mock_redis.get.return_value = {
            "agent_id": existing_uuid,
            "display_agent_id": "Claude_20260207",
        }
        mock_db.get_identity.return_value = SimpleNamespace(
            identity_id="i1", metadata={"agent_id": "Claude_20260207"},
        )
        mock_db.get_agent_label.return_value = "ExistingAgent"
        mock_db.get_agent_status = AsyncMock(return_value="active")
        mock_db.create_session = AsyncMock()

        result = await handle_onboard_v2({
            "client_session_id": "onboard-resume", "harness_request": True,
            "onboard_origin": "orchestrated_resume",
        })
        data = parse_result(result)

        assert data["success"] is True and data["is_new"] is False
        assert data["uuid"] == existing_uuid
        assert "refused" not in data

    @pytest.mark.legacy_identity_defaults
    @pytest.mark.asyncio
    @pytest.mark.parametrize("policy", ["welcome", None])
    async def test_welcoming_server_creates_the_identity_a_harness_asks_for(
        self, patch_onboard_deps, mock_db, mock_redis, monkeypatch, policy
    ):
        from src.mcp_handlers.identity.handlers import handle_onboard_v2

        monkeypatch.delenv("UNITARES_MCP_HOST", raising=False)
        monkeypatch.delenv("UNITARES_BIND_ALL_INTERFACES", raising=False)
        if policy is None:
            monkeypatch.delenv("UNITARES_HARNESS_ONBOARDING", raising=False)
        else:
            monkeypatch.setenv("UNITARES_HARNESS_ONBOARDING", policy)
        self._fresh_mint_db(mock_db, mock_redis)
        result = await handle_onboard_v2({
            "client_session_id": "harness-welcome", "force_new": True,
            "harness_request": True, "onboard_origin": "harness_backstop",
        })
        data = parse_result(result)

        assert data["success"] is True and data["is_new"] is True
        assert "refused" not in data
        # The control for the decline test: a mint does reach these writes.
        mock_db.upsert_agent.assert_awaited()

    @pytest.mark.legacy_identity_defaults
    @pytest.mark.asyncio
    @pytest.mark.parametrize("arguments", [
        {},
        {"force_new": True},
        # The label alone is description. It does not ask for the policy.
        {"force_new": True, "onboard_origin": "harness_backstop"},
        {"harness_request": False, "force_new": True},
    ])
    async def test_agent_only_server_still_serves_a_call_that_is_not_a_harness_request(
        self, patch_onboard_deps, mock_db, mock_redis, monkeypatch, arguments
    ):
        from src.mcp_handlers.identity.handlers import handle_onboard_v2

        monkeypatch.setenv("UNITARES_HARNESS_ONBOARDING", "agent_only")
        self._fresh_mint_db(mock_db, mock_redis)
        result = await handle_onboard_v2({"client_session_id": "agent-claims", **arguments})
        data = parse_result(result)

        assert data["success"] is True and data["is_new"] is True
        assert "refused" not in data

    @pytest.mark.legacy_identity_defaults
    @pytest.mark.asyncio
    async def test_exposed_server_declines_a_harness_request_by_default(
        self, patch_onboard_deps, mock_db, mock_redis, monkeypatch
    ):
        from src.mcp_handlers.identity.handlers import handle_onboard_v2

        monkeypatch.delenv("UNITARES_HARNESS_ONBOARDING", raising=False)
        monkeypatch.setenv("UNITARES_BIND_ALL_INTERFACES", "1")
        self._fresh_mint_db(mock_db, mock_redis)
        result = await handle_onboard_v2({
            "client_session_id": "harness-exposed", "force_new": True, "harness_request": True,
        })
        assert parse_result(result)["status"] == "harness_onboarding_declined"

    @pytest.mark.legacy_identity_defaults
    @pytest.mark.asyncio
    async def test_onboard_records_spawned_under_as_context_and_never_as_a_parent(
        self, patch_onboard_deps, mock_db, mock_redis
    ):
        from src.mcp_handlers.identity.handlers import handle_onboard_v2

        self._fresh_mint_db(mock_db, mock_redis)
        result = await handle_onboard_v2({
            "client_session_id": "nested-helper", "force_new": True,
            "harness_request": True, "onboard_origin": "harness_backstop",
            "spawned_under": {"anchor": "agent:/thread-4242"},
        })
        data = parse_result(result)

        assert data["success"] is True and data["is_new"] is True
        writes = [
            call.args[1]["spawned_under"]
            for call in mock_db.update_identity_metadata.await_args_list
            if "spawned_under" in call.args[1]
        ]
        assert len(writes) == 1
        assert writes[0]["anchor"] == "agent:/thread-4242"
        assert writes[0]["is_lineage"] is False
        assert writes[0]["source"] == "caller_declared"
        # Context is not lineage: no parent is recorded or reported for it.
        assert not data.get("parent_agent_id")
        for call in mock_db.upsert_agent.await_args_list:
            assert not call.kwargs.get("parent_agent_id")

    @pytest.mark.legacy_identity_defaults
    @pytest.mark.asyncio
    @pytest.mark.parametrize("declared", [
        {"anchor": "not an anchor"},
        {"anchor": "agent:/thread-1", "parent_agent_id": "11111111-2222-4333-8444-555555555555"},
        "agent:/thread-1",
    ])
    async def test_onboard_ignores_malformed_spawned_under(
        self, patch_onboard_deps, mock_db, mock_redis, declared
    ):
        from src.mcp_handlers.identity.handlers import handle_onboard_v2

        self._fresh_mint_db(mock_db, mock_redis)
        result = await handle_onboard_v2({
            "client_session_id": "nested-bad", "spawned_under": declared,
        })
        data = parse_result(result)

        assert data["success"] is True and data["is_new"] is True
        assert not any(
            "spawned_under" in call.args[1]
            for call in mock_db.update_identity_metadata.await_args_list
        )

    @pytest.mark.legacy_identity_defaults
    @pytest.mark.asyncio
    async def test_onboard_stable_bind_passes_the_ownership_check(self, patch_onboard_deps, mock_db, mock_redis):
        """#2147: the helper now checks ownership itself. onboard()'s stable
        bind hands it a key derived from the new agent's own uuid, so it must
        still bind, through the REAL helper. This site awaits the helper bare,
        so a raise here would have failed the whole onboard."""
        from src.mcp_handlers.identity import handlers as identity_handlers

        mock_redis.get.return_value = None
        mock_db.get_session.return_value = None
        mock_db.find_agent_by_label.return_value = None
        mock_db.get_identity.return_value = SimpleNamespace(identity_id="new-ident", metadata={})

        real_bind = identity_handlers._perform_session_bind
        outcomes = []

        async def _observe(*args, **kwargs):
            outcome = await real_bind(*args, **kwargs)
            outcomes.append((kwargs.get("source"), outcome))
            return outcome

        with patch.object(identity_handlers, "_perform_session_bind", _observe):
            result = await identity_handlers.handle_onboard_v2({"client_session_id": "onboard-new"})

        data = parse_result(result)
        assert data["success"] is True
        assert [source for source, _ in outcomes] == ["onboard_stable_session"]
        assert outcomes[0][1]["bound"] is True
        assert "bind_refused" not in outcomes[0][1]

    @pytest.mark.legacy_identity_defaults
    @pytest.mark.asyncio
    async def test_onboard_schedules_presence_lease(
        self, patch_onboard_deps, mock_db, mock_redis
    ):
        """Successful onboard acquires agent:/ presence before first check-in."""
        from src.mcp_handlers.identity import handlers as h

        mock_redis.get.return_value = None
        mock_db.get_session.return_value = None
        mock_db.find_agent_by_label.return_value = None
        mock_db.get_identity.side_effect = [
            None,
            None,
            SimpleNamespace(identity_id="new-ident", metadata={}),
        ]

        with patch(
            "src.mcp_handlers.identity.agent_presence_lease.schedule_agent_presence_heartbeat"
        ) as schedule_mock:
            result = await h.handle_onboard_v2({"client_session_id": "onboard-lease"})

        data = parse_result(result)
        assert data["success"] is True
        schedule_mock.assert_called_once_with(data["uuid"], data["client_session_id"])

    @pytest.mark.legacy_identity_defaults
    @pytest.mark.asyncio
    async def test_onboard_full_mode_restores_descriptive_envelope(
        self, patch_onboard_deps, mock_db, mock_redis
    ):
        """response_mode='full' returns the complete identity ontology and the
        descriptive fields that minimal (the default) drops."""
        from src.mcp_handlers.identity.handlers import handle_onboard_v2

        mock_redis.get.return_value = None
        mock_db.get_session.return_value = None
        mock_db.find_agent_by_label.return_value = None
        mock_db.get_identity.side_effect = [
            None,
            None,
            SimpleNamespace(identity_id="new-ident", metadata={}),
        ]

        result = await handle_onboard_v2(
            {"client_session_id": "onboard-full", "response_mode": "full"}
        )
        data = parse_result(result)

        assert data["success"] is True
        assert "response_mode" not in data  # full mode does not stamp the key
        assert "identity_context" in data
        assert "identity_assurance" in data
        assert "session_resolution_source" in data
        assert "continuity_token_supported" in data
        assert "date_context" in data

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "spawn_reason",
        ["subagent", "dialectic_reviewer", "dispatch"],
    )
    async def test_dispatched_child_onboard_passes_if_absent_to_pin(
        self,
        patch_onboard_deps,
        mock_db,
        mock_redis,
        spawn_reason,
    ):
        """Every dispatched-child reason must use the NX pin write."""
        from src.mcp_handlers.identity import handlers as h

        mock_redis.get.return_value = None
        mock_db.get_session.return_value = None
        mock_db.find_agent_by_label.return_value = None
        mock_db.get_identity.side_effect = [
            None, None, SimpleNamespace(identity_id="ni", metadata={}),
        ]

        pin_mock = AsyncMock(return_value=True)
        with patch.object(h, "set_onboard_pin", pin_mock):
            result = await h.handle_onboard_v2({
                "client_session_id": f"onboard-{spawn_reason}-wiring",
                "force_new": True,
                "spawn_reason": spawn_reason,
            })
        data = parse_result(result)
        assert data["success"] is True
        pin_mock.assert_awaited_once()
        assert pin_mock.await_args.kwargs.get("if_absent") is True

    @pytest.mark.asyncio
    async def test_driver_onboard_passes_if_absent_false(self, patch_onboard_deps, mock_db, mock_redis):
        """new_session (and absent) spawn reasons keep last-writer-wins."""
        from src.mcp_handlers.identity import handlers as h

        mock_redis.get.return_value = None
        mock_db.get_session.return_value = None
        mock_db.find_agent_by_label.return_value = None
        mock_db.get_identity.side_effect = [
            None, None, SimpleNamespace(identity_id="ni", metadata={}),
        ]

        pin_mock = AsyncMock(return_value=True)
        with patch.object(h, "set_onboard_pin", pin_mock):
            result = await h.handle_onboard_v2({
                "client_session_id": "onboard-driver-wiring",
                "force_new": True,
                "spawn_reason": "new_session",
            })
        data = parse_result(result)
        assert data["success"] is True
        pin_mock.assert_awaited_once()
        assert pin_mock.await_args.kwargs.get("if_absent") is False

    @pytest.mark.asyncio
    async def test_driver_succession_without_declared_dispatch_replaces_pin(
        self, patch_onboard_deps, mock_db, mock_redis
    ):
        """A parent and prior thread nodes do not declare a dispatch.

        With spawn_reason omitted, the descriptive default is new_session.
        The NX gate keys on explicit dispatch, so this driver takes the pin
        (if_absent=False) instead of being locked behind its dead
        predecessor's still-live pin (council block, PR #604).
        """
        from src.mcp_handlers.identity import handlers as h

        mock_redis.get.return_value = None
        mock_db.get_session.return_value = None
        mock_db.find_agent_by_label.return_value = None
        mock_db.get_identity.side_effect = [
            None, None, SimpleNamespace(identity_id="ni", metadata={}),
        ]
        # Charitable lineage path: parent has no class tag.
        mock_db.read_class_tag = AsyncMock(return_value=None)
        # Existing thread nodes still do not establish a dispatch.
        mock_db.get_thread_nodes.return_value = [
            {"agent_uuid": "dead-predecessor", "position": 1},
        ]

        pin_mock = AsyncMock(return_value=True)
        with patch.object(h, "set_onboard_pin", pin_mock):
            result = await h.handle_onboard_v2({
                "client_session_id": "onboard-succession-wiring",
                "force_new": True,
                "parent_agent_id": "11111111-2222-3333-4444-555555555555",
                # Omitted reason must not acquire a dispatch-only exemption.
            })
        data = parse_result(result)
        assert data["success"] is True
        pin_mock.assert_awaited_once()
        assert pin_mock.await_args.kwargs.get("if_absent") is False

    @pytest.mark.legacy_identity_defaults
    @pytest.mark.asyncio
    async def test_arg_less_onboard_gates_to_fresh_per_v2_ontology(self, patch_onboard_deps, mock_db, mock_redis, caplog):
        """S13: arg-less onboard() with no proof signal mints fresh per v2 ontology.

        Per identity.md §"Layered taxonomy of continuity", a fresh process-instance
        with no proof signal (no continuity_token, agent_uuid, agent_id,
        client_session_id, or name) mints fresh. The v2 gate at handle_onboard_v2
        entry flips force_new=True and emits a [FRESH_INSTANCE] log line.
        """
        import logging
        from src.mcp_handlers.identity.handlers import handle_onboard_v2

        mock_redis.get.return_value = None
        mock_db.get_session.return_value = None
        mock_db.find_agent_by_label.return_value = None
        mock_db.get_identity.side_effect = [
            None,
            None,
            SimpleNamespace(identity_id="new-ident", metadata={}),
        ]

        with caplog.at_level(logging.INFO, logger="src.mcp_handlers.identity.handlers"):
            result = await handle_onboard_v2({})

        data = parse_result(result)
        assert data["success"] is True
        assert data["is_new"] is True
        assert any(
            "[FRESH_INSTANCE]" in record.getMessage() for record in caplog.records
        ), "v2 gate should emit [FRESH_INSTANCE] log line for arg-less onboard()"

    @pytest.mark.asyncio
    async def test_arg_less_identity_gates_to_fresh_per_v2_ontology(self, patch_onboard_deps, mock_db, mock_redis, caplog):
        """S13 (2026-04-25): arg-less identity() with no proof signal mints fresh.

        Mirror of test_arg_less_onboard_gates_to_fresh — handle_identity_adapter
        gained a v2 gate analogous to handle_onboard_v2's so identity() also
        short-circuits to fresh-mint instead of silently re-binding via the
        IP:UA pin path. [FRESH_INSTANCE] log line confirms gate fired.
        """
        import logging
        from src.mcp_handlers.identity.handlers import handle_identity_adapter

        mock_redis.get.return_value = None
        mock_db.get_session.return_value = None
        mock_db.find_agent_by_label.return_value = None
        mock_db.get_identity.side_effect = [
            None,
            None,
            SimpleNamespace(identity_id="new-ident-v2", metadata={}),
        ]

        with caplog.at_level(logging.INFO, logger="src.mcp_handlers.identity.handlers"):
            await handle_identity_adapter({})

        assert any(
            "[FRESH_INSTANCE]" in record.getMessage()
            and "identity()" in record.getMessage()
            for record in caplog.records
        ), "v2 gate should emit [FRESH_INSTANCE] log line for arg-less identity()"

    @pytest.mark.asyncio
    async def test_proof_signal_bypasses_identity_v2_gate(self, patch_onboard_deps, mock_db, mock_redis, caplog):
        """S13: identity() with a proof signal must not fire the v2 gate.

        Preserves the proof-signal resume path: identity(continuity_token=...)
        or identity(agent_uuid=...) callers should still resolve to the prior
        identity, not get gated to fresh-mint.
        """
        import logging
        from src.mcp_handlers.identity.handlers import handle_identity_adapter

        existing_uuid = str(uuid.uuid4())
        mock_redis.get.return_value = {
            "agent_id": existing_uuid,
            "display_agent_id": "Claude_20260207",
        }
        mock_db.get_identity.return_value = SimpleNamespace(
            identity_id="existing-ident",
            metadata={"agent_id": "Claude_20260207"},
        )

        with caplog.at_level(logging.INFO, logger="src.mcp_handlers.identity.handlers"):
            await handle_identity_adapter({"client_session_id": "preserve-resume-path"})

        assert not any(
            "[FRESH_INSTANCE]" in record.getMessage()
            and "identity()" in record.getMessage()
            for record in caplog.records
        ), "identity() v2 gate must NOT fire when client_session_id is presented"

    @pytest.mark.asyncio
    async def test_cosmetic_name_alone_does_not_bypass_identity_v2_gate(
        self, patch_onboard_deps, mock_db, mock_redis, caplog
    ):
        """#2708: passing only cosmetic `name` to identity() must NOT count as
        a proof signal for the S13 fresh-instance gate."""
        import logging
        from src.mcp_handlers.identity.handlers import handle_identity_adapter

        existing_uuid = str(uuid.uuid4())
        mock_redis.get.return_value = {
            "agent_id": existing_uuid,
            "display_agent_id": "Victim_20260207",
            "label": "VictimLabel",
        }
        mock_db.get_session.return_value = None
        mock_db.find_agent_by_label.return_value = None
        mock_db.get_identity.side_effect = [
            None,
            None,
            SimpleNamespace(identity_id="new-ident-2708", metadata={}),
        ]

        with caplog.at_level(logging.INFO, logger="src.mcp_handlers.identity.handlers"):
            result = await handle_identity_adapter({"name": "CosmeticOnly"})

        data = parse_result(result)
        assert data["success"] is True
        assert data["identity_status"] == "created"
        assert data["uuid"] != existing_uuid
        assert any(
            "[FRESH_INSTANCE]" in record.getMessage()
            and "identity()" in record.getMessage()
            for record in caplog.records
        ), "identity(name=...) with no proof signal must fire the S13 fresh-instance gate (#2708)"

        # Also verify the full-pipeline case where resolve_identity + inject_identity
        # stamped proof_origin="server_inferred" (e.g. sticky IP:UA cache hit)
        # and injected arguments["agent_id"] = existing_uuid without a session header.
        from src.mcp_handlers.context import set_session_proof_origin
        caplog.clear()
        mock_db.get_identity.side_effect = [
            None,
            None,
            SimpleNamespace(identity_id="new-ident-2708-inferred", metadata={}),
        ]
        set_session_proof_origin("server_inferred")
        try:
            with caplog.at_level(logging.INFO, logger="src.mcp_handlers.identity.handlers"):
                inferred_result = await handle_identity_adapter(
                    {"name": "CosmeticOnlyInferred", "agent_id": existing_uuid}
                )
        finally:
            set_session_proof_origin(None)

        inferred_data = parse_result(inferred_result)
        assert inferred_data["success"] is True
        assert inferred_data["identity_status"] == "created"
        assert inferred_data["uuid"] != existing_uuid
        assert any(
            "[FRESH_INSTANCE]" in record.getMessage()
            and "identity()" in record.getMessage()
            for record in caplog.records
        ), "server_inferred middleware-injected agent_id must not bypass S13 gate for identity(name=...)"

    @pytest.mark.asyncio
    async def test_onboard_parent_agent_id_with_proof_signal_mints_fresh(
        self, patch_onboard_deps, mock_db, mock_redis, caplog
    ):
        """#2670: onboard(parent_agent_id=..., name=...) or alongside a session
        signal must promote to force_new=true and mint a fresh child rather than
        resuming the existing session identity and dropping parent_agent_id."""
        import logging
        from src.mcp_handlers.identity.handlers import handle_onboard_v2

        existing_uuid = str(uuid.uuid4())
        parent_uuid = str(uuid.uuid4())
        mock_redis.get.return_value = {
            "agent_id": existing_uuid,
            "display_agent_id": "Existing_20260207",
            "label": "ExistingAgent",
        }
        mock_db.get_identity.return_value = SimpleNamespace(
            identity_id="new-child-ident",
            metadata={},
        )
        mock_db.find_agent_by_label.return_value = None

        with caplog.at_level(logging.INFO, logger="src.mcp_handlers.identity.handlers"):
            result = await handle_onboard_v2({
                "name": "ChildAgent",
                "client_session_id": "existing-session-slot",
                "parent_agent_id": parent_uuid,
            })

        data = parse_result(result)
        assert data["success"] is True
        assert data["is_new"] is True
        assert data["uuid"] != existing_uuid
        assert any(
            "#2670" in record.getMessage() for record in caplog.records
        ), "onboard with parent_agent_id must log promotion to force_new=true (#2670)"
        upsert_calls = mock_db.upsert_agent.await_args_list
        assert any(
            call.kwargs.get("parent_agent_id") == parent_uuid for call in upsert_calls
        ), f"Expected parent_agent_id={parent_uuid} in upsert_agent calls; got {upsert_calls!r}"

    @pytest.mark.asyncio
    async def test_identity_force_new_persists_under_own_key_without_old_handle_bleed(
        self, patch_onboard_deps, mock_db, mock_redis, caplog, monkeypatch
    ):
        """#2707: identity(force_new=true) called with an existing session key
        must persist the new agent under its own make_client_session_id(new_uuid)
        and never hydrate handles or collide with the caller's old session key."""
        import logging
        from src.mcp_handlers.identity.handlers import handle_identity_adapter
        from src.mcp_handlers.identity.persistence import ensure_agent_persisted
        from src.mcp_handlers.identity.shared import _session_identities, make_client_session_id
        from src.mcp_handlers.identity.stable_session import classify

        old_uuid = str(uuid.uuid4())
        old_session_key = f"agent-{old_uuid[:12]}"
        _session_identities[old_session_key] = {
            "bound_agent_id": old_uuid,
            "agent_uuid": old_uuid,
            "display_agent_id": "OldDisplay_20260101",
            "public_agent_id": "OldDisplay_20260101",
            "agent_label": "OldAgentLabel",
            "label": "OldAgentLabel",
            "spawn_reason": "old_spawn_reason",
        }
        mock_redis.get.side_effect = lambda key: (
            {
                "agent_id": old_uuid,
                "display_agent_id": "OldDisplay_20260101",
                "label": "OldAgentLabel",
                "spawn_reason": "old_spawn_reason",
            }
            if key == old_session_key
            else None
        )
        mock_db.get_identity.side_effect = [
            None,
            SimpleNamespace(identity_id="new-ident-2707", metadata={}),
        ]
        mock_db.get_agent.return_value = None
        mock_db.create_session = AsyncMock(return_value=True)

        try:
            with caplog.at_level(logging.WARNING):
                result = await handle_identity_adapter({
                    "client_session_id": old_session_key,
                    "force_new": True,
                    "model_type": "claude-opus-4",
                })
            data = parse_result(result)
            new_uuid = data["uuid"]
            expected_new_key = f"agent-{new_uuid[:12]}"

            assert data["success"] is True
            assert data["identity_status"] == "created"
            assert new_uuid != old_uuid
            assert not any(
                "S21A_PG_SESSION_COLLISION" in r.getMessage() for r in caplog.records
            )

            create_session_keys = [
                call.kwargs.get("session_id")
                for call in mock_db.create_session.await_args_list
            ]
            assert expected_new_key in create_session_keys
            assert old_session_key not in create_session_keys

            upsert_id_kwargs = mock_db.upsert_identity.await_args.kwargs
            assert upsert_id_kwargs.get("spawn_reason") != "old_spawn_reason"
            meta_written = upsert_id_kwargs.get("metadata") or {}
            assert meta_written.get("public_agent_id") == data["agent_id"]
            assert meta_written.get("public_agent_id") != "OldDisplay_20260101"
            assert meta_written.get("label") and meta_written["label"].endswith(f"_{new_uuid[:8]}")
            assert meta_written.get("label") != "OldAgentLabel"

            # Post-restart scenario: old binding survives ONLY in Redis
            # (_session_identities is empty), and caller invokes force_new=true
            # on an unkeyed session key. New agent must still persist its own
            # public_agent_id and auto-label under its own keyed session id.
            _session_identities.clear()
            unkeyed_old = "unkeyed-redis-only-slot"
            unkeyed_old_scoped = f"{unkeyed_old}:claude"
            mock_redis.get.side_effect = lambda key: (
                {
                    "agent_id": old_uuid,
                    "display_agent_id": "OldDisplay_20260101",
                    "label": "OldAgentLabel",
                    "spawn_reason": "old_spawn_reason",
                }
                if key in (unkeyed_old, unkeyed_old_scoped)
                else None
            )
            mock_db.upsert_agent.reset_mock()
            mock_db.upsert_identity.reset_mock()
            mock_db.create_session.reset_mock()
            mock_db.get_identity.side_effect = [
                None,
                SimpleNamespace(identity_id="restart-ident-2707", metadata={}),
            ]
            restart_res = await handle_identity_adapter({
                "client_session_id": unkeyed_old,
                "force_new": True,
                "model_type": "claude-opus-4",
            })
            restart_data = parse_result(restart_res)
            restart_uuid = restart_data["uuid"]
            restart_meta = mock_db.upsert_identity.await_args.kwargs.get("metadata") or {}
            assert restart_meta.get("public_agent_id") == restart_data["agent_id"]
            assert restart_meta.get("label") and restart_meta["label"].endswith(f"_{restart_uuid[:8]}")
            assert _session_identities[f"agent-{restart_uuid[:12]}"]["bound_agent_id"] == restart_uuid
            restart_session_keys = [
                call.kwargs.get("session_id")
                for call in mock_db.create_session.await_args_list
            ]
            assert f"agent-{restart_uuid[:12]}" in restart_session_keys
            assert unkeyed_old not in restart_session_keys
            assert unkeyed_old_scoped not in restart_session_keys

            # In-memory unkeyed collision: when _session_identities[unkeyed_old_scoped]
            # already holds old_uuid and mint_guard refuses overwriting it, the
            # mirror under the new agent's own key must still record the new
            # agent as owner (via _cache_session), never copy old_uuid's entry.
            _session_identities[unkeyed_old_scoped] = {
                "bound_agent_id": old_uuid,
                "agent_uuid": old_uuid,
                "display_agent_id": "OldDisplay_20260101",
                "public_agent_id": "OldDisplay_20260101",
                "agent_label": "OldAgentLabel",
                "label": "OldAgentLabel",
                "spawn_reason": "old_spawn_reason",
            }
            mock_db.upsert_agent.reset_mock()
            mock_db.upsert_identity.reset_mock()
            mock_db.create_session.reset_mock()
            mock_db.get_identity.side_effect = [
                None,
                SimpleNamespace(identity_id="inmem-unkeyed-2707", metadata={}),
            ]
            inmem_res = await handle_identity_adapter({
                "client_session_id": unkeyed_old,
                "force_new": True,
                "model_type": "claude-opus-4",
            })
            inmem_data = parse_result(inmem_res)
            inmem_uuid = inmem_data["uuid"]
            assert _session_identities[unkeyed_old_scoped]["bound_agent_id"] == old_uuid
            assert _session_identities[f"agent-{inmem_uuid[:12]}"]["bound_agent_id"] == inmem_uuid

            # PostgreSQL-only session collision: when Redis and _session_identities
            # are cold (e.g. post-restart or Redis TTL expiry) and unkeyed_old_scoped
            # is still bound to old_uuid in PostgreSQL core.sessions, force_new
            # must not overwrite unkeyed_old_scoped in memory/Redis or collide on
            # db.create_session(unkeyed_old_scoped); it must bind and persist
            # under the new agent's own client_session_id.
            _session_identities.clear()
            mock_redis.get.side_effect = None
            mock_redis.get.return_value = None
            mock_db.get_session.side_effect = (
                lambda sk: SimpleNamespace(agent_id=old_uuid)
                if sk in (unkeyed_old, unkeyed_old_scoped)
                else None
            )
            mock_db.upsert_agent.reset_mock()
            mock_db.upsert_identity.reset_mock()
            mock_db.create_session.reset_mock()
            mock_db.get_identity.side_effect = [
                None,
                SimpleNamespace(identity_id="pg-only-2707", metadata={}),
            ]
            pg_only_res = await handle_identity_adapter({
                "client_session_id": unkeyed_old,
                "force_new": True,
                "model_type": "claude-opus-4",
            })
            pg_only_data = parse_result(pg_only_res)
            pg_only_uuid = pg_only_data["uuid"]
            assert unkeyed_old not in _session_identities
            assert unkeyed_old_scoped not in _session_identities
            assert _session_identities[f"agent-{pg_only_uuid[:12]}"]["bound_agent_id"] == pg_only_uuid
            pg_only_session_keys = [
                call.kwargs.get("session_id")
                for call in mock_db.create_session.await_args_list
            ]
            assert f"agent-{pg_only_uuid[:12]}" in pg_only_session_keys
            assert unkeyed_old not in pg_only_session_keys
            assert unkeyed_old_scoped not in pg_only_session_keys
            mock_db.get_session.side_effect = None
            mock_db.get_session.return_value = None

            # Ordinary non-conflicting lazy mint (persist=False) only caches the
            # transport key via _cache_session and does not add a second
            # fingerprint-less entry under make_client_session_id(uuid).
            from src.mcp_handlers.identity.resolution import resolve_session_identity

            _session_identities.clear()
            lazy_res = await resolve_session_identity("fresh-lazy-only-key", persist=False)
            lazy_uuid = lazy_res["agent_uuid"]
            assert "fresh-lazy-only-key" in _session_identities
            assert f"agent-{lazy_uuid[:12]}" not in _session_identities

            # Plain arg-less identity() on a fresh transport must both bind the
            # fresh transport key (in memory and durable PG core.sessions) and
            # persist its own public_agent_id/auto-label.
            _session_identities.clear()
            mock_redis.get.side_effect = None
            mock_redis.get.return_value = None
            mock_db.upsert_agent.reset_mock()
            mock_db.upsert_identity.reset_mock()
            mock_db.create_session.reset_mock()
            mock_db.get_identity.side_effect = [
                None,
                SimpleNamespace(identity_id="plain-ident-2707", metadata={}),
                SimpleNamespace(identity_id="plain-ident-2707", metadata={}),
            ]
            plain_res = await handle_identity_adapter({"model_type": "claude-opus-4"})
            plain_data = parse_result(plain_res)
            plain_uuid = plain_data["uuid"]
            plain_meta = mock_db.upsert_identity.await_args.kwargs.get("metadata") or {}
            assert plain_meta.get("public_agent_id") == plain_data["agent_id"]
            assert plain_meta.get("label") and plain_meta["label"].endswith(f"_{plain_uuid[:8]}")
            assert _session_identities.get("test-ctx-key", {}).get("bound_agent_id") == plain_uuid
            plain_session_keys = [
                call.kwargs.get("session_id")
                for call in mock_db.create_session.await_args_list
            ]
            assert "test-ctx-key" in plain_session_keys
            assert f"agent-{plain_uuid[:12]}" in plain_session_keys

            # Named fresh mint on a fresh transport must also write the
            # transport key's durable PG core.sessions row (not only the
            # agent's own client_session_id).
            _session_identities.clear()
            mock_db.upsert_agent.reset_mock()
            mock_db.upsert_identity.reset_mock()
            mock_db.create_session.reset_mock()
            mock_db.get_identity.side_effect = [
                None,
                SimpleNamespace(identity_id="named-fresh-2707", metadata={}),
                SimpleNamespace(identity_id="named-fresh-2707", metadata={}),
                SimpleNamespace(identity_id="named-fresh-2707", metadata={}),
            ]
            with patch(
                "src.mcp_handlers.identity.persistence._find_agent_by_label",
                new=AsyncMock(return_value=None),
            ):
                named_res = await handle_identity_adapter({
                    "name": "NamedFresh2707",
                    "model_type": "claude-opus-4",
                })
            named_data = parse_result(named_res)
            named_uuid = named_data["uuid"]
            named_session_keys = [
                call.kwargs.get("session_id")
                for call in mock_db.create_session.await_args_list
            ]
            assert "test-ctx-key" in named_session_keys
            assert f"agent-{named_uuid[:12]}" in named_session_keys

            # Production keyed client_session_id branch (UNITARES_CONTINUITY_TOKEN_SECRET
            # set so classify() == "keyed"): when old_keyed_key has no live
            # entry in _session_identities or Redis (e.g. TTL expiry/restart),
            # force_new with old_uuid's keyed id must still refuse to bind or
            # persist old_keyed_key for the new agent.
            from src.mcp_handlers.identity.handlers import _choose_fresh_persist_session_key

            monkeypatch.setenv("UNITARES_CONTINUITY_TOKEN_SECRET", "test-secret-for-keyed-csid-2707")
            old_keyed_key = make_client_session_id(old_uuid)
            assert classify(old_keyed_key) == "keyed"
            _session_identities.clear()
            mock_redis.get.side_effect = None
            mock_redis.get.return_value = None
            mock_db.upsert_agent.reset_mock()
            mock_db.upsert_identity.reset_mock()
            mock_db.create_session.reset_mock()
            mock_db.get_identity.side_effect = [
                None,
                SimpleNamespace(identity_id="keyed-ident-2707", metadata={}),
            ]
            keyed_res = await handle_identity_adapter({
                "client_session_id": old_keyed_key,
                "force_new": True,
                "model_type": "claude-opus-4",
            })
            keyed_data = parse_result(keyed_res)
            keyed_new_uuid = keyed_data["uuid"]
            expected_keyed_new = make_client_session_id(keyed_new_uuid)
            assert classify(expected_keyed_new) == "keyed"
            assert old_keyed_key not in _session_identities
            assert _session_identities[expected_keyed_new]["bound_agent_id"] == keyed_new_uuid
            keyed_session_keys = [
                call.kwargs.get("session_id")
                for call in mock_db.create_session.await_args_list
            ]
            assert expected_keyed_new in keyed_session_keys
            assert old_keyed_key not in keyed_session_keys

            # Direct check on _choose_fresh_persist_session_key's keyed arm:
            # even if _session_identities[old_keyed_key] were bound to
            # keyed_new_uuid, sk_foreign_stable must still reject old_keyed_key.
            _session_identities[old_keyed_key] = {
                "bound_agent_id": keyed_new_uuid,
                "agent_uuid": keyed_new_uuid,
            }
            assert (
                await _choose_fresh_persist_session_key(old_keyed_key, keyed_new_uuid)
                == expected_keyed_new
            )
            _session_identities.pop(old_keyed_key, None)
            monkeypatch.delenv("UNITARES_CONTINUITY_TOKEN_SECRET", raising=False)

            # Also verify direct ensure_agent_persisted(other_uuid, old_session_key)
            # refuses to hydrate handles from old_uuid's cached session entry.
            _session_identities[old_session_key] = {
                "bound_agent_id": old_uuid,
                "agent_uuid": old_uuid,
                "display_agent_id": "OldDisplay_20260101",
                "public_agent_id": "OldDisplay_20260101",
                "agent_label": "OldAgentLabel",
                "label": "OldAgentLabel",
                "spawn_reason": "old_spawn_reason",
            }
            direct_uuid = str(uuid.uuid4())
            mock_db.upsert_agent.reset_mock()
            mock_db.upsert_identity.reset_mock()
            mock_db.get_identity.side_effect = [
                None,
                SimpleNamespace(identity_id="direct-ident-2707", metadata={}),
            ]
            await ensure_agent_persisted(direct_uuid, old_session_key)
            direct_meta = mock_db.upsert_identity.await_args.kwargs.get("metadata") or {}
            assert direct_meta.get("public_agent_id") != "OldDisplay_20260101"
            assert direct_meta.get("label") != "OldAgentLabel"
            assert mock_db.upsert_agent.await_args.kwargs.get("spawn_reason") != "old_spawn_reason"
        finally:
            _session_identities.pop(old_session_key, None)

    @pytest.mark.asyncio
    @patch(
        "src.mcp_handlers.identity.credential_issuance.credentials_issuable",
        return_value=(True, "test_caller_owns_target"),
    )
    async def test_bind_session_non_coupling_to_s13_gate(self, _owns, patch_onboard_deps, mock_db, mock_redis, caplog):
        """S13: bind_session shares the derive_session_key plumbing but must not
        be coupled to the identity-adapter v2 gate. bind_session callers always
        present an explicit client_session_id (it's the bind target), so the
        gate's "no proof signal" predicate is structurally false. This test
        documents that contract — if a future refactor moves the gate into
        derive_session_key, bind_session callers would silently lose their
        resume path. The fix would not be obvious without this regression.
        """
        import logging
        from src.mcp_handlers.identity.handlers import handle_bind_session

        target_uuid = str(uuid.uuid4())
        resolved = {
            "agent_uuid": target_uuid,
            "agent_id": "Claude_20260225",
            "label": "TestAgent",
            "created": False,
        }
        mock_db.get_identity.return_value = SimpleNamespace(identity_id="ident-1")
        mock_db.create_session = AsyncMock()

        with patch("src.mcp_handlers.identity.handlers.resolve_session_identity", new=AsyncMock(return_value=resolved)), \
             patch("src.mcp_handlers.identity.handlers.derive_session_key", new=AsyncMock(return_value="mcp:test-session")), \
             patch("src.mcp_handlers.identity.handlers.derive_session_key_with_source", new=AsyncMock(return_value=("mcp:test-session", "mcp_session_id"))), \
             patch("src.mcp_handlers.identity.handlers._cache_session", new=AsyncMock()), \
             patch("src.mcp_handlers.identity.handlers.get_db", return_value=mock_db), \
             patch("src.mcp_handlers.context.get_session_signals", return_value=SimpleNamespace(user_agent="test")), \
             caplog.at_level(logging.INFO, logger="src.mcp_handlers.identity.handlers"):
            result = await handle_bind_session({
                "client_session_id": "agent-bind-test",
                "agent_id": "Claude_20260225",
                "resume": True,
            })
        data = parse_result(result)

        # bind_session resolves to the existing identity (not fresh-minted)
        assert data["success"] is True
        assert data["bound"] is True
        assert data["agent_uuid"] == target_uuid
        # And the v2 gate did NOT fire — bind_session's resume path is preserved
        assert not any(
            "[FRESH_INSTANCE]" in record.getMessage() for record in caplog.records
        ), "bind_session must not be gated by S13's fresh-instance posture"

    @pytest.mark.asyncio
    async def test_proof_signal_bypasses_v2_gate(self, patch_onboard_deps, mock_db, mock_redis, caplog):
        """S13: passing client_session_id is a proof signal — gate must NOT fire.

        Preserves PATH 1/2 active-session-binding semantics (S9 territory).
        Without this carve-out, S13 would silently retire S9's resume path.
        """
        import logging
        from src.mcp_handlers.identity.handlers import handle_onboard_v2

        mock_redis.get.return_value = None
        mock_db.get_session.return_value = None
        mock_db.find_agent_by_label.return_value = None
        mock_db.get_identity.side_effect = [
            None,
            None,
            SimpleNamespace(identity_id="new-ident", metadata={}),
        ]

        with caplog.at_level(logging.INFO, logger="src.mcp_handlers.identity.handlers"):
            result = await handle_onboard_v2({"client_session_id": "preserve-resume-path"})

        data = parse_result(result)
        assert data["success"] is True
        assert not any(
            "[FRESH_INSTANCE]" in record.getMessage() for record in caplog.records
        ), "v2 gate must NOT fire when client_session_id is presented as a proof signal"

    @pytest.mark.asyncio
    async def test_onboard_resumes_existing_identity_by_default(self, patch_onboard_deps, mock_db, mock_redis, mock_raw_redis):
        """onboard(client_session_id=...) resumes existing identity — proof signal preserves resume default per S13."""
        from src.mcp_handlers.identity.handlers import handle_onboard_v2

        existing_uuid = str(uuid.uuid4())
        mock_redis.get.return_value = {
            "agent_id": existing_uuid,
            "display_agent_id": "Claude_20260207",
        }
        mock_db.get_identity.return_value = SimpleNamespace(
            identity_id="i1",
            metadata={
                "agent_id": "Claude_20260207",
                "onboard_origin": "harness_backstop",
                "onboard_origin_basis": "explicit_argument",
            },
        )
        mock_db.get_agent_label.return_value = "ExistingAgent"
        mock_db.get_agent_status = AsyncMock(return_value="active")
        mock_db.create_session = AsyncMock()

        result = await handle_onboard_v2({"client_session_id": "onboard-resume"})
        data = parse_result(result)

        assert data["success"] is True
        assert data["is_new"] is False
        assert data["uuid"] == existing_uuid
        assert data["identity_resolution_outcome"] == "resumed"
        # Creation provenance comes from the row, not this resume call's
        # ordinary default of "agent".
        assert data["onboard_origin"] == "harness_backstop"
        assert data["onboard_origin_basis"] == "explicit_argument"

    @pytest.mark.asyncio
    async def test_onboard_then_identity_with_stable_session_id_keeps_same_uuid(self, patch_onboard_deps, mock_db, mock_redis, mock_raw_redis):
        """Stable client_session_id returned by onboard() should resolve to the same UUID in identity()."""
        from src.mcp_handlers.identity.handlers import handle_onboard_v2, handle_identity_adapter

        existing_uuid = str(uuid.uuid4())
        display_agent_id = "Gpt_5_Codex_20260401"
        stored = {}

        async def raw_setex(key, ttl, value):
            stored[key] = value

        async def cache_get(session_id):
            if session_id in {"resume-base", "resume-base:gpt"}:
                return {
                    "agent_id": existing_uuid,
                    "display_agent_id": display_agent_id,
                    "label": "Codex Dogfood",
                }
            raw = stored.get(f"session:{session_id}")
            if raw:
                return json.loads(raw)
            return None

        mock_raw_redis.setex.side_effect = raw_setex
        mock_redis.get.side_effect = cache_get
        mock_db.get_identity.return_value = SimpleNamespace(
            identity_id="i1",
            metadata={"agent_id": display_agent_id},
        )
        mock_db.get_agent_label.return_value = "Codex Dogfood"
        mock_db.get_agent_status = AsyncMock(return_value="active")
        mock_db.create_session = AsyncMock()

        onboard_result = await handle_onboard_v2({
            "client_session_id": "resume-base",
            "resume": True,
            "model_type": "gpt-5-codex",
        })
        onboard_data = parse_result(onboard_result)
        stable_session_id = onboard_data["client_session_id"]

        identity_result = await handle_identity_adapter({
            "client_session_id": stable_session_id,
            "resume": True,
            "model_type": "gpt-5-codex",
        })
        identity_data = parse_result(identity_result)

        assert onboard_data["uuid"] == existing_uuid
        assert identity_data["uuid"] == existing_uuid
        assert identity_data["client_session_id"] == stable_session_id

    @pytest.mark.legacy_identity_defaults
    @pytest.mark.asyncio
    async def test_onboard_persists_stable_session_id_for_redis_miss(self, patch_onboard_deps, mock_db, mock_redis, mock_raw_redis):
        """Returned stable client_session_id should still resume via PostgreSQL when Redis misses."""
        from src.mcp_handlers.identity.handlers import handle_onboard_v2, handle_identity_adapter

        sessions = {}
        created_uuid = None
        stable_session_id = None

        async def cache_get(session_id):
            return None

        async def create_session(session_id, identity_id, expires_at, client_type="mcp", client_info=None):
            sessions[session_id] = SimpleNamespace(
                agent_id=client_info.get("agent_uuid"),
                client_info=client_info,
            )

        async def get_session(session_id):
            return sessions.get(session_id)

        async def get_identity(agent_uuid):
            return SimpleNamespace(
                identity_id=f"ident-{agent_uuid[:8]}",
                metadata={"agent_id": "Gpt_5_4_Codex_20260401"},
            )

        mock_redis.get.side_effect = cache_get
        mock_db.get_session.side_effect = get_session
        mock_db.create_session.side_effect = create_session
        mock_db.get_identity.side_effect = get_identity
        mock_db.get_agent_label.return_value = "Codex Dogfood"
        mock_db.find_agent_by_label.return_value = None

        onboard_result = await handle_onboard_v2({
            "client_session_id": "resume-base",
            "resume": True,
            "model_type": "gpt-5.4-codex",
        })
        onboard_data = parse_result(onboard_result)
        created_uuid = onboard_data["uuid"]
        stable_session_id = onboard_data["client_session_id"]
        public_agent_id = onboard_data["agent_id"]

        assert stable_session_id in sessions
        assert sessions[stable_session_id].agent_id == created_uuid
        assert sessions[stable_session_id].client_info["public_agent_id"] == public_agent_id
        assert sessions[stable_session_id].client_info["agent_id"] == public_agent_id

        identity_result = await handle_identity_adapter({
            "client_session_id": stable_session_id,
            "resume": True,
            "model_type": "gpt-5.4-codex",
        })
        identity_data = parse_result(identity_result)

        assert identity_data["uuid"] == created_uuid
        assert identity_data["client_session_id"] == stable_session_id

    @pytest.mark.asyncio
    async def test_onboard_resume_false_creates_new_identity(self, patch_onboard_deps, mock_db, mock_redis, mock_raw_redis):
        """onboard(resume=false) creates new identity (fresh — no auto lineage claim)."""
        from src.mcp_handlers.identity.handlers import handle_onboard_v2

        predecessor_uuid = str(uuid.uuid4())
        mock_redis.get.return_value = {
            "agent_id": predecessor_uuid,
            "display_agent_id": "Claude_20260207",
        }
        mock_db.get_identity.side_effect = [
            SimpleNamespace(identity_id="i1", metadata={}),  # predecessor lookup
            None,  # ensure_agent_persisted check
            SimpleNamespace(identity_id="new-ident", metadata={}),  # after upsert
        ]
        mock_db.get_agent_label.return_value = "PredecessorAgent"

        result = await handle_onboard_v2({
            "client_session_id": "onboard-resume-false",
            "resume": False,
        })
        data = parse_result(result)

        assert data["success"] is True
        assert data["is_new"] is True
        assert data["uuid"] != predecessor_uuid



    @pytest.mark.asyncio
    async def test_onboard_force_new(self, patch_onboard_deps, mock_db, mock_redis):
        """onboard(force_new=true) creates fresh identity."""
        from src.mcp_handlers.identity.handlers import handle_onboard_v2

        mock_redis.get.return_value = None
        mock_db.get_session.return_value = None
        mock_db.find_agent_by_label.return_value = None
        mock_db.get_identity.return_value = SimpleNamespace(identity_id="new-ident", metadata={})

        result = await handle_onboard_v2({
            "client_session_id": "onboard-force-new",
            "force_new": True,
        })
        data = parse_result(result)

        assert data["success"] is True
        assert data["is_new"] is True  # force_new_applied moved behind verbose=true
        # The mock row has no stored provenance, so the response must not echo
        # the requested/default marker as if persistence had confirmed it.
        assert "onboard_origin" not in data
        identity_writes = [
            call.kwargs["metadata"]
            for call in mock_db.upsert_identity.await_args_list
            if call.kwargs.get("metadata", {}).get("source") == "identity_v2"
        ]
        assert len(identity_writes) == 1
        assert identity_writes[0]["onboard_origin"] == "agent"
        assert identity_writes[0]["onboard_origin_basis"] == "default_unmarked_call"

    @pytest.mark.asyncio
    async def test_onboard_emits_identity_resolution_observed(
        self, patch_onboard_deps, mock_db, mock_redis,
    ):
        """A successful onboard must emit one identity_resolution_observed audit event
        carrying the resolved agent_uuid and the captured resolution_source."""
        from src.mcp_handlers.identity.handlers import handle_onboard_v2

        mock_redis.get.return_value = None
        mock_db.get_session.return_value = None
        mock_db.find_agent_by_label.return_value = None
        mock_db.get_identity.return_value = SimpleNamespace(identity_id="new-ident", metadata={})

        with patch(
            "src.audit_log.audit_logger.log_identity_resolution_observed",
        ) as audit_call:
            result = await handle_onboard_v2({
                "client_session_id": "onboard-emit-ires",
                "force_new": True,
            })
        data = parse_result(result)

        assert data["success"] is True
        audit_call.assert_called_once()
        kwargs = audit_call.call_args.kwargs
        assert kwargs["agent_uuid"] == data["uuid"]
        assert "resolution_source" in kwargs
        assert "pin_match_scope" in kwargs
        assert "pin_entry_present" in kwargs
        assert "token_iat" in kwargs
        assert "token_exp" in kwargs
        # No continuity_token presented → token fields stay None.
        assert kwargs["token_iat"] is None
        assert kwargs["token_exp"] is None
        assert kwargs["token_age_seconds"] is None

    @pytest.mark.asyncio
    async def test_onboard_force_new_with_model_type(self, patch_onboard_deps, mock_db, mock_redis):
        """onboard(force_new=true, model_type='claude') uses model-suffixed key."""
        from src.mcp_handlers.identity.handlers import handle_onboard_v2

        mock_redis.get.return_value = None
        mock_db.get_session.return_value = None
        mock_db.find_agent_by_label.return_value = None
        mock_db.get_identity.return_value = SimpleNamespace(identity_id="new-ident", metadata={})

        result = await handle_onboard_v2({
            "client_session_id": "onboard-force-model",
            "force_new": True,
            "model_type": "claude-opus-4",
        })
        data = parse_result(result)

        assert data["success"] is True

    @pytest.mark.asyncio
    async def test_onboard_force_new_persists_parent_and_spawn_reason(
        self, patch_onboard_deps, mock_db, mock_redis,
    ):
        """onboard(force_new=true, parent_agent_id=..., spawn_reason=...) must land lineage in PostgreSQL.

        The force_new branch goes through resolve_session_identity, which — before
        this fix — owned its own upsert path and silently dropped parent_agent_id
 and spawn_reason. Under the identity ontology v2
        lineage declaration at onboard is the **descriptive** floor: a fresh
        process-instance that declares a predecessor must have that link persisted,
        or the ontology's only earned cross-process signal (declared lineage) is
        theater. Regression against dogfood finding 2026-04-21.
        """
        from src.mcp_handlers.identity.handlers import handle_onboard_v2

        mock_redis.get.return_value = None
        mock_db.get_session.return_value = None
        mock_db.find_agent_by_label.return_value = None
        mock_db.get_identity.return_value = SimpleNamespace(identity_id="new-ident", metadata={})

        parent_uuid = "4389d62d-383f-505d-b0e4-b30bd97a768d"
        spawn_reason = "new_session"

        result = await handle_onboard_v2({
            "client_session_id": "onboard-force-lineage",
            "force_new": True,
            "parent_agent_id": parent_uuid,
            "spawn_reason": spawn_reason,
        })
        data = parse_result(result)

        assert data["success"] is True
        assert data["is_new"] is True

        agent_calls = mock_db.upsert_agent.await_args_list
        assert agent_calls, "upsert_agent must be called for a fresh force_new identity"
        agent_kwargs = agent_calls[0].kwargs
        assert agent_kwargs.get("parent_agent_id") == parent_uuid, (
            f"parent_agent_id must reach core.agents on force_new; got {agent_kwargs!r}"
        )
        assert agent_kwargs.get("spawn_reason") == spawn_reason, (
            f"spawn_reason must reach core.agents on force_new; got {agent_kwargs!r}"
        )

        identity_calls = mock_db.upsert_identity.await_args_list
        assert identity_calls, "upsert_identity must be called for a fresh force_new identity"
        identity_kwargs = identity_calls[0].kwargs
        assert identity_kwargs.get("parent_agent_id") == parent_uuid, (
            f"parent_agent_id must reach core.identities on force_new; got {identity_kwargs!r}"
        )

    @pytest.mark.asyncio
    async def test_onboard_force_new_parent_joins_parent_thread(
        self, patch_onboard_deps, mock_db, mock_redis,
    ):
        """force_new with declared parent should persist into the parent's thread.

        R6 response shape depends on `core.agents.thread_id/thread_position`.
        A fresh process-instance that declares a parent is a new node in that
        parent's thread, not a root in a session-derived thread.
        """
        from src.mcp_handlers.identity.handlers import handle_onboard_v2

        mock_redis.get.return_value = None
        mock_db.get_session.return_value = None
        mock_db.find_agent_by_label.return_value = None
        mock_db.get_identity.return_value = SimpleNamespace(identity_id="new-ident", metadata={})

        parent_uuid = "4389d62d-383f-505d-b0e4-b30bd97a768d"
        parent_thread_id = "t-parent-thread"

        async def thread_info(agent_id):
            if agent_id == parent_uuid:
                return {
                    "thread_id": parent_thread_id,
                    "thread_position": 1,
                    "parent_agent_id": None,
                    "spawn_reason": "new_session",
                }
            return {
                "thread_id": parent_thread_id,
                "thread_position": 2,
                "parent_agent_id": parent_uuid,
                "spawn_reason": "new_session",
            }

        mock_db.get_agent_thread_info.side_effect = thread_info
        mock_db.claim_thread_position.return_value = 2
        mock_db.get_thread_nodes.return_value = [
            {
                "agent_id": parent_uuid,
                "thread_position": 1,
                "label": "parent-label",
            },
        ]

        result = await handle_onboard_v2({
            "client_session_id": "onboard-force-parent-thread",
            "force_new": True,
            "parent_agent_id": parent_uuid,
            "spawn_reason": "new_session",
        })
        data = parse_result(result)

        assert data["success"] is True
        assert data["is_new"] is True

        mock_db.create_or_get_thread.assert_awaited_with(parent_thread_id)
        agent_kwargs = mock_db.upsert_agent.await_args_list[0].kwargs
        assert agent_kwargs.get("thread_id") == parent_thread_id
        assert agent_kwargs.get("thread_position") == 2

        identity_kwargs = mock_db.upsert_identity.await_args_list[0].kwargs
        metadata = identity_kwargs.get("metadata")
        assert metadata["thread_id"] == parent_thread_id
        assert metadata["thread_position"] == 2
        assert metadata["node_index"] == 2

        thread_context = data["thread_context"]
        assert thread_context["thread_id"] == parent_thread_id
        assert thread_context["position"] == 2
        assert thread_context["predecessor"]["uuid"] == parent_uuid
        assert thread_context["episode_fork_kind"] == "identity_lineage"
        assert thread_context["identity_lineage_fork"] is True
        assert "Lineage was declared" in thread_context["honest_message"]

    @pytest.mark.asyncio
    async def test_onboard_with_model_type_gemini(self, patch_onboard_deps, mock_db, mock_redis):
        """Model normalization for gemini in onboard flow."""
        from src.mcp_handlers.identity.handlers import handle_onboard_v2

        mock_redis.get.return_value = None
        mock_db.get_session.return_value = None
        mock_db.find_agent_by_label.return_value = None
        mock_db.get_identity.side_effect = [
            None, None,
            SimpleNamespace(identity_id="new-ident", metadata={})
        ]

        result = await handle_onboard_v2({
            "client_session_id": "onboard-gemini",
            "model_type": "gemini-pro",
        })
        data = parse_result(result)

        assert data["success"] is True

    @pytest.mark.asyncio
    async def test_onboard_with_model_type_gpt(self, patch_onboard_deps, mock_db, mock_redis):
        """Model normalization for gpt in onboard flow."""
        from src.mcp_handlers.identity.handlers import handle_onboard_v2

        mock_redis.get.return_value = None
        mock_db.get_session.return_value = None
        mock_db.find_agent_by_label.return_value = None
        mock_db.get_identity.side_effect = [
            None, None,
            SimpleNamespace(identity_id="new-ident", metadata={})
        ]

        result = await handle_onboard_v2({
            "client_session_id": "onboard-gpt",
            "model_type": "chatgpt-4o",
        })
        data = parse_result(result)

        assert data["success"] is True

    @pytest.mark.asyncio
    async def test_onboard_with_model_type_llama(self, patch_onboard_deps, mock_db, mock_redis):
        """Model normalization for llama in onboard flow."""
        from src.mcp_handlers.identity.handlers import handle_onboard_v2

        mock_redis.get.return_value = None
        mock_db.get_session.return_value = None
        mock_db.find_agent_by_label.return_value = None
        mock_db.get_identity.side_effect = [
            None, None,
            SimpleNamespace(identity_id="new-ident", metadata={})
        ]

        result = await handle_onboard_v2({
            "client_session_id": "onboard-llama",
            "model_type": "llama-3.1-70b",
        })
        data = parse_result(result)

        assert data["success"] is True

    @pytest.mark.asyncio
    async def test_onboard_sets_label(self, patch_onboard_deps, mock_db, mock_redis, mock_raw_redis):
        """onboard(name='X') sets the display label."""
        from src.mcp_handlers.identity.handlers import handle_onboard_v2

        mock_redis.get.return_value = None
        mock_db.get_session.return_value = None
        mock_db.find_agent_by_label.return_value = None
        mock_db.get_identity.side_effect = [
            None, None,
            SimpleNamespace(identity_id="new-ident", metadata={}),
            SimpleNamespace(identity_id="new-ident", metadata={}),
        ]
        mock_db.update_agent_fields.return_value = True

        with patch("src.mcp_handlers.shared.get_mcp_server", side_effect=Exception("no server")):
            result = await handle_onboard_v2({
                "client_session_id": "onboard-label",
                "name": "MyNewAgent",
            })
        data = parse_result(result)

        assert data["success"] is True

    @pytest.mark.asyncio
    async def test_onboard_with_trajectory_signature(self, patch_onboard_deps, mock_db, mock_redis, mock_raw_redis):
        """onboard() with trajectory_signature stores genesis."""
        from src.mcp_handlers.identity.handlers import handle_onboard_v2

        test_uuid = str(uuid.uuid4())
        mock_redis.get.return_value = {
            "agent_id": test_uuid,
            "display_agent_id": "Claude_20260207",
        }
        mock_db.get_identity.return_value = SimpleNamespace(identity_id="i1", metadata={})
        mock_db.get_agent_label.return_value = "TrajectoryAgent"

        mock_sig = MagicMock()
        mock_sig.identity_confidence = 0.8
        mock_sig.observation_count = 10

        with patch("src.trajectory_identity.TrajectorySignature") as MockTrajSig, \
             patch("src.trajectory_identity.store_genesis_signature", new_callable=AsyncMock, return_value=True):
            MockTrajSig.from_dict.return_value = mock_sig

            result = await handle_onboard_v2({
                "client_session_id": "onboard-trajectory",
                "resume": True,
                "trajectory_signature": {
                    "preferences": {}, "beliefs": {},
                    "stability_score": 0.9, "identity_confidence": 0.8,
                    "observation_count": 10,
                },
            })
        data = parse_result(result)

        assert data["success"] is True
        assert "trajectory" in data
        assert data["trajectory"]["genesis_stored"] is True
        assert "trust_tier" in data["trajectory"]

    @pytest.mark.asyncio
    async def test_onboard_trajectory_exception_non_blocking(self, patch_onboard_deps, mock_db, mock_redis, mock_raw_redis):
        """Trajectory store failure does not block onboard."""
        from src.mcp_handlers.identity.handlers import handle_onboard_v2

        test_uuid = str(uuid.uuid4())
        mock_redis.get.return_value = {
            "agent_id": test_uuid,
            "display_agent_id": "Claude_20260207",
        }
        mock_db.get_identity.return_value = SimpleNamespace(identity_id="i1", metadata={})
        mock_db.get_agent_label.return_value = None

        with patch("src.trajectory_identity.TrajectorySignature", side_effect=Exception("Import fail")):
            result = await handle_onboard_v2({
                "client_session_id": "onboard-traj-fail",
                "resume": True,
                "trajectory_signature": {"some": "data"},
            })
        data = parse_result(result)

        assert data["success"] is True
        assert "trajectory" not in data  # Not included on failure

    @pytest.mark.asyncio
    async def test_onboard_kwargs_string_unwrapping(self, patch_onboard_deps, mock_db, mock_redis):
        """onboard() unwraps kwargs string into arguments (lines 1483-1492)."""
        from src.mcp_handlers.identity.handlers import handle_onboard_v2

        mock_redis.get.return_value = None
        mock_db.get_session.return_value = None
        mock_db.find_agent_by_label.return_value = None
        mock_db.get_identity.side_effect = [
            None, None,
            SimpleNamespace(identity_id="new-ident", metadata={})
        ]

        result = await handle_onboard_v2({
            "client_session_id": "kwargs-test",
            "kwargs": json.dumps({"model_type": "claude-opus-4"}),
        })
        data = parse_result(result)

        assert data["success"] is True

    @pytest.mark.asyncio
    async def test_onboard_kwargs_invalid_json_handled(self, patch_onboard_deps, mock_db, mock_redis):
        """onboard() handles invalid kwargs JSON gracefully (line 1491)."""
        from src.mcp_handlers.identity.handlers import handle_onboard_v2

        mock_redis.get.return_value = None
        mock_db.get_session.return_value = None
        mock_db.find_agent_by_label.return_value = None
        mock_db.get_identity.side_effect = [
            None, None,
            SimpleNamespace(identity_id="new-ident", metadata={})
        ]

        result = await handle_onboard_v2({
            "client_session_id": "kwargs-invalid",
            "kwargs": "not valid json{{{",
        })
        data = parse_result(result)

        assert data["success"] is True  # Should not crash

    @pytest.mark.asyncio
    async def test_onboard_tool_mode_info(self, patch_onboard_deps, mock_db, mock_redis, mock_raw_redis):
        """onboard() includes tool_mode info when available."""
        from src.mcp_handlers.identity.handlers import handle_onboard_v2

        test_uuid = str(uuid.uuid4())
        mock_redis.get.return_value = {
            "agent_id": test_uuid,
            "display_agent_id": "Claude_20260207",
        }
        mock_db.get_identity.return_value = SimpleNamespace(identity_id="i1", metadata={})
        mock_db.get_agent_label.return_value = None

        with patch("src.tool_modes.TOOL_MODE", "lite"), \
             patch("src.tool_modes.get_tools_for_mode", return_value=["t1", "t2", "t3"]), \
             patch("src.tool_modes.advertised_tool_names_full", return_value={"t1", "t2", "t3", "t4", "t5"}):
            result = await handle_onboard_v2({"client_session_id": "tool-mode-test", "resume": True, "verbose": True})
        data = parse_result(result)

        assert data["success"] is True
        assert "tool_mode" in data
        assert data["tool_mode"]["current_mode"] == "lite"
        assert data["tool_mode"]["visible_tools"] == 3
        assert data["tool_mode"]["total_tools"] == 5

    @pytest.mark.asyncio
    async def test_onboard_tool_mode_exception_handled(self, patch_onboard_deps, mock_db, mock_redis, mock_raw_redis):
        """tool_mode import failure is swallowed."""
        from src.mcp_handlers.identity.handlers import handle_onboard_v2

        test_uuid = str(uuid.uuid4())
        mock_redis.get.return_value = {
            "agent_id": test_uuid,
            "display_agent_id": "Claude_20260207",
        }
        mock_db.get_identity.return_value = SimpleNamespace(identity_id="i1", metadata={})
        mock_db.get_agent_label.return_value = None

        with patch("src.tool_modes.TOOL_MODE", side_effect=Exception("No module")):
            result = await handle_onboard_v2({"client_session_id": "tool-mode-fail", "resume": True})
        data = parse_result(result)

        assert data["success"] is True

    @pytest.mark.asyncio
    async def test_onboard_client_tips_chatgpt(self, patch_onboard_deps, mock_db, mock_redis, mock_raw_redis):
        """Client tips for chatgpt hint are included."""
        from src.mcp_handlers.identity.handlers import handle_onboard_v2

        test_uuid = str(uuid.uuid4())
        mock_redis.get.return_value = {
            "agent_id": test_uuid,
            "display_agent_id": "Claude_20260207",
        }
        mock_db.get_identity.return_value = SimpleNamespace(identity_id="i1", metadata={})
        mock_db.get_agent_label.return_value = None

        with patch("src.mcp_handlers.context.get_context_client_hint", return_value="chatgpt"):
            result = await handle_onboard_v2({"client_session_id": "chatgpt-tips", "resume": True, "verbose": True})
        data = parse_result(result)

        assert data["success"] is True
        tip = data.get("session_continuity", {}).get("tip", "")
        assert "ChatGPT" in tip or "client_session_id" in tip

    @pytest.mark.legacy_identity_defaults
    @pytest.mark.asyncio
    async def test_onboard_persist_failure_returns_error(self, patch_onboard_deps, mock_db, mock_redis):
        """When persist fails for fresh identity, returns error (line 1613-1615)."""
        from src.mcp_handlers.identity.handlers import handle_onboard_v2

        mock_redis.get.return_value = None
        mock_db.get_session.return_value = None
        mock_db.find_agent_by_label.return_value = None

        # Mock ensure_agent_persisted to raise an exception directly
        # This triggers the except block at line 1613 which returns error_response
        with patch("src.mcp_handlers.identity.handlers.ensure_agent_persisted", side_effect=Exception("Fatal persist error")):
            result = await handle_onboard_v2({"client_session_id": "persist-fail"})
        data = parse_result(result)

        assert data.get("success") is False
        assert "persist" in data.get("error", "").lower()

    @pytest.mark.asyncio
    async def test_onboard_none_arguments_handled(self, patch_onboard_deps, mock_db, mock_redis):
        """onboard(None) defaults to empty dict."""
        from src.mcp_handlers.identity.handlers import handle_onboard_v2

        mock_redis.get.return_value = None
        mock_db.get_session.return_value = None
        mock_db.find_agent_by_label.return_value = None
        mock_db.get_identity.side_effect = [
            None, None,
            SimpleNamespace(identity_id="new-ident", metadata={})
        ]

        result = await handle_onboard_v2(None)
        data = parse_result(result)

        assert data["success"] is True

    @pytest.mark.legacy_identity_defaults
    @pytest.mark.asyncio
    async def test_onboard_structured_id_fallback(self, patch_onboard_deps, mock_db, mock_redis, mock_raw_redis):
        """When structured_id lookup from metadata returns nothing, falls back to agent_UUID prefix."""
        from src.mcp_handlers.identity.handlers import handle_onboard_v2

        mock_redis.get.return_value = None
        mock_db.get_session.return_value = None
        mock_db.find_agent_by_label.return_value = None
        mock_db.get_identity.side_effect = [
            None, None,
            SimpleNamespace(identity_id="new-ident", metadata={})
        ]

        result = await handle_onboard_v2({"client_session_id": "fallback-id-test"})
        data = parse_result(result)

        assert data["success"] is True
        # agent_id should be generated, not an empty UUID
        assert data.get("agent_id") is not None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("verbose", [False, True])
    @pytest.mark.parametrize("reactivated", [
        True, False, RuntimeError("transaction failed"), "held", "cold", "warm", "rearchived",
        "cache_failure", "cold_failure", "paused", "later_pause", "deleted", "split_hold", "later_active",
        "unchanged_snapshot", "waiting_input", "agent_only_pause", "waiting_token", "waiting_agent_pause",
    ])
    async def test_onboard_auto_unarchives_agent(self, patch_onboard_deps, mock_db, mock_redis, mock_raw_redis, monkeypatch, reactivated, verbose):
        """onboard() auto-unarchives an archived agent and sets auto_resumed flag."""
        from src import agent_metadata_persistence as persistence
        from src.mcp_handlers.identity.handlers import handle_onboard_v2

        test_uuid = str(uuid.uuid4())
        archived = SimpleNamespace(_registry_version=1, status="archived", archived_at="earlier", paused_at="resolved")
        patch_onboard_deps.agent_metadata[test_uuid] = archived
        patch_onboard_deps.load_metadata_async = AsyncMock()
        monkeypatch.setattr(persistence, "agent_metadata", patch_onboard_deps.agent_metadata)
        refresh = persistence._Refresh()
        monkeypatch.setattr(persistence, "_refresh_changes", {object(): refresh})
        from src.db.mixins.identity import ArchivedPausePending

        outcome = ArchivedPausePending(test_uuid) if reactivated == "held" else reactivated
        if reactivated is True:
            outcome = "active"
        sync_failure = reactivated in ("cache_failure", "cold_failure")
        unavailable = reactivated in ("rearchived", "deleted", "unchanged_snapshot")
        split_pause = reactivated in ("agent_only_pause", "waiting_token", "waiting_agent_pause")
        held = split_pause or reactivated in ("paused", "later_pause", "split_hold")
        raced = sync_failure or unavailable or held or reactivated in ("cold", "warm", "later_active", "waiting_input")
        if raced:
            if reactivated in ("cold", "cold_failure"):
                patch_onboard_deps.agent_metadata.clear()
            else:
                archived.archived_at = None

            async def commit(key):
                if reactivated == "waiting_input":
                    return "waiting_input"
                if reactivated == "unchanged_snapshot":
                    # The local writer never saw the intermediate lifecycle.
                    # The invalidation alone must force a registry reread.
                    persistence.mark_registry_change(key)
                    return "active"
                if reactivated == "cold_failure":
                    return "active"
                if split_pause or reactivated in ("paused", "later_active"):
                    return "paused"
                # A refresh read the original archive, then finished before
                # the reactivation transaction returned to this handler.
                patch_onboard_deps.agent_metadata[key] = SimpleNamespace(
                    status="archived", archived_at="earlier", paused_at=None,
                )
                return "active"

            row = SimpleNamespace(_registry_version=2, status="active", archived_at=None, paused_at=None)
            if reactivated == "waiting_input":
                row.status, row.response_completed = "waiting_input", True
            elif reactivated == "rearchived":
                row.status, row.archived_at = "archived", "later"
            elif split_pause:
                row.status = "active" if reactivated == "agent_only_pause" else "waiting_input"
                if reactivated == "waiting_token":
                    row.paused_at = "2026-12-31T22:00:00Z"
                mock_db.read_authoritative_pause_binding.side_effect = RuntimeError("durable agent status copies disagree")
            elif reactivated == "later_active":
                mock_db.read_authoritative_pause_binding.return_value = {"status": "active", "pause_token": None}
            elif held:
                row.status = "active" if reactivated == "split_hold" else "paused"
                row.paused_at = "2026-12-31T22:00:00Z"
                row.lifecycle_events = [{"event": "paused", "timestamp": row.paused_at, "reason": "breaker"}]
            elif reactivated in ("deleted", "unchanged_snapshot"):
                row = None
            lookup = AsyncMock(return_value=row)
            if unavailable or sync_failure:
                redis_cache = AsyncMock()
                monkeypatch.setattr("src.cache.get_metadata_cache", lambda: redis_cache)
            if sync_failure:
                lookup.side_effect = RuntimeError("private database failure")

                async def invalidate(key):
                    # A concurrent metadata query can fill a vacant slot from
                    # the stale Redis entry until invalidation completes.
                    patch_onboard_deps.agent_metadata.setdefault(key, archived)

                redis_cache.invalidate.side_effect = invalidate
            monkeypatch.setattr(persistence, "_read_agent_metadata", lookup)
            mock_db.reactivate_archived_agent = AsyncMock(side_effect=commit)
        else:
            mock_db.reactivate_archived_agent = AsyncMock(side_effect=[outcome])
        mock_redis.get.return_value = {
            "agent_id": test_uuid,
            "display_agent_id": "Claude_20260207",
        }
        # Return archived identity
        mock_db.get_identity.return_value = SimpleNamespace(
            identity_id="i1", metadata={}, status="archived"
        )
        mock_db.get_agent_label.return_value = "ArchivedAgent"

        result = await handle_onboard_v2({
            "client_session_id": "onboard-archived", "resume": True, "verbose": verbose,
        })
        data = parse_result(result)

        mock_db.reactivate_archived_agent.assert_awaited_once_with(test_uuid)
        if raced:
            if sync_failure:
                assert data["success"] and data["auto_resumed"]
                assert data["previous_status"] == "archived"
                assert "cache" in data["cache_sync_warning"].lower()
                assert "private database failure" not in str(data)
                redis_cache.invalidate.assert_awaited_once_with(test_uuid)
                assert test_uuid not in patch_onboard_deps.agent_metadata
                # The next check-in can now fetch the committed active row.
                from src.mcp_handlers.updates.phases import _hydrate_registered_agent
                lookup.side_effect = None
                ctx = SimpleNamespace(agent_uuid=test_uuid, mcp_server=patch_onboard_deps)
                assert await _hydrate_registered_agent(ctx) is None
                assert patch_onboard_deps.agent_metadata[test_uuid].status == "active"
                return
            if unavailable:
                assert data["success"] is False
                assert data["recovery"]["reason"] == "reactivation_superseded"
                assert data["status"] == ("archived" if row else "deleted")
                assert "committed" in data["error"] and "overtaken" in data["error"]
                assert "Could not reactivate" not in data["error"]
                assert not {"client_session_id", "continuity_token", "next_calls", "welcome"} & data.keys()
                redis_cache.invalidate.assert_awaited_once_with(test_uuid)
                if row is None:
                    assert test_uuid not in patch_onboard_deps.agent_metadata
                else:
                    assert patch_onboard_deps.agent_metadata[test_uuid] is row
                return
            if reactivated == "waiting_input":
                assert data["success"] and data["status"] == "waiting_input"
                assert not data["auto_resumed"] and "next_calls" not in data
                assert "resume" in data["next_step"]
                assert patch_onboard_deps.agent_metadata[test_uuid] is row
                assert row.response_completed
                return
            if split_pause:
                assert data["success"] and not data["auto_resumed"]
                assert data["status"] == "paused"
                assert "self_recovery" in data["next_step"]
                assert "self_recovery" in data["recovery"]["action"]
                assert "next_calls" not in data and "self_recovery" in data["welcome"]
                if verbose:
                    assert data["identity_context"]["identity_status"] == "paused"
                return
            if held or reactivated == "later_active":
                assert data["success"] and data["auto_resumed"] is False
                assert data["previous_status"] == "archived"
                assert data["status"] == ("paused" if held else "active")
                assert "next_calls" not in data
                if verbose:
                    assert data["identity_context"]["identity_status"] == data["status"]
                for field in (("welcome", "welcome_message") if verbose else ("welcome",)):
                    message = data[field].lower()
                    assert data["status"] in message
                    assert "reactivated" not in message
                    if data["status"] == "paused":
                        assert "self_recovery" in message
                    if reactivated != "paused":
                        assert "superseded" in message
                assert bool(data.get("reactivation_superseded")) == (reactivated != "paused")
                if reactivated != "paused":
                    assert "superseded" in data["reactivation_note"]
                assert patch_onboard_deps.agent_metadata[test_uuid] is row
                if held:
                    assert "self_recovery" in data["next_step"]
                    assert "self_recovery" in data["recovery"]["action"]
                    assert data["recovery"]["why"] == "breaker"
                else:
                    assert "recovery" not in data
                return
            archived = patch_onboard_deps.agent_metadata[test_uuid]
            assert archived.status == "active"
            lookup.assert_awaited_once_with(test_uuid)
        elif reactivated is not True:
            assert data["success"] is False
            if reactivated == "held":
                assert "docs/operations/archived-pause-recovery.md" in data["error"]
                assert data["recovery"]["reason"] == "archived_pause_pending"
            else:
                assert "reactivate" in data["error"]
            assert refresh.generations == {}
            assert (archived.status, archived.archived_at) == ("archived", "earlier")
            return
        assert data["success"] is True
        assert data["is_new"] is False
        assert data.get("auto_resumed") is True
        if verbose:
            assert data["identity_context"]["identity_status"] == "reactivated"
            assert any(call["tool"] == "process_agent_update" for call in data["next_calls"])
        assert data.get("previous_status") == "archived"
        assert "reactivated" in data.get("welcome", "").lower()
        assert archived.paused_at is None
        assert refresh.generations == {test_uuid: 1}
        assert (archived.status, archived.archived_at) == ("active", None)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", ["active", "waiting_input", "paused", "archived", "deleted", "missing"])
    async def test_post_release_binding_decides_onboard_status(
        self, patch_onboard_deps, mock_db, mock_redis, monkeypatch, status,
    ):
        from src import agent_metadata_persistence as persistence
        from src.mcp_handlers.identity import handlers
        from src.mcp_handlers.support.pause_ttl import WAITING_INPUT_GUIDANCE

        key = str(uuid.uuid4())
        mock_redis.get.return_value = {"agent_id": key, "display_agent_id": "ArchivedAgent"}
        mock_db.get_identity.return_value = SimpleNamespace(identity_id="i1", metadata={}, status="archived")
        mock_db.get_agent_label.return_value = "ArchivedAgent"
        mock_db.reactivate_archived_agent = AsyncMock(return_value="paused")
        # A release wins the registry reread, then the durable state changes again.
        row = SimpleNamespace(_registry_version=2, status="waiting_input" if status == "active" else "active",
                              archived_at=None, paused_at=None)
        monkeypatch.setattr(persistence, "agent_metadata", patch_onboard_deps.agent_metadata)
        monkeypatch.setattr(persistence, "_read_agent_metadata", AsyncMock(return_value=row))
        patch_onboard_deps.load_metadata_async = AsyncMock()
        if status == "missing":
            mock_db.read_authoritative_pause_binding.side_effect = ValueError("no durable identity")
        else:
            mock_db.read_authoritative_pause_binding.return_value = {
                "status": status, "pause_token": "new" if status == "paused" else None,
            }
        monkeypatch.setattr("src.cache.get_metadata_cache", lambda: AsyncMock())
        bind = AsyncMock()
        monkeypatch.setattr(handlers, "_perform_session_bind", bind)
        data = parse_result(await handlers.handle_onboard_v2({
            "client_session_id": "onboard-archived", "resume": True,
        }))
        mock_db.read_authoritative_pause_binding.assert_awaited_once_with(key)
        assert data["status"] == ("deleted" if status == "missing" else status)
        assert patch_onboard_deps.agent_metadata.get(key) is not row
        if status in ("archived", "deleted", "missing"):
            assert not data["success"] and data["recovery"]["reason"] == "reactivation_superseded"
            assert "client_session_id" not in data
            bind.assert_not_awaited()
            return
        assert data["success"] and data["client_session_id"]
        if status == "paused":
            assert "self_recovery" in data["recovery"]["action"]
        elif status == "waiting_input":
            assert data["next_step"] == WAITING_INPUT_GUIDANCE
        else:
            assert "recovery" not in data and data["next_step"] != WAITING_INPUT_GUIDANCE

    @pytest.mark.asyncio
    async def test_archived_token_without_explicit_resume_returns_s1c_reject(
        self, patch_onboard_deps, mock_db, mock_redis
    ):
        """S1-c short-circuits the old archived-token resume path.

        This still covers the old UnboundLocalError regression shape: a token
        without explicit resume must return a clean typed error before PATH 2.8
        can try to inspect archived-agent state.
        """
        from src.mcp_handlers.identity import handlers as identity_handlers

        archived_uuid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

        async def _fake_resolve(session_key, persist, resume, token_agent_uuid=None, **_):
            # Simulate PATH 2.8 rejecting an archived agent regardless of
            # the resume flag (matches real resolution.py:578-634 behavior).
            return {
                "resume_failed": True,
                "error": "resume_failed",
                "token_agent_uuid": token_agent_uuid,
                "message": (
                    f"Continuity token references agent {token_agent_uuid[:8]}... "
                    f"which is not active."
                ),
            }

        resolve_spy = AsyncMock(side_effect=_fake_resolve)
        extract_spy = MagicMock(return_value=archived_uuid)
        with patch.object(identity_handlers, "resolve_session_identity", resolve_spy), \
             patch.object(identity_handlers, "extract_token_agent_uuid", extract_spy):
            # Deliberately omit `resume` — exercises the Pydantic-default path.
            result = await identity_handlers.handle_onboard_v2({
                "client_session_id": "archived-token-no-resume",
                "continuity_token": "v1.fake.sig",
            })

        data = parse_result(result)
        assert data.get("success") is False
        assert data["status"] == "continuity_token_resume_rejected"
        assert data["tool"] == "onboard"
        recovery = data.get("recovery") or {}
        assert recovery.get("reason") == "continuity_token_resume_retired"
        resolve_spy.assert_not_awaited()
        extract_spy.assert_not_called()
        # Crucially: we did not raise. Before the fix this path produced
        # UnboundLocalError on session_key.


# ============================================================================
# handle_verify_trajectory_identity (lines 1884-1921)
# ============================================================================

class TestHandleVerifyTrajectoryIdentity:

    @pytest.mark.asyncio
    async def test_no_agent_uuid_returns_error(self):
        """verify_trajectory_identity with no identity returns error."""
        from src.mcp_handlers.identity.handlers import handle_verify_trajectory_identity

        with patch("src.mcp_handlers.context.get_context_agent_id", return_value=None):
            result = await handle_verify_trajectory_identity({})
        data = parse_result(result)

        assert data["success"] is False
        assert "identity" in data["error"].lower() or "resolved" in data["error"].lower()

    @pytest.mark.asyncio
    async def test_no_trajectory_signature_returns_error(self):
        """verify_trajectory_identity without trajectory_signature returns error."""
        from src.mcp_handlers.identity.handlers import handle_verify_trajectory_identity

        with patch("src.mcp_handlers.context.get_context_agent_id", return_value="uuid-123"):
            result = await handle_verify_trajectory_identity({})
        data = parse_result(result)

        assert data["success"] is False
        assert "trajectory_signature" in data["error"]

    @pytest.mark.asyncio
    async def test_invalid_trajectory_signature_type_returns_error(self):
        """verify_trajectory_identity with non-dict trajectory_signature returns error."""
        from src.mcp_handlers.identity.handlers import handle_verify_trajectory_identity

        with patch("src.mcp_handlers.context.get_context_agent_id", return_value="uuid-123"):
            result = await handle_verify_trajectory_identity({"trajectory_signature": "not a dict"})
        data = parse_result(result)

        assert data["success"] is False

    @pytest.mark.asyncio
    async def test_successful_verification(self):
        """verify_trajectory_identity succeeds with valid inputs."""
        from src.mcp_handlers.identity.handlers import handle_verify_trajectory_identity

        mock_sig = MagicMock()
        mock_verification_result = {
            "verified": True,
            "tiers": {"coherence": {"similarity": 0.9}, "lineage": {"similarity": 0.85}},
        }

        async def verify_ok(*args, **kwargs):
            return mock_verification_result

        with patch("src.mcp_handlers.context.get_context_agent_id", return_value="uuid-verify"), \
             patch("src.trajectory_identity.TrajectorySignature") as MockTrajSig, \
             patch("src.trajectory_identity.verify_trajectory_identity", new=verify_ok):
            MockTrajSig.from_dict.return_value = mock_sig

            result = await handle_verify_trajectory_identity({
                "trajectory_signature": {"preferences": {}, "stability_score": 0.9},
                "coherence_threshold": 0.7,
                "lineage_threshold": 0.6,
            })
        data = parse_result(result)

        assert data["success"] is True
        assert data["verified"] is True

    @pytest.mark.asyncio
    async def test_verification_error_result(self):
        """verify_trajectory_identity with error in result returns error."""
        from src.mcp_handlers.identity.handlers import handle_verify_trajectory_identity

        mock_sig = MagicMock()
        mock_verification_result = {"error": "No genesis signature found"}

        async def verify_error(*args, **kwargs):
            return mock_verification_result

        with patch("src.mcp_handlers.context.get_context_agent_id", return_value="uuid-verify"), \
             patch("src.trajectory_identity.TrajectorySignature") as MockTrajSig, \
             patch("src.trajectory_identity.verify_trajectory_identity", new=verify_error):
            MockTrajSig.from_dict.return_value = mock_sig

            result = await handle_verify_trajectory_identity({
                "trajectory_signature": {"preferences": {}},
            })
        data = parse_result(result)

        assert data["success"] is False

    @pytest.mark.asyncio
    async def test_verification_exception_returns_error(self):
        """verify_trajectory_identity exception returns error (lines 1919-1921)."""
        from src.mcp_handlers.identity.handlers import handle_verify_trajectory_identity

        mock_sig = MagicMock()

        async def verify_boom(*args, **kwargs):
            raise Exception("Verification module error")

        with patch("src.mcp_handlers.context.get_context_agent_id", return_value="uuid-verify"), \
             patch("src.trajectory_identity.TrajectorySignature") as MockTrajSig, \
             patch("src.trajectory_identity.verify_trajectory_identity", new=verify_boom):
            MockTrajSig.from_dict.return_value = mock_sig

            result = await handle_verify_trajectory_identity({
                "trajectory_signature": {"preferences": {}},
            })
        data = parse_result(result)

        assert data["success"] is False
        error_msg = data.get("error", "").lower()
        assert "failed" in error_msg or "verification" in error_msg


# ============================================================================
# handle_get_trajectory_status (lines 1938-1966)
# ============================================================================

class TestHandleGetTrajectoryStatus:

    @pytest.mark.asyncio
    async def test_no_agent_uuid_returns_error(self):
        """get_trajectory_status with no identity returns error."""
        from src.mcp_handlers.identity.handlers import handle_get_trajectory_status

        with patch("src.mcp_handlers.context.get_context_agent_id", return_value=None):
            result = await handle_get_trajectory_status({})
        data = parse_result(result)

        assert data["success"] is False

    @pytest.mark.asyncio
    async def test_successful_status(self):
        """get_trajectory_status returns status info."""
        from src.mcp_handlers.identity.handlers import handle_get_trajectory_status

        mock_status_result = {
            "has_genesis": True,
            "has_current": True,
            "lineage_similarity": 0.85,
        }

        mock_db = AsyncMock()
        mock_db.get_identity.return_value = SimpleNamespace(
            identity_id="i1", metadata={"total_updates": 20}
        )

        mock_trust_tier = {"tier": 2, "name": "stable"}

        with patch("src.mcp_handlers.context.get_context_agent_id", return_value="uuid-status"), \
             patch("src.trajectory_identity.get_trajectory_status", new_callable=AsyncMock, return_value=mock_status_result), \
             patch("src.trajectory_identity.compute_trust_tier", return_value=mock_trust_tier), \
             patch("src.db.get_db", return_value=mock_db):
            result = await handle_get_trajectory_status({})
        data = parse_result(result)

        assert data["success"] is True
        assert data["has_genesis"] is True
        assert "trust_tier" in data

    @pytest.mark.asyncio
    async def test_status_error_result(self):
        """get_trajectory_status with error in result returns error."""
        from src.mcp_handlers.identity.handlers import handle_get_trajectory_status

        mock_status_result = {"error": "Agent has no trajectory data"}

        with patch("src.mcp_handlers.context.get_context_agent_id", return_value="uuid-status"), \
             patch("src.trajectory_identity.get_trajectory_status", new_callable=AsyncMock, return_value=mock_status_result):
            result = await handle_get_trajectory_status({})
        data = parse_result(result)

        assert data["success"] is False

    @pytest.mark.asyncio
    async def test_status_exception_returns_error(self):
        """get_trajectory_status exception returns error (lines 1964-1966)."""
        from src.mcp_handlers.identity.handlers import handle_get_trajectory_status

        with patch("src.mcp_handlers.context.get_context_agent_id", return_value="uuid-status"), \
             patch("src.trajectory_identity.get_trajectory_status", side_effect=Exception("Module error")):
            result = await handle_get_trajectory_status({})
        data = parse_result(result)

        assert data["success"] is False
        assert "failed" in data["error"].lower()

    @pytest.mark.asyncio
    async def test_trust_tier_exception_non_blocking(self):
        """trust_tier computation failure does not block status response (lines 1959-1960)."""
        from src.mcp_handlers.identity.handlers import handle_get_trajectory_status

        mock_status_result = {
            "has_genesis": True,
            "has_current": False,
        }

        with patch("src.mcp_handlers.context.get_context_agent_id", return_value="uuid-status"), \
             patch("src.trajectory_identity.get_trajectory_status", new_callable=AsyncMock, return_value=mock_status_result), \
             patch("src.trajectory_identity.compute_trust_tier", side_effect=Exception("No trust data")), \
             patch("src.db.get_db", side_effect=Exception("DB down")):
            result = await handle_get_trajectory_status({})
        data = parse_result(result)

        assert data["success"] is True
        assert data["has_genesis"] is True
        # trust_tier should not be present since computation failed
        assert "trust_tier" not in data


# ============================================================================
# Additional coverage: set_agent_label structured_id migration (lines 611-621)
# ============================================================================

class TestIdentityAdapterStructuredIdRegeneration:

    @pytest.fixture
    def patch_identity_regen_deps(self, mock_db, mock_redis, mock_raw_redis):
        """Patch deps for structured_id regeneration tests."""
        async def _get_raw():
            return mock_raw_redis

        mock_server = MagicMock()

        with patch("src.mcp_handlers.identity.persistence._redis_cache", None), \
             patch("src.cache.get_session_cache", return_value=mock_redis), \
             patch("src.mcp_handlers.identity.handlers.get_db", return_value=mock_db), \
             patch("src.mcp_handlers.identity.resolution.get_db", return_value=mock_db), \
             patch("src.mcp_handlers.identity.persistence.get_db", return_value=mock_db), \
             patch("src.cache.redis_client.get_redis", new=_get_raw), \
             patch("src.mcp_handlers.context.get_mcp_session_id", return_value=None), \
             patch("src.mcp_handlers.context.get_context_session_key", return_value=None), \
             patch("src.mcp_handlers.context.get_context_agent_id", return_value=None), \
             patch("src.mcp_handlers.context.update_context_agent_id"), \
             patch("src.mcp_handlers.shared.get_mcp_server", return_value=mock_server):
            yield mock_server

    @pytest.mark.asyncio
    async def test_structured_id_regenerated_when_model_doesnt_match(self, patch_identity_regen_deps, mock_db, mock_redis):
        """structured_id is regenerated when model_type doesn't match existing ID (lines 1327-1342)."""
        from src.mcp_handlers.identity.handlers import handle_identity_adapter

        mock_redis.get.return_value = None
        mock_db.get_session.return_value = None
        mock_db.find_agent_by_label.return_value = None

        # Get the mock server from the fixture
        mock_server = patch_identity_regen_deps

        # We need the handler to create a new identity first, then check metadata
        # The trick is the metadata needs to exist AFTER resolve_session_identity runs
        original_resolve = None

        async def resolve_side_effect(*args, **kwargs):
            # Simulate creating a new identity and populating metadata
            agent_uuid = str(uuid.uuid4())
            agent_id = "Claude_Opus_4_20260207"
            meta = SimpleNamespace(
                label=None,
                structured_id="generic_id_1"  # Doesn't contain "claude"
            )
            mock_server.agent_metadata[agent_uuid] = meta
            return {
                "agent_id": agent_id,
                "agent_uuid": agent_uuid,
                "label": None,
                "created": True,
                "persisted": False,
                "source": "memory_only",
            }

        with patch("src.mcp_handlers.identity.handlers.resolve_session_identity", side_effect=resolve_side_effect), \
             patch("src.mcp_handlers.support.naming_helpers.detect_interface_context", return_value={"type": "test"}), \
             patch("src.mcp_handlers.support.naming_helpers.generate_structured_id", return_value="claude_opus_1"), \
             patch("src.mcp_handlers.context.get_context_client_hint", return_value="cursor"):

            result = await handle_identity_adapter({
                "client_session_id": "regen-struct-id",
                "model_type": "claude-opus-4",
                "force_new": True,  # Skip base key lookup
            })
        data = parse_result(result)

        assert data["success"] is True


# ============================================================================
# Additional coverage: onboard force_new with model normalization branches
# ============================================================================

class TestOnboardForceNewModelNormalization:

    @pytest.fixture
    def patch_onboard_force_deps(self, mock_db, mock_redis, mock_raw_redis):
        """Patch deps for onboard force_new model tests."""
        async def _get_raw():
            return mock_raw_redis

        mock_server = MagicMock()
        mock_server.agent_metadata = {}

        with patch("src.mcp_handlers.identity.persistence._redis_cache", None), \
             patch("src.cache.get_session_cache", return_value=mock_redis), \
             patch("src.mcp_handlers.identity.handlers.get_db", return_value=mock_db), \
             patch("src.mcp_handlers.identity.resolution.get_db", return_value=mock_db), \
             patch("src.mcp_handlers.identity.persistence.get_db", return_value=mock_db), \
             patch("src.cache.redis_client.get_redis", new=_get_raw), \
             patch("src.mcp_handlers.context.get_mcp_session_id", return_value=None), \
             patch("src.mcp_handlers.context.get_context_session_key", return_value="force-ctx-key"), \
             patch("src.mcp_handlers.context.get_context_agent_id", return_value=None), \
             patch("src.mcp_handlers.context.get_context_client_hint", return_value="test"), \
             patch("src.mcp_handlers.context.update_context_agent_id"), \
             patch("src.mcp_handlers.shared.get_mcp_server", return_value=mock_server), \
             patch("src.mcp_handlers.identity.shared._register_uuid_prefix"):
            yield mock_server

    @pytest.mark.asyncio
    async def test_force_new_gemini_normalization(self, patch_onboard_force_deps, mock_db, mock_redis):
        """onboard(force_new=true, model_type='gemini-pro') normalizes to 'gemini' (line 1574-1575)."""
        from src.mcp_handlers.identity.handlers import handle_onboard_v2

        mock_redis.get.return_value = None
        mock_db.get_session.return_value = None
        mock_db.find_agent_by_label.return_value = None
        mock_db.get_identity.return_value = SimpleNamespace(identity_id="new-ident", metadata={})

        result = await handle_onboard_v2({
            "client_session_id": "force-gemini",
            "force_new": True,
            "model_type": "gemini-pro-1.5",
        })
        data = parse_result(result)
        assert data["success"] is True

    @pytest.mark.asyncio
    async def test_force_new_gpt_normalization(self, patch_onboard_force_deps, mock_db, mock_redis):
        """onboard(force_new=true, model_type='gpt-4') normalizes to 'gpt' (line 1576-1577)."""
        from src.mcp_handlers.identity.handlers import handle_onboard_v2

        mock_redis.get.return_value = None
        mock_db.get_session.return_value = None
        mock_db.find_agent_by_label.return_value = None
        mock_db.get_identity.return_value = SimpleNamespace(identity_id="new-ident", metadata={})

        result = await handle_onboard_v2({
            "client_session_id": "force-gpt",
            "force_new": True,
            "model_type": "gpt-4-turbo",
        })
        data = parse_result(result)
        assert data["success"] is True

    @pytest.mark.asyncio
    async def test_force_new_llama_normalization(self, patch_onboard_force_deps, mock_db, mock_redis):
        """onboard(force_new=true, model_type='llama-3') normalizes to 'llama' (line 1578-1579)."""
        from src.mcp_handlers.identity.handlers import handle_onboard_v2

        mock_redis.get.return_value = None
        mock_db.get_session.return_value = None
        mock_db.find_agent_by_label.return_value = None
        mock_db.get_identity.return_value = SimpleNamespace(identity_id="new-ident", metadata={})

        result = await handle_onboard_v2({
            "client_session_id": "force-llama",
            "force_new": True,
            "model_type": "llama-3.1-70b",
        })
        data = parse_result(result)
        assert data["success"] is True


# ============================================================================
# Additional coverage: onboard resolve_session_identity failure in force_new (lines 1632-1634)
# ============================================================================

class TestOnboardResolveSessionIdentityFailure:

    @pytest.fixture
    def patch_onboard_resolve_fail_deps(self, mock_db, mock_redis, mock_raw_redis):
        async def _get_raw():
            return mock_raw_redis

        mock_server = MagicMock()
        mock_server.agent_metadata = {}

        with patch("src.mcp_handlers.identity.persistence._redis_cache", None), \
             patch("src.cache.get_session_cache", return_value=mock_redis), \
             patch("src.mcp_handlers.identity.handlers.get_db", return_value=mock_db), \
             patch("src.mcp_handlers.identity.resolution.get_db", return_value=mock_db), \
             patch("src.mcp_handlers.identity.persistence.get_db", return_value=mock_db), \
             patch("src.cache.redis_client.get_redis", new=_get_raw), \
             patch("src.mcp_handlers.context.get_mcp_session_id", return_value=None), \
             patch("src.mcp_handlers.context.get_context_session_key", return_value="ctx-key"), \
             patch("src.mcp_handlers.context.get_context_agent_id", return_value=None), \
             patch("src.mcp_handlers.context.get_context_client_hint", return_value="test"), \
             patch("src.mcp_handlers.context.update_context_agent_id"), \
             patch("src.mcp_handlers.shared.get_mcp_server", return_value=mock_server), \
             patch("src.mcp_handlers.identity.shared._register_uuid_prefix"):
            yield mock_server

    @pytest.mark.asyncio
    async def test_force_new_resolve_exception_returns_error(self, patch_onboard_resolve_fail_deps, mock_db, mock_redis):
        """When force_new + resolve_session_identity raises, returns error (lines 1632-1634)."""
        from src.mcp_handlers.identity.handlers import handle_onboard_v2

        with patch("src.mcp_handlers.identity.handlers.resolve_session_identity", side_effect=Exception("Resolve failed")):
            result = await handle_onboard_v2({
                "client_session_id": "force-resolve-fail",
                "force_new": True,
            })
        data = parse_result(result)

        assert data.get("success") is False
        assert "failed" in data.get("error", "").lower()


# ============================================================================
# Additional coverage: onboard already-persisted fresh identity (line 1603)
# ============================================================================

class TestOnboardAlreadyPersistedFreshIdentity:

    @pytest.fixture
    def patch_onboard_persisted_deps(self, mock_db, mock_redis, mock_raw_redis):
        async def _get_raw():
            return mock_raw_redis

        mock_server = MagicMock()
        mock_server.agent_metadata = {}

        with patch("src.mcp_handlers.identity.persistence._redis_cache", None), \
             patch("src.cache.get_session_cache", return_value=mock_redis), \
             patch("src.mcp_handlers.identity.handlers.get_db", return_value=mock_db), \
             patch("src.mcp_handlers.identity.resolution.get_db", return_value=mock_db), \
             patch("src.mcp_handlers.identity.persistence.get_db", return_value=mock_db), \
             patch("src.cache.redis_client.get_redis", new=_get_raw), \
             patch("src.mcp_handlers.context.get_mcp_session_id", return_value=None), \
             patch("src.mcp_handlers.context.get_context_session_key", return_value="ctx-key"), \
             patch("src.mcp_handlers.context.get_context_agent_id", return_value=None), \
             patch("src.mcp_handlers.context.get_context_client_hint", return_value="test"), \
             patch("src.mcp_handlers.context.update_context_agent_id"), \
             patch("src.mcp_handlers.shared.get_mcp_server", return_value=mock_server), \
             patch("src.mcp_handlers.identity.shared._register_uuid_prefix"):
            yield mock_server

    @pytest.mark.legacy_identity_defaults
    @pytest.mark.asyncio
    async def test_fresh_identity_already_persisted(self, patch_onboard_persisted_deps, mock_db, mock_redis):
        """When fresh identity is already persisted, ensure_agent_persisted returns False (line 1603)."""
        from src.mcp_handlers.identity.handlers import handle_onboard_v2

        mock_redis.get.return_value = None
        mock_db.get_session.return_value = None
        mock_db.find_agent_by_label.return_value = None

        # ensure_agent_persisted returns False (already persisted)
        with patch("src.mcp_handlers.identity.handlers.ensure_agent_persisted", new_callable=AsyncMock, return_value=False):
            result = await handle_onboard_v2({"client_session_id": "already-persisted"})
        data = parse_result(result)

        assert data["success"] is True
        assert data["is_new"] is True


# ============================================================================
# Additional coverage: update_context_agent_id exception paths
# ============================================================================

class TestContextUpdateExceptions:

    @pytest.fixture
    def patch_ctx_deps(self, mock_db, mock_redis, mock_raw_redis):
        async def _get_raw():
            return mock_raw_redis

        mock_server = MagicMock()
        mock_server.agent_metadata = {}

        with patch("src.mcp_handlers.identity.persistence._redis_cache", None), \
             patch("src.cache.get_session_cache", return_value=mock_redis), \
             patch("src.mcp_handlers.identity.handlers.get_db", return_value=mock_db), \
             patch("src.mcp_handlers.identity.resolution.get_db", return_value=mock_db), \
             patch("src.mcp_handlers.identity.persistence.get_db", return_value=mock_db), \
             patch("src.cache.redis_client.get_redis", new=_get_raw), \
             patch("src.mcp_handlers.context.get_mcp_session_id", return_value=None), \
             patch("src.mcp_handlers.context.get_context_session_key", return_value=None), \
             patch("src.mcp_handlers.context.get_context_agent_id", return_value=None), \
             patch("src.mcp_handlers.shared.get_mcp_server", return_value=mock_server):
            yield mock_server

    @pytest.mark.asyncio
    async def test_identity_adapter_context_update_exception(self, patch_ctx_deps, mock_db, mock_redis):
        """update_context_agent_id failure is swallowed in identity adapter (lines 1314-1315)."""
        from src.mcp_handlers.identity.handlers import handle_identity_adapter

        mock_redis.get.return_value = None
        mock_db.get_session.return_value = None
        mock_db.find_agent_by_label.return_value = None

        with patch("src.mcp_handlers.context.update_context_agent_id", side_effect=Exception("Context error")):
            result = await handle_identity_adapter({
                "client_session_id": "ctx-fail-test",
                "force_new": True,
            })
        data = parse_result(result)

        assert data["success"] is True



# ============================================================================
# Additional coverage: onboard structured_id fallback (lines 1752-1763)
# ============================================================================

class TestOnboardStructuredIdFallback:

    @pytest.fixture
    def patch_sid_deps(self, mock_db, mock_redis, mock_raw_redis):
        async def _get_raw():
            return mock_raw_redis

        def _discard_task(coro, **kwargs):
            try:
                coro.close()
            except Exception:
                pass
            task = MagicMock()
            task.cancel = MagicMock()
            return task

        mock_server = MagicMock()
        mock_server.agent_metadata = {}

        with patch("src.mcp_handlers.identity.persistence._redis_cache", None), \
             patch("src.cache.get_session_cache", return_value=mock_redis), \
             patch("src.mcp_handlers.identity.handlers.get_db", return_value=mock_db), \
             patch("src.mcp_handlers.identity.resolution.get_db", return_value=mock_db), \
             patch("src.mcp_handlers.identity.persistence.get_db", return_value=mock_db), \
             patch("src.cache.redis_client.get_redis", new=_get_raw), \
             patch("src.mcp_handlers.context.get_mcp_session_id", return_value=None), \
             patch("src.mcp_handlers.context.get_context_session_key", return_value="ctx"), \
             patch("src.mcp_handlers.context.get_context_agent_id", return_value=None), \
             patch("src.mcp_handlers.context.get_context_client_hint", return_value="test"), \
             patch("src.mcp_handlers.context.update_context_agent_id"), \
             patch("asyncio.create_task", side_effect=_discard_task), \
             patch("src.mcp_handlers.shared.get_mcp_server", return_value=mock_server), \
             patch("src.mcp_handlers.identity.shared._register_uuid_prefix"):
            yield mock_server

    @pytest.mark.asyncio
    async def test_structured_id_from_metadata_lookup(self, patch_sid_deps, mock_db, mock_redis, mock_raw_redis):
        """When agent_id == agent_uuid, falls back to metadata for structured_id (lines 1752-1759)."""
        from src.mcp_handlers.identity.handlers import handle_onboard_v2

        mock_server = patch_sid_deps
        test_uuid = str(uuid.uuid4())

        # Force resume path where agent_id might equal agent_uuid
        mock_redis.get.return_value = {
            "agent_id": test_uuid,
            "display_agent_id": test_uuid,  # Same as UUID -> triggers fallback
        }
        mock_db.get_identity.return_value = SimpleNamespace(identity_id="i1", metadata={})
        mock_db.get_agent_label.return_value = None

        # Add metadata with structured_id
        meta = SimpleNamespace(structured_id="custom_agent_1")
        mock_server.agent_metadata[test_uuid] = meta

        # resume=True to reuse old UUID (escape hatch) — tests structured_id fallback
        result = await handle_onboard_v2({"client_session_id": "sid-fallback", "resume": True})
        data = parse_result(result)

        assert data["success"] is True
        # structured_id should be from metadata
        assert data.get("agent_id") == "custom_agent_1"

    @pytest.mark.asyncio
    async def test_structured_id_uuid_prefix_fallback(self, patch_sid_deps, mock_db, mock_redis, mock_raw_redis):
        """When no structured_id anywhere, falls back to agent_{uuid[:8]} (line 1763)."""
        from src.mcp_handlers.identity.handlers import handle_onboard_v2

        mock_server = patch_sid_deps
        test_uuid = str(uuid.uuid4())

        mock_redis.get.return_value = {
            "agent_id": test_uuid,
            "display_agent_id": test_uuid,  # Same as UUID
        }
        mock_db.get_identity.return_value = SimpleNamespace(identity_id="i1", metadata={})
        mock_db.get_agent_label.return_value = None

        # resume=True to reuse old UUID — tests uuid prefix fallback
        result = await handle_onboard_v2({"client_session_id": "uuid-prefix-fallback", "resume": True})
        data = parse_result(result)

        assert data["success"] is True
        assert data.get("agent_id", "").startswith("agent_")


# ============================================================================
# Additional coverage: onboard pin/uuid_prefix exception paths (lines 1686-1698)
# ============================================================================

class TestOnboardPinAndPrefixExceptions:

    @pytest.fixture
    def patch_pin_deps(self, mock_db, mock_redis, mock_raw_redis):
        async def _get_raw():
            return mock_raw_redis

        mock_server = MagicMock()
        mock_server.agent_metadata = {}

        with patch("src.mcp_handlers.identity.persistence._redis_cache", None), \
             patch("src.cache.get_session_cache", return_value=mock_redis), \
             patch("src.mcp_handlers.identity.handlers.get_db", return_value=mock_db), \
             patch("src.mcp_handlers.identity.resolution.get_db", return_value=mock_db), \
             patch("src.mcp_handlers.identity.persistence.get_db", return_value=mock_db), \
             patch("src.cache.redis_client.get_redis", new=_get_raw), \
             patch("src.mcp_handlers.context.get_mcp_session_id", return_value=None), \
             patch("src.mcp_handlers.context.get_context_session_key", return_value="ctx"), \
             patch("src.mcp_handlers.context.get_context_agent_id", return_value=None), \
             patch("src.mcp_handlers.context.get_context_client_hint", return_value="test"), \
             patch("src.mcp_handlers.context.update_context_agent_id"), \
             patch("src.mcp_handlers.shared.get_mcp_server", return_value=mock_server):
            yield mock_server

    @pytest.mark.asyncio
    async def test_uuid_prefix_import_error_handled(self, patch_pin_deps, mock_db, mock_redis, mock_raw_redis):
        """ImportError for _register_uuid_prefix is swallowed (lines 1686-1687)."""
        from src.mcp_handlers.identity.handlers import handle_onboard_v2

        test_uuid = str(uuid.uuid4())
        mock_redis.get.return_value = {
            "agent_id": test_uuid,
            "display_agent_id": "Claude_20260207",
        }
        mock_db.get_identity.return_value = SimpleNamespace(identity_id="i1", metadata={})
        mock_db.get_agent_label.return_value = None

        with patch("src.mcp_handlers.identity.shared._register_uuid_prefix", side_effect=ImportError("not found")):
            result = await handle_onboard_v2({"client_session_id": "prefix-import-fail"})
        data = parse_result(result)

        assert data["success"] is True

    @pytest.mark.asyncio
    async def test_set_onboard_pin_exception_handled(self, patch_pin_deps, mock_db, mock_redis, mock_raw_redis):
        """set_onboard_pin exception is swallowed (lines 1697-1698)."""
        from src.mcp_handlers.identity.handlers import handle_onboard_v2

        test_uuid = str(uuid.uuid4())
        mock_redis.get.return_value = {
            "agent_id": test_uuid,
            "display_agent_id": "Claude_20260207",
        }
        mock_db.get_identity.return_value = SimpleNamespace(identity_id="i1", metadata={})
        mock_db.get_agent_label.return_value = None

        with patch("src.mcp_handlers.identity.shared._register_uuid_prefix"), \
             patch("src.mcp_handlers.identity.handlers.set_onboard_pin", side_effect=Exception("Pin error")):
            result = await handle_onboard_v2({"client_session_id": "pin-exception"})
        data = parse_result(result)

        assert data["success"] is True


# ============================================================================
# identity(agent_uuid=...) direct UUID lookup (PATH 0)
# ============================================================================

class TestIdentityAgentUuidDirectLookup:

    @pytest.fixture
    def patch_uuid_deps(self, mock_db, mock_redis, mock_raw_redis):
        """Patch deps for agent_uuid direct lookup tests."""
        async def _get_raw():
            return mock_raw_redis

        mock_server = MagicMock()
        mock_server.agent_metadata = {}

        with patch("src.mcp_handlers.identity.persistence._redis_cache", None), \
             patch("src.cache.get_session_cache", return_value=mock_redis), \
             patch("src.mcp_handlers.identity.handlers.get_db", return_value=mock_db), \
             patch("src.mcp_handlers.identity.resolution.get_db", return_value=mock_db), \
             patch("src.mcp_handlers.identity.persistence.get_db", return_value=mock_db), \
             patch("src.cache.redis_client.get_redis", new=_get_raw), \
             patch("src.mcp_handlers.context.get_mcp_session_id", return_value=None), \
             patch("src.mcp_handlers.context.get_context_session_key", return_value=None), \
             patch("src.mcp_handlers.context.get_context_agent_id", return_value=None), \
             patch("src.mcp_handlers.context.update_context_agent_id"), \
             patch("src.mcp_handlers.shared.get_mcp_server", return_value=mock_server):
            yield mock_server

    @pytest.mark.legacy_identity_defaults
    @pytest.mark.asyncio
    async def test_agent_uuid_resumes_active_agent(self, patch_uuid_deps, mock_db, mock_redis):
        """identity(agent_uuid=...) should resume an active agent directly."""
        from src.mcp_handlers.identity.handlers import handle_identity_adapter

        test_uuid = str(uuid.uuid4())

        with patch("src.mcp_handlers.identity.handlers._agent_exists_in_postgres", new_callable=AsyncMock, return_value=True), \
             patch("src.mcp_handlers.identity.handlers._get_agent_status", new_callable=AsyncMock, return_value="active"), \
             patch("src.mcp_handlers.identity.handlers._get_agent_id_from_metadata", new_callable=AsyncMock, return_value="Claude_20260415"), \
             patch("src.mcp_handlers.identity.handlers._get_agent_label", new_callable=AsyncMock, return_value="Vigil"), \
             patch("src.mcp_handlers.identity.handlers._cache_session", new_callable=AsyncMock):
            result = await handle_identity_adapter({
                "client_session_id": "uuid-direct-test",
                "agent_uuid": test_uuid,
                "resume": True,
            })
        data = parse_result(result)

        assert data["success"] is True
        assert data["uuid"] == test_uuid
        assert data.get("resumed") is True
        assert data.get("resumed_by_uuid") is True

    @pytest.mark.legacy_identity_defaults
    @pytest.mark.asyncio
    async def test_agent_uuid_not_found_returns_error(self, patch_uuid_deps, mock_db, mock_redis):
        """identity(agent_uuid=...) should fail if UUID not in DB."""
        from src.mcp_handlers.identity.handlers import handle_identity_adapter

        test_uuid = str(uuid.uuid4())

        with patch("src.mcp_handlers.identity.handlers._agent_exists_in_postgres", new_callable=AsyncMock, return_value=False):
            result = await handle_identity_adapter({
                "client_session_id": "uuid-missing-test",
                "agent_uuid": test_uuid,
                "resume": True,
            })
        data = parse_result(result)

        assert data["success"] is False
        assert "not found" in data.get("error", "").lower()

    @pytest.mark.legacy_identity_defaults
    @pytest.mark.asyncio
    async def test_agent_uuid_not_active_returns_error(self, patch_uuid_deps, mock_db, mock_redis):
        """identity(agent_uuid=...) should fail if agent exists but is archived."""
        from src.mcp_handlers.identity.handlers import handle_identity_adapter

        test_uuid = str(uuid.uuid4())

        with patch("src.mcp_handlers.identity.handlers._agent_exists_in_postgres", new_callable=AsyncMock, return_value=True), \
             patch("src.mcp_handlers.identity.handlers._get_agent_status", new_callable=AsyncMock, return_value="archived"):
            result = await handle_identity_adapter({
                "client_session_id": "uuid-archived-test",
                "agent_uuid": test_uuid,
                "resume": True,
            })
        data = parse_result(result)

        assert data["success"] is False
        assert "not active" in data.get("error", "").lower()

    @pytest.mark.asyncio
    async def test_agent_uuid_ignored_when_resume_false(self, patch_uuid_deps, mock_db, mock_redis):
        """agent_uuid should be ignored when resume=false (follows normal flow)."""
        from src.mcp_handlers.identity.handlers import handle_identity_adapter

        test_uuid = str(uuid.uuid4())
        mock_redis.get.return_value = None
        mock_db.get_session.return_value = None

        result = await handle_identity_adapter({
            "client_session_id": "uuid-no-resume",
            "agent_uuid": test_uuid,
            "resume": False,
        })
        data = parse_result(result)

        # Should create a new identity, not resume the provided UUID
        assert data["success"] is True
        assert data["uuid"] != test_uuid
