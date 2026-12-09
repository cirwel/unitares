"""Export files carry no credential-grade metadata and are private on disk.

``export(action='file', complete_package=true)`` used to write
``AgentMetadata.to_dict()`` whole into the package's metadata layer, so the
agent's ``api_key`` and its bound session key (a keyed client_session_id,
which is a bearer credential) landed in ``data/exports/`` with mode 0644. The
metadata layer is now an allowlist, free text is scrubbed, a keyed session id
is reduced to its audit reference, and export files are written 0600.

Every test seeds metadata with sentinel secrets and searches the raw bytes
that left the handler (the file, or the response for the history action).
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import stat
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.agent_metadata_model import AgentMetadata
from src.mcp_handlers.introspection import export as export_mod

AGENT = "1111aaaa-1111-4111-8111-1111aaaa1111"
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

RECORD = {
    "checkpoints": {"items": [{"checkpoint_id": "c1", "seq": 1}], "returned": 1, "truncated": False},
    "findings": {"items": [{"id": "f1", "summary": "s"}], "returned": 1, "truncated": False},
    "outcomes": {"items": [], "returned": 0, "truncated": False},
}


def _meta(active_session_key: str | None = KEYED_SESSION) -> AgentMetadata:
    meta = AgentMetadata(
        agent_id=AGENT,
        status="active",
        created_at="2026-12-01T00:00:00+00:00",
        last_update="2026-12-09T00:00:00+00:00",
        total_updates=1,
        tags=["export-test"],
        notes=f"rotate with api_key={SECRETS['notes']}",
        parent_agent_id="2222bbbb-2222-4222-8222-2222bbbb2222",
        spawn_reason="explicit",
        api_key=SECRETS["api_key"],
        active_session_key=active_session_key,
        session_bound_at="2026-12-09T00:00:00+00:00",
        thread_id="t-0123456789abcdef",
        node_index=2,
        purpose=f"uses sk-{SECRETS['purpose']} daily",
        agent_uuid=AGENT,
        public_agent_id="Export_Test",
        label="export-test",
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


def _server(tmp_path, meta):
    server = MagicMock()
    server.project_root = str(tmp_path)
    server.agent_metadata = {AGENT: meta} if meta is not None else {}
    server.load_monitor_state.return_value = None
    monitor = MagicMock()
    monitor.state.E_history = [0.7]
    monitor.state.V_history = [0.0]
    monitor.state.timestamp_history = ["2026-12-09T00:00:00+00:00"]
    monitor.export_history.side_effect = lambda format="json": (
        json.dumps({"agent_id": AGENT, "E_history": [0.7]}) if format == "json"
        else "E\n0.7\n"
    )
    server.get_or_create_monitor.return_value = monitor
    return server


async def _export_file(tmp_path, arguments, meta):
    with patch.object(export_mod, "mcp_server", _server(tmp_path, meta)), \
         patch.object(export_mod, "require_registered_agent", return_value=(AGENT, None)), \
         patch.object(export_mod, "_read_agent_record", AsyncMock(return_value=RECORD)), \
         patch("src.agent_monitor_state.ensure_hydrated", AsyncMock()), \
         patch("src.db.get_db", return_value=MagicMock()):
        result = await export_mod.handle_export_to_file(arguments)
    return json.loads(result[0].text)


def _assert_no_secret(text: str) -> None:
    for name, value in SECRETS.items():
        assert value not in text, f"{name} sentinel leaked"
    assert KEYED_SESSION not in text


def _mode(path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


@pytest.mark.asyncio
async def test_complete_package_carries_no_credential(tmp_path):
    body = await _export_file(tmp_path, {"complete_package": True}, _meta())

    assert body["success"] is True, body
    raw = open(body["file_path"], encoding="utf-8").read()
    _assert_no_secret(raw)
    _assert_no_secret(json.dumps(body))
    metadata = json.loads(raw)["layers"]["metadata"]
    for key in ("api_key", "active_session_key", "client_session_id"):
        assert f'"{key}"' not in json.dumps(metadata)
    assert _mode(body["file_path"]) == 0o600


@pytest.mark.asyncio
async def test_complete_package_keeps_the_identity_fields(tmp_path):
    body = await _export_file(tmp_path, {"complete_package": True}, _meta())

    package = json.loads(open(body["file_path"], encoding="utf-8").read())
    metadata = package["layers"]["metadata"]
    assert metadata["agent_id"] == AGENT
    assert metadata["label"] == "export-test"
    assert metadata["status"] == "active"
    assert metadata["parent_agent_id"] == "2222bbbb-2222-4222-8222-2222bbbb2222"
    assert metadata["thread_id"] == "t-0123456789abcdef"
    assert metadata["total_updates"] == 1
    assert metadata["recent_decisions"] == ["proceed"]
    assert metadata["preferences"] == {"verbosity": "compact"}
    assert metadata["notes"] == "rotate with api_key=[REDACTED]"
    assert metadata["lifecycle_events"] == [{
        "event": "paused",
        "timestamp": "2026-12-08T00:00:00+00:00",
        "reason": "password=[REDACTED]",
        "actuation_id": "act-1",
    }]
    assert metadata["dialectic_conditions"][0]["type"] == "complexity_limit"
    # The keyed session id survives only as the reference audit.events holds.
    assert metadata["active_session_ref"] == (
        "csid:" + hashlib.sha256(KEYED_SESSION.encode()).hexdigest()[:24]
    )
    # The validation block still reads the live metadata.
    assert package["validation"]["metadata_exists"] is True
    assert package["validation"]["metadata_history_sync"] is True


@pytest.mark.asyncio
async def test_complete_package_record_layer_is_unchanged(tmp_path):
    body = await _export_file(tmp_path, {"complete_package": True}, _meta())

    package = json.loads(open(body["file_path"], encoding="utf-8").read())
    assert package["layers"]["record"] == RECORD
    assert body["layers_included"] == ["metadata", "record", "history", "validation"]


@pytest.mark.asyncio
async def test_unkeyed_session_key_is_left_out(tmp_path):
    transport = "mcp:TRANSPORTSENTINEL0001"

    body = await _export_file(tmp_path, {"complete_package": True}, _meta(transport))

    raw = open(body["file_path"], encoding="utf-8").read()
    assert "TRANSPORTSENTINEL0001" not in raw
    assert json.loads(raw)["layers"]["metadata"]["active_session_ref"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("fmt", ["json", "csv"])
async def test_history_file_carries_no_credential_and_is_private(tmp_path, fmt):
    body = await _export_file(tmp_path, {"format": fmt}, _meta())

    assert body["success"] is True, body
    _assert_no_secret(open(body["file_path"], encoding="utf-8").read())
    _assert_no_secret(json.dumps(body))
    assert _mode(body["file_path"]) == 0o600


@pytest.mark.asyncio
async def test_history_action_carries_no_credential(tmp_path):
    with patch.object(export_mod, "mcp_server", _server(tmp_path, _meta())), \
         patch("src.agent_monitor_state.ensure_hydrated", AsyncMock()):
        result = await export_mod.handle_get_system_history({"agent_id": AGENT})

    text = result[0].text
    assert json.loads(text)["agent_id"] == AGENT
    _assert_no_secret(text)
    assert [p for p in tmp_path.rglob("*") if p.is_file()] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("complete_package, subdir", [(True, "exports"), (False, "history")])
async def test_created_export_directory_is_private(tmp_path, complete_package, subdir):
    body = await _export_file(tmp_path, {"complete_package": complete_package}, _meta())

    assert body["success"] is True, body
    assert os.path.dirname(body["file_path"]) == os.path.realpath(tmp_path / "data" / subdir)
    assert _mode(tmp_path / "data" / subdir) == 0o700


@pytest.mark.asyncio
@pytest.mark.parametrize("complete_package, subdir, suffix", [
    (True, "exports", "_complete.json"),
    (False, "history", ".json"),
])
async def test_overwriting_a_world_readable_export_makes_it_private(
    tmp_path, complete_package, subdir, suffix,
):
    """A file written before this fix (0644) is narrowed when re-exported."""
    directory = tmp_path / "data" / subdir
    directory.mkdir(parents=True)
    target = directory / f"mine{suffix}"
    target.write_text("old export " * 100)
    target.chmod(0o644)

    body = await _export_file(
        tmp_path, {"complete_package": complete_package, "filename": "mine"}, _meta(),
    )

    assert body["success"] is True, body
    assert os.path.realpath(body["file_path"]) == os.path.realpath(target)
    assert _mode(target) == 0o600
    assert "old export" not in target.read_text()
    _assert_no_secret(target.read_text())


def test_every_metadata_field_is_classified():
    """A new AgentMetadata field must be placed: exported, scrubbed or withheld.

    The metadata layer is an allowlist, so an unclassified field is already
    left out of the file; this keeps that omission a decision rather than an
    accident.
    """
    transformed = {"lifecycle_events", "dialectic_conditions", "preferences", "active_session_key"}
    withheld = {"api_key"}
    classified = (
        set(export_mod._METADATA_PLAIN_FIELDS)
        | set(export_mod._METADATA_TEXT_FIELDS)
        | transformed
        | withheld
    )
    names = {f.name for f in dataclasses.fields(AgentMetadata)}
    assert names == classified
    assert not (set(export_mod._METADATA_PLAIN_FIELDS) & (withheld | transformed))


def test_no_metadata_exports_an_empty_layer():
    assert export_mod._exportable_metadata(None) == {}
