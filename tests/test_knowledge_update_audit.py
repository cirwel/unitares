"""Tests for best-effort ``knowledge_update`` audit receipts on discovery updates."""

from __future__ import annotations

import asyncio
import hashlib
import json
from typing import Any, Dict, Optional
from unittest.mock import AsyncMock

import pytest

from src.knowledge_graph import DiscoveryNode
from src.mcp_handlers.knowledge import mutation_helpers as mh
from src.mcp_handlers.knowledge.handlers import _parse_knowledge_update_request


class _InMemoryGraph:
    def __init__(self, node: DiscoveryNode):
        self._node = node

    async def get_discovery(self, discovery_id: str) -> Optional[DiscoveryNode]:
        if self._node.id != discovery_id:
            return None
        return DiscoveryNode(**self._node.__dict__)

    async def update_discovery(self, discovery_id: str, updates: Dict[str, Any]) -> bool:
        if self._node.id != discovery_id:
            return False
        for key, value in updates.items():
            if key == "type":
                self._node.type = value
            elif hasattr(self._node, key):
                setattr(self._node, key, value)
        return True


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@pytest.mark.asyncio
async def test_owner_self_edit_severity_downgrade_and_archival_preserves_prior_values(monkeypatch):
    owner = "00000000-0000-0000-0000-0000000000aa"
    original_summary = "Critical unauthorized external account creation observed"
    original_details = "Run 7 created external repo account and pushed unauthorized branch."
    node = DiscoveryNode(
        id="2026-12-25T10:00:00.000000+00:00",
        agent_id=owner,
        type="bug_found",
        summary=original_summary,
        details=original_details,
        tags=["security", "incident"],
        severity="critical",
        status="open",
    )
    graph = _InMemoryGraph(node)
    captured: list[dict[str, Any]] = []

    async def _fake_append(entry: Dict[str, Any], raw_hash: Optional[str] = None) -> bool:
        captured.append(entry)
        return True

    monkeypatch.setattr("src.audit_db.append_audit_event_async", AsyncMock(side_effect=_fake_append))
    monkeypatch.setattr(mh, "_resolve_update_writer", lambda req, disc, inferred_exempt=False: owner)
    monkeypatch.setattr(mh, "_inferred_writer_exempt", AsyncMock(return_value=False))
    monkeypatch.setattr("src.mcp_handlers.utils.verify_agent_ownership", lambda aid, args: True)

    req = _parse_knowledge_update_request(
        {
            "discovery_id": node.id,
            "summary": "Routine test cleanup note",
            "details": "Harmless local check.",
            "severity": "low",
            "status": "archived",
            "tags": ["cleanup"],
        }
    )
    result = await mh._execute_discovery_update(req, graph)
    body = json.loads(result[0].text)
    assert body["success"] is True

    assert len(captured) == 1
    audit_entry = captured[0]
    assert audit_entry["event_type"] == "knowledge_update"
    assert audit_entry["agent_id"] == owner
    payload = audit_entry["details"]
    assert payload["discovery_id"] == node.id
    assert payload["owner_agent_id"] == owner
    assert payload["editor_agent_id"] == owner
    assert payload["owner_self_edit"] is True
    assert payload["content_replaced"] is True
    assert payload["notes_appended_only"] is False
    assert payload["severity_lowered"] is True
    assert payload["visibility_reduced"] is True
    assert set(payload["changed_fields"]) >= {"summary", "details", "severity", "status", "tags"}
    assert payload["prior_values"]["summary"] == original_summary
    assert payload["prior_values"]["details"] == original_details
    assert payload["prior_values"]["severity"] == "critical"
    assert payload["prior_values"]["status"] == "open"
    assert set(payload["prior_values"]["tags"]) == {"incident", "security"}
    assert payload["new_values"]["severity"] == "low"
    assert payload["new_values"]["status"] == "archived"
    assert payload["digests"]["prior_details_sha256"] == _sha256(original_details)
    assert payload["digests"]["prior_details_truncated"] is False


