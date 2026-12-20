"""agent(action='delete', backup_first=true) writes no credential to its backup.

The backup used to be ``AgentMetadata.to_dict()`` whole, written at the
process umask (typically 0644) into ``data/archives/``, so the agent's
``api_key`` and its bound session key (a keyed client_session_id, which is a
bearer credential) sat in a file other local users could read. The backup now
holds the allowlisted view from ``src.agent_metadata_redaction`` and is
created 0600 in a 0700 directory.

Every test seeds a real AgentMetadata with sentinel secrets and searches the
raw bytes of the file the handler wrote.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from src.agent_metadata_model import AgentMetadata
from tests.helpers import make_mock_server, patch_agent_storage, patch_lifecycle_server
from tests.lifecycle_auth import operator_caller

AGENT = "1111aaaa-1111-4111-8111-1111aaaa1111"
PARENT = "2222bbbb-2222-4222-8222-2222bbbb2222"
# Shaped like a keyed id (agent-{uuid12}-{20 base32 chars}) so classify()
# treats it as the bearer credential it stands in for.
KEYED_SESSION = "agent-1111aaaa-111-sentinelsecrettagzzz"

SECRETS = {
    "api_key": "APIKEYSENTINEL-9f8e7d6c5b4a",
    "session_tag": "sentinelsecrettagzzz",
    "notes": "NOTESSENTINELVALUE01",
    "purpose": "PURPOSESENTINEL0000000001",
    "reason": "REASONSENTINEL01",
    "condition": "CONDSENTINEL0001",
    "preference": "PREFSENTINEL01",
}


def _meta(active_session_key: str | None = KEYED_SESSION) -> AgentMetadata:
    meta = AgentMetadata(
        agent_id=AGENT,
        status="active",
        created_at="2026-12-01T00:00:00+00:00",
        last_update="2026-12-09T00:00:00+00:00",
        total_updates=3,
        tags=["backup-test"],
        notes=f"rotate with api_key={SECRETS['notes']} or {SECRETS['api_key']}",
        parent_agent_id=PARENT,
        spawn_reason="explicit",
        api_key=SECRETS["api_key"],
        active_session_key=active_session_key,
        session_bound_at="2026-12-09T00:00:00+00:00",
        thread_id="t-0123456789abcdef",
        node_index=2,
        purpose=f"uses sk-{SECRETS['purpose']} daily, session {KEYED_SESSION}",
        agent_uuid=AGENT,
        public_agent_id="Backup_Test",
        label="backup-test",
        preferences={"verbosity": "compact", "webhook_token": SECRETS["preference"]},
    )
    # Set directly: add_lifecycle_event would also broadcast.
    meta.lifecycle_events = [{
        "event": "paused",
        "timestamp": "2026-12-08T00:00:00+00:00",
        "reason": f"password={SECRETS['reason']}",
        "actuation_id": "act-1",
        "client_session_id": KEYED_SESSION,
    }]
    meta.dialectic_conditions = [{
        "type": "complexity_limit",
        "value": 0.3,
        "condition": f"secret: {SECRETS['condition']}",
    }]
    meta.recent_update_timestamps = ["2026-12-09T00:00:00+00:00"]
    meta.recent_decisions = ["proceed"]
    return meta


async def _delete(tmp_path: Path, meta: AgentMetadata) -> dict:
    from src.mcp_handlers.lifecycle.mutation import handle_delete_agent

    server = make_mock_server(project_root=str(tmp_path))
    server.agent_metadata = {AGENT: meta}
    with operator_caller(), \
         patch_lifecycle_server(server, require_registered=(AGENT, None)), \
         patch_agent_storage() as storage, \
         patch("src.agent_metadata_model._emit_lifecycle_event"), \
         patch("src.mcp_handlers.lifecycle.mutation._invalidate_agent_cache", new_callable=AsyncMock):
        storage.delete_agent = AsyncMock(return_value=True)
        result = await handle_delete_agent(
            {"agent_id": AGENT, "confirm": True, "backup_first": True}
        )
    body = json.loads(result[0].text)
    assert body["success"] is True, body
    assert body["archived"] is True, body
    return body


def _mode(path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


@pytest.mark.asyncio
async def test_backup_carries_no_credential(tmp_path):
    body = await _delete(tmp_path, _meta())

    raw = Path(body["backup_path"]).read_text(encoding="utf-8")
    for name, value in SECRETS.items():
        assert value not in raw, f"{name} sentinel leaked into the backup"
    assert KEYED_SESSION not in raw
    metadata = json.loads(raw)["metadata"]
    for key in ("api_key", "active_session_key", "client_session_id", "webhook_token"):
        assert f'"{key}"' not in json.dumps(metadata), key


@pytest.mark.asyncio
async def test_backup_is_private_on_disk(tmp_path):
    body = await _delete(tmp_path, _meta())

    backup = Path(body["backup_path"])
    assert backup.parent == tmp_path / "data" / "archives"
    assert _mode(backup) == 0o600
    assert _mode(backup.parent) == 0o700


@pytest.mark.asyncio
async def test_backup_keeps_what_an_operator_needs(tmp_path):
    body = await _delete(tmp_path, _meta())

    backup = json.loads(Path(body["backup_path"]).read_text(encoding="utf-8"))
    assert backup["agent_id"] == AGENT
    assert backup["backed_up_at"]
    metadata = backup["metadata"]
    assert metadata["agent_id"] == AGENT
    assert metadata["agent_uuid"] == AGENT
    assert metadata["public_agent_id"] == "Backup_Test"
    assert metadata["label"] == "backup-test"
    assert metadata["status"] == "active"
    assert metadata["created_at"] == "2026-12-01T00:00:00+00:00"
    assert metadata["tags"] == ["backup-test"]
    assert metadata["total_updates"] == 3
    assert metadata["recent_decisions"] == ["proceed"]
    assert metadata["parent_agent_id"] == PARENT
    assert metadata["spawn_reason"] == "explicit"
    assert metadata["thread_id"] == "t-0123456789abcdef"
    assert metadata["node_index"] == 2
    assert metadata["session_bound_at"] == "2026-12-09T00:00:00+00:00"
    assert metadata["preferences"] == {"verbosity": "compact"}
    assert metadata["notes"] == "rotate with api_key=[REDACTED] or [REDACTED]"
    ref = "csid:" + hashlib.sha256(KEYED_SESSION.encode()).hexdigest()[:24]
    assert ref in metadata["purpose"]
    assert metadata["lifecycle_events"] == [{
        "event": "paused",
        "timestamp": "2026-12-08T00:00:00+00:00",
        "reason": "password=[REDACTED]",
        "actuation_id": "act-1",
    }]
    assert metadata["dialectic_conditions"][0]["type"] == "complexity_limit"
    assert metadata["dialectic_conditions"][0]["value"] == 0.3
    # The keyed session id survives only as the reference audit.events holds.
    assert metadata["active_session_ref"] == ref


@pytest.mark.asyncio
async def test_unkeyed_session_key_is_left_out(tmp_path):
    transport = "mcp:TRANSPORTSENTINEL0001"
    meta = _meta(transport)
    meta.notes = f"bound to {transport}"

    body = await _delete(tmp_path, meta)

    raw = Path(body["backup_path"]).read_text(encoding="utf-8")
    assert "TRANSPORTSENTINEL0001" not in raw
    assert json.loads(raw)["metadata"]["active_session_ref"] is None


@pytest.mark.asyncio
async def test_same_second_backups_do_not_overwrite_each_other(tmp_path):
    from src.mcp_handlers.lifecycle import mutation

    class _FrozenClock:
        @staticmethod
        def now(tz=None):
            from datetime import datetime, timezone
            return datetime(2026, 12, 9, 12, 0, 0, tzinfo=timezone.utc)

    with patch.object(mutation, "datetime", _FrozenClock):
        first = await _delete(tmp_path, _meta())
        second = await _delete(tmp_path, _meta())

    assert first["backup_path"] != second["backup_path"]
    for body in (first, second):
        assert _mode(body["backup_path"]) == 0o600
        json.loads(Path(body["backup_path"]).read_text(encoding="utf-8"))


@pytest.mark.asyncio
async def test_existing_archive_directory_keeps_its_mode(tmp_path):
    archives = tmp_path / "data" / "archives"
    archives.mkdir(parents=True)
    os.chmod(archives, 0o750)

    body = await _delete(tmp_path, _meta())

    assert _mode(archives) == 0o750
    assert _mode(body["backup_path"]) == 0o600
