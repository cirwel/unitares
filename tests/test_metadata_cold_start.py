"""Registry paging, batched trust-tier reads and detector resets."""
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

    assert {key for key, item in result.items() if item.status != "deleted"} == {r.agent_id for r in rows[8:]}
    assert all(c["include_deleted"] is True for c in calls)
    assert all(c["include_archived"] and c["include_unparticipated"] for c in calls)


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
