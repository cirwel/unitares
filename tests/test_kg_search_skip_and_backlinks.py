"""Tests for skipping zero-weight connectivity Cypher fetches and hydrating AGE responses_from."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.knowledge_graph import DiscoveryNode
from src.knowledge_graph_lifecycle import KnowledgeGraphLifecycle, _score_discovery
from src.storage.knowledge_graph_age import KnowledgeGraphAGE


@pytest.mark.asyncio
async def test_blend_skips_connectivity_fetch_when_zero_weight_and_keeps_decay_and_status():
    kg = KnowledgeGraphAGE()
    kg.get_connectivity_scores_batch = AsyncMock(return_value={"recent": 1.0, "old": 1.0})

    now = datetime.now(timezone.utc)
    recent_open = DiscoveryNode(
        id="recent",
        agent_id="a1",
        type="note",
        summary="recent open",
        status="open",
        timestamp=now.isoformat(),
    )
    old_archived = DiscoveryNode(
        id="old",
        agent_id="a1",
        type="note",
        summary="old archived",
        status="archived",
        timestamp=(now - timedelta(days=90)).isoformat(),
    )

    result = await kg._blend_with_connectivity(
        [(recent_open, 0.8), (old_archived, 0.8)],
        connectivity_weight=0.0,
        exclude_orphans=False,
        limit=10,
        temporal_decay=True,
        half_life_days=90.0,
        status_weight=True,
    )

    kg.get_connectivity_scores_batch.assert_not_awaited()
    assert [d.id for d, _ in result] == ["recent", "old"]
    assert result[0][1] == pytest.approx(0.8, rel=1e-2)
    # 0.8 * 0.3 (archived) * 0.5 (one half-life) = 0.12
    assert result[1][1] == pytest.approx(0.12, rel=1e-2)


@pytest.mark.asyncio
async def test_blend_fetches_connectivity_when_exclude_orphans_is_true():
    kg = KnowledgeGraphAGE()
    kg.get_connectivity_scores_batch = AsyncMock(return_value={"linked": 0.4, "orphan": 0.0})

    now = datetime.now(timezone.utc)
    linked = DiscoveryNode(
        id="linked",
        agent_id="a1",
        type="note",
        summary="linked",
        status="open",
        timestamp=now.isoformat(),
    )
    orphan = DiscoveryNode(
        id="orphan",
        agent_id="a1",
        type="note",
        summary="orphan",
        status="open",
        timestamp=now.isoformat(),
    )

    result = await kg._blend_with_connectivity(
        [(linked, 0.8), (orphan, 0.9)],
        connectivity_weight=0.0,
        exclude_orphans=True,
        limit=10,
        temporal_decay=False,
        status_weight=False,
    )

    kg.get_connectivity_scores_batch.assert_awaited_once_with(["linked", "orphan"])
    assert [d.id for d, _ in result] == ["linked"]


@pytest.mark.asyncio
async def test_age_query_hydrates_responses_from_so_audit_marks_replied_old_note_healthy():
    kg = KnowledgeGraphAGE()
    old_ts = (datetime.now(timezone.utc) - timedelta(days=45)).isoformat()

    mock_db = MagicMock()
    mock_db.graph_available = AsyncMock(return_value=True)
    mock_db.graph_query = AsyncMock(
        return_value=[
            {
                "id": "old-replied",
                "agent_id": "a1",
                "type": "note",
                "summary": "older open finding with reply",
                "details": "",
                "tags": [],
                "status": "open",
                "timestamp": old_ts,
                "metadata": {},
            }
        ]
    )
    mock_db.kg_get_backlinks_by_ids = AsyncMock(return_value={"old-replied": ["reply-1"]})
    kg._get_db = AsyncMock(return_value=mock_db)

    results = await kg.query(status="open", limit=10)
    assert len(results) == 1
    assert results[0].responses_from == ["reply-1"]

    scored = _score_discovery(results[0], KnowledgeGraphLifecycle())
    assert scored["activity_score"] == 1
    assert scored["bucket"] == "healthy"