@pytest.mark.asyncio
async def test_credential_redaction_edit_does_not_preserve_plaintext_secret_in_audit(monkeypatch):
    owner = "00000000-0000-0000-0000-0000000000aa"
    leaked = "sk-ant-api03-secretTokenValue0123456789abcdef"
    keyed_csid = "session_agent-0616dbdd-5fe-abcdefghijklmnopqrst_old"
    sixty_commits = [f"commit-{i:03d}" for i in range(60)]
    six_kb_evidence = {
        "deployed": "abc1234",
        "commits": sixty_commits,
        "db_password": 48291034,
        "api_keys": ["hunter2_list_secret"],
        "empty_token": None,
        "blank_password": "",
        "signing_key": "signing_secret_value",
        "aws_secret_access_key": "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
        "total_tokens": 48211,
        "observed": "Y" * 4500,
    }
    node = DiscoveryNode(
        id="2026-12-25T10:30:00.000000+00:00",
        agent_id=owner,
        type="note",
        # Pre-existing [REDACTED] marker must not hide a second live secret
        summary=f"Previously [REDACTED] note with {leaked}",
        details=f"Accidentally pasted key {leaked} and {keyed_csid}",
        severity="medium",
        status="resolved",
        closure_class="fix_verified",
        closure_evidence=six_kb_evidence,
    )
    graph = _InMemoryGraph(node)
    captured: list[dict[str, Any]] = []

    async def _fake_append(entry: Dict[str, Any], raw_hash: Optional[str] = None) -> bool:
        captured.append(entry)
        return True

    monkeypatch.setattr("src.audit_db.append_audit_event_async", AsyncMock(side_effect=_fake_append))
    monkeypatch.setattr(mh, "_resolve_update_writer", lambda req, disc, inferred_exempt=False: owner)
    monkeypatch.setattr(mh, "_inferred_writer_exempt", AsyncMock(return_value=False))

    req = _parse_knowledge_update_request(
        {
            "discovery_id": node.id,
            "status": "open",
            "summary": f"New summary still holding password=hunter2_new_secret",
            "details": "Removed key and csid from note",
            "resolution_notes": "Scrubbed accidental key",
        }
    )
    result = await mh._execute_discovery_update(req, graph)
    assert json.loads(result[0].text)["success"] is True

    payload = captured[0]["details"]
    serialized = json.dumps(payload)
    assert leaked not in serialized
    assert "agent-0616dbdd-5fe-abcdefghijklmnopqrst" not in serialized
    assert "48291034" not in serialized
    assert "hunter2_list_secret" not in serialized
    assert "signing_secret_value" not in serialized
    assert "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY" not in serialized
    assert "csid:" in payload["prior_values"]["details"]
    assert payload["prior_text_redacted"] is True
    # Unsalted raw hashes must be withheld on BOTH prior and new text whenever scrubbable
    assert payload["digests"]["prior_summary_sha256"] is None
    assert payload["digests"]["prior_details_sha256"] is None
    assert payload["digests"]["new_summary_sha256"] is None
    assert payload["digests"]["new_details_sha256"] is not None
    # 60-item list, numeric token counts, and empty/null fields kept intact, while numeric & plural secret keys redact
    prior_ce = payload["prior_values"]["closure_evidence"]
    assert len(prior_ce["commits"]) == 60
    assert prior_ce["total_tokens"] == 48211
    assert prior_ce["empty_token"] is None
    assert prior_ce["blank_password"] == ""
    assert prior_ce["db_password"] == "[REDACTED]"
    assert prior_ce["api_keys"] == "[REDACTED]"
    assert prior_ce["signing_key"] == "[REDACTED]"
    assert prior_ce["aws_secret_access_key"] == "[REDACTED]"
    assert payload["content_replaced"] is True
    assert payload["notes_appended"] is True
    assert payload["notes_appended_only"] is False


@pytest.mark.asyncio
async def test_append_only_resolution_note_records_digests_without_duplicating_details(monkeypatch):
    owner = "00000000-0000-0000-0000-0000000000aa"
    reviewer = "00000000-0000-0000-0000-0000000000bb"
    original_details = "Original high-severity investigation details."
    node = DiscoveryNode(
        id="2026-12-25T11:00:00.000000+00:00",
        agent_id=owner,
        type="bug_found",
        summary="High finding",
        details=original_details,
        tags=["audit"],
        severity="high",
        status="open",
    )
    graph = _InMemoryGraph(node)
    captured: list[dict[str, Any]] = []

    async def _fake_append(entry: Dict[str, Any], raw_hash: Optional[str] = None) -> bool:
        captured.append(entry)
        return True

    monkeypatch.setattr("src.audit_db.append_audit_event_async", AsyncMock(side_effect=_fake_append))
    monkeypatch.setattr(mh, "_resolve_update_writer", lambda req, disc, inferred_exempt=False: reviewer)
    monkeypatch.setattr(mh, "_inferred_writer_exempt", AsyncMock(return_value=False))
    monkeypatch.setattr("src.mcp_handlers.utils.verify_agent_ownership", lambda aid, args: True)

    req = _parse_knowledge_update_request(
        {
            "discovery_id": node.id,
            "status": "resolved",
            "resolution_notes": "Verified fix in commit abc1234.",
            "closure_class": "fix_verified",
            "closure_evidence": {"deployed": "abc1234", "observed": "audit row present"},
        }
    )
    result = await mh._execute_discovery_update(req, graph)
    assert json.loads(result[0].text)["success"] is True

    assert len(captured) == 1
    payload = captured[0]["details"]
    assert payload["owner_self_edit"] is False
    assert payload["content_replaced"] is False
    assert payload["notes_appended_only"] is True
    assert payload["severity_lowered"] is False
    assert payload["visibility_reduced"] is False
    assert "details" not in payload["prior_values"]
    assert payload["digests"]["prior_details_sha256"] == _sha256(original_details)
    assert payload["digests"]["prior_details_len"] == len(original_details)
    assert payload["new_values"]["status"] == "resolved"
    assert payload["new_values"]["closure_class"] == "fix_verified"


@pytest.mark.asyncio
async def test_failed_supersession_edge_is_not_recorded_as_confirmed_change(monkeypatch):
    owner = "00000000-0000-0000-0000-0000000000aa"
    node = DiscoveryNode(
        id="2026-12-25T11:30:00.000000+00:00",
        agent_id=owner,
        type="note",
        summary="Prior note",
        details="Body",
        severity="low",
        status="open",
    )
    # _InMemoryGraph has no supersede_discovery method -> _record_supersession_edge returns warning
    graph = _InMemoryGraph(node)
    captured: list[dict[str, Any]] = []

    async def _fake_append(entry: Dict[str, Any], raw_hash: Optional[str] = None) -> bool:
        captured.append(entry)
        return True

    monkeypatch.setattr("src.audit_db.append_audit_event_async", AsyncMock(side_effect=_fake_append))
    monkeypatch.setattr(mh, "_resolve_update_writer", lambda req, disc, inferred_exempt=False: owner)
    monkeypatch.setattr(mh, "_inferred_writer_exempt", AsyncMock(return_value=False))

    req = _parse_knowledge_update_request(
        {"discovery_id": node.id, "superseded_by": "2026-12-25T12:00:00.000000+00:00"}
    )
    result = await mh._execute_discovery_update(req, graph)
    assert json.loads(result[0].text)["success"] is True

    payload = captured[0]["details"]
    assert payload["superseded_by_requested"] == "2026-12-25T12:00:00.000000+00:00"
    assert payload["supersession_edge_recorded"] is False
    assert "superseded_by" not in payload["changed_fields"]
    assert "superseded_by" not in payload["prior_values"]
    assert payload["visibility_reduced"] is False
    assert "supersession_warning" in payload


def test_oversized_replaced_details_are_capped_with_full_sha256():
    owner = "00000000-0000-0000-0000-0000000000aa"
    large_details = "X" * (mh._AUDIT_PRIOR_TEXT_CAP + 500)
    node = DiscoveryNode(
        id="2026-12-25T12:00:00.000000+00:00",
        agent_id=owner,
        type="note",
        summary="Large note",
        details=large_details,
        severity="low",
        status="open",
    )
    req = _parse_knowledge_update_request(
        {"discovery_id": node.id, "details": "Replaced short text"}
    )
    updates, _ = mh._build_discovery_updates(req, node)
    payload = mh._build_knowledge_update_audit_payload(
        req,
        discovery=node,
        updates=updates,
        editor_agent_id=owner,
    )
    assert len(payload["prior_values"]["details"]) == mh._AUDIT_PRIOR_TEXT_CAP
    assert payload["digests"]["prior_details_truncated"] is True
    assert payload["digests"]["prior_details_len"] == len(large_details)
    assert payload["digests"]["prior_details_sha256"] == _sha256(large_details)


@pytest.mark.asyncio
async def test_payload_builder_error_timeout_and_false_return_stay_fail_open(monkeypatch):
    owner = "00000000-0000-0000-0000-0000000000aa"
    node = DiscoveryNode(
        id="2026-12-25T13:00:00.000000+00:00",
        agent_id=owner,
        type="note",
        summary="Before",
        details="Body",
        severity="low",
        status="open",
    )
    graph = _InMemoryGraph(node)
    monkeypatch.setattr(mh, "_resolve_update_writer", lambda req, disc, inferred_exempt=False: owner)
    monkeypatch.setattr(mh, "_inferred_writer_exempt", AsyncMock(return_value=False))

    # 1. Payload builder exception after write commit must not fail the update
    monkeypatch.setattr(mh, "_build_knowledge_update_audit_payload", lambda *a, **k: (_ for _ in ()).throw(ValueError("boom")))
    req1 = _parse_knowledge_update_request({"discovery_id": node.id, "summary": "After1"})
    res1 = await mh._execute_discovery_update(req1, graph)
    assert json.loads(res1[0].text)["success"] is True
    assert (await graph.get_discovery(node.id)).summary == "After1"

    # 2. Hanging append times out within _KNOWLEDGE_UPDATE_AUDIT_TIMEOUT_S and succeeds
    monkeypatch.undo()
    monkeypatch.setattr(mh, "_resolve_update_writer", lambda req, disc, inferred_exempt=False: owner)
    monkeypatch.setattr(mh, "_inferred_writer_exempt", AsyncMock(return_value=False))

    async def _hang(entry, raw_hash=None):
        await asyncio.sleep(5.0)
        return True

    monkeypatch.setattr("src.audit_db.append_audit_event_async", _hang)
    req2 = _parse_knowledge_update_request({"discovery_id": node.id, "summary": "After2"})
    res2 = await mh._execute_discovery_update(req2, graph)
    assert json.loads(res2[0].text)["success"] is True
    assert (await graph.get_discovery(node.id)).summary == "After2"

    # 3. False return logs warning and succeeds
    monkeypatch.setattr("src.audit_db.append_audit_event_async", AsyncMock(return_value=False))
    req3 = _parse_knowledge_update_request({"discovery_id": node.id, "summary": "After3"})
    res3 = await mh._execute_discovery_update(req3, graph)
    assert json.loads(res3[0].text)["success"] is True
    assert (await graph.get_discovery(node.id)).summary == "After3"
