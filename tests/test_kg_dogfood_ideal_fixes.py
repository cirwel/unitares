"""Regression and multi-query evaluation tests for 2026-11-28 KG dogfood fixes.

Covers:
1. Recursive SQL `get_response_chain` on PostgreSQL and AGE (cycle safety,
   depth cutoff, empty-later-page without AGE fallback, AGE-only orphan fallback).
2. Multi-query evaluation fixture for `archived_cold_fallback` under hybrid
   search when dense semantic neighbors fill the page despite <3 active lexical
   matches (`limit=1, 3, 5, 10`, partial-term OR non-displacement, >=3 active
   lexical control, and explicit opt-outs).
3. `knowledge(action="list")` (`get_stats` / `kg_stats`) excluding `cold` rows
   from `by_agent`, `total_agents`, and `by_type` when `including_cold=False`
   and sorting buckets descending by count.
4. Suppressing self-echoing `knowledge_changes` notices on session-proven
   self-edits while preserving prior unread cross-agent notices.
5. Honest, topic-scoped `consolidation_hint` on `store_finding`.
6. Router `describe_tool(..., lite=true)` surfacing `actions`, cross-action
   parameters, and `action=...` guidance without disturbing narrowed calls.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from src import kg_synthesis_schedule as sched
from src import knowledge_notices as notices
from src.knowledge_graph import DiscoveryNode, ResponseTo
from src.mcp_handlers.introspection.tool_introspection import handle_describe_tool
from src.mcp_handlers.knowledge.handlers import (
    handle_get_discovery_details,
    handle_search_knowledge_graph,
)
from src.mcp_handlers.knowledge.validation_helpers import (
    _attach_store_related_discoveries,
)
from src.storage.knowledge_graph import KnowledgeGraphAGE
from src.storage.knowledge_graph_postgres import KnowledgeGraphPostgres


def _uid() -> str:
    return str(uuid4())


def _node(
    did: str,
    *,
    summary: str = "Entry",
    details: str = "",
    tags: list[str] | None = None,
    status: str = "open",
    agent_id: str = "agent-a",
    dtype: str = "note",
) -> DiscoveryNode:
    return DiscoveryNode(
        id=did,
        agent_id=agent_id,
        type=dtype,
        summary=summary,
        details=details,
        tags=tags or [],
        status=status,
        timestamp="2026-11-20T00:00:00+00:00",
    )


# ---------------------------------------------------------------------------
# 1. Response chains (SQL WITH RECURSIVE + AGE fast path + Postgres support)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sql_response_chain_depth_pagination_cycles_and_empty_page(
    live_postgres_backend,
):
    db = live_postgres_backend
    pg_kg = KnowledgeGraphPostgres()
    pg_kg._db = db

    root = _node("chain-root", summary="Root issue")
    r1 = DiscoveryNode(
        id="chain-r1",
        agent_id="agent-b",
        type="note",
        summary="First reply",
        response_to=ResponseTo(discovery_id="chain-root", response_type="follow_up"),
        timestamp="2026-11-20T00:01:00+00:00",
    )
    r2 = DiscoveryNode(
        id="chain-r2",
        agent_id="agent-c",
        type="note",
        summary="Sibling reply",
        response_to=ResponseTo(discovery_id="chain-root", response_type="elaboration"),
        timestamp="2026-11-20T00:02:00+00:00",
    )
    deep = DiscoveryNode(
        id="chain-deep",
        agent_id="agent-d",
        type="bug_fix",
        summary="Nested fix",
        response_to=ResponseTo(discovery_id="chain-r1", response_type="answer"),
        timestamp="2026-11-20T00:03:00+00:00",
    )
    for item in (root, r1, r2, deep):
        await db.kg_add_discovery(item)

    full_chain = await pg_kg.get_response_chain("chain-root", max_depth=10)
    assert [d.id for d in full_chain] == [
        "chain-root",
        "chain-r1",
        "chain-r2",
        "chain-deep",
    ]
    assert set(full_chain[0].responses_from) == {"chain-r1", "chain-r2"}

    # Depth bound=1 excludes depth-2 child
    depth1 = await pg_kg.get_response_chain("chain-root", max_depth=1)
    assert [d.id for d in depth1] == ["chain-root", "chain-r1", "chain-r2"]

    # Empty later page on an existing root distinguishes root_exists=True from missing
    root_exists, page = await db.kg_get_response_chain(
        "chain-root", max_depth=10, limit=10, offset=50
    )
    assert root_exists is True
    assert page == []

    missing_exists, missing_page = await db.kg_get_response_chain(
        "no-such-root", max_depth=10, limit=10, offset=0
    )
    assert missing_exists is False
    assert missing_page == []

    # Cycle guard: artificially create a response_to_id cycle (a -> b -> a)
    await db.kg_add_discovery(_node("cycle-a", summary="Cycle A"))
    await db.kg_add_discovery(
        DiscoveryNode(
            id="cycle-b",
            agent_id="agent-b",
            type="note",
            summary="Cycle B",
            response_to=ResponseTo(discovery_id="cycle-a", response_type="follow_up"),
        )
    )
    async with db.acquire() as conn:
        await conn.execute(
            "UPDATE knowledge.discoveries SET response_to_id = 'cycle-b' WHERE id = 'cycle-a'"
        )
    cycled = await pg_kg.get_response_chain("cycle-a", max_depth=10)
    assert [d.id for d in cycled] == ["cycle-a", "cycle-b"]

    # End-to-end details handler on KnowledgeGraphPostgres
    from unittest.mock import patch

    with patch(
        "src.mcp_handlers.knowledge.handlers.get_knowledge_graph",
        AsyncMock(return_value=pg_kg),
    ):
        res = await handle_get_discovery_details(
            {"discovery_id": "chain-root", "include_response_chain": True}
        )
    payload = json.loads(res[0].text)
    assert payload["success"] is True
    assert payload["response_chain"]["count"] == 4


@pytest.mark.asyncio
async def test_age_response_chain_uses_sql_without_vle_timeout_even_on_empty_offset(
    live_postgres_backend,
):
    db = live_postgres_backend
    await db.kg_add_discovery(_node("age-sql-root", summary="Root in SQL"))

    kg = KnowledgeGraphAGE()
    kg._db = db
    kg._indexes_created = True
    db.graph_available = AsyncMock(return_value=True)
    spy_graph_query = AsyncMock(side_effect=AssertionError("AGE VLE should not run"))
    db.graph_query = spy_graph_query

    # Page 0 hits SQL directly
    page0 = await kg.get_response_chain("age-sql-root", max_depth=10, offset=0)
    assert [d.id for d in page0] == ["age-sql-root"]
    spy_graph_query.assert_not_awaited()

    # Empty later page (offset=5) still sees root_exists=True and does NOT fall back to AGE
    page_late = await kg.get_response_chain("age-sql-root", max_depth=10, offset=5)
    assert page_late == []
    spy_graph_query.assert_not_awaited()


# ---------------------------------------------------------------------------
# 2. Multi-query eval fixture: hybrid lexical-shortfall archived/cold fallback
# ---------------------------------------------------------------------------


class _HybridEvalFakeGraph:
    """Deterministic hybrid retrieval fixture modeling bge-m3 + FTS corpus."""

    def __init__(self, docs: list[DiscoveryNode], semantic_map: dict[str, list[tuple[str, float]]]):
        self._docs = {d.id: d for d in docs}
        self._semantic_map = semantic_map
        self.fts_calls: list[dict] = []
        self.semantic_calls: list[dict] = []

    async def get_discovery(self, did: str):
        return self._docs.get(did)

    async def get_superseded_by(self, _ids: list[str]):
        return {}

    def _visible(self, doc: DiscoveryNode, filters: dict | None) -> bool:
        filters = filters or {}
        if filters.get("status"):
            return doc.status == filters["status"]
        if filters.get("exclude_archived") and doc.status == "archived":
            return False
        if filters.get("exclude_cold") and doc.status == "cold":
            return False
        return True

    async def semantic_search(self, query: str, limit: int = 50, filters: dict | None = None, **_kw):
        self.semantic_calls.append({"query": query, "filters": dict(filters or {})})
        pairs = self._semantic_map.get(query, [])
        out = []
        for did, score in pairs:
            doc = self._docs[did]
            if self._visible(doc, filters):
                out.append((doc, score))
            if len(out) >= limit:
                break
        return out

    async def full_text_search(
        self,
        query: str,
        limit: int = 50,
        operator: str = "AND",
        filters: dict | None = None,
        **_kw,
    ):
        self.fts_calls.append(
            {"query": query, "operator": operator, "filters": dict(filters or {})}
        )
        terms = [t.lower() for t in query.replace("-", " ").split() if t.strip()]
        out = []
        for doc in self._docs.values():
            if not self._visible(doc, filters):
                continue
            blob = " ".join([doc.summary, doc.details, " ".join(doc.tags)]).lower().replace("-", " ")
            matched = (
                all(t in blob for t in terms)
                if operator == "AND"
                else any(t in blob for t in terms)
            )
            if matched:
                clone = DiscoveryNode(**doc.__dict__)
                clone.relevance = 0.85
                out.append(clone)
            if len(out) >= limit:
                break
        return out


def _build_eval_fixture() -> _HybridEvalFakeGraph:
    docs = [
        # 1 active lexical match for 'doctor-identity-never-provisioned'? No, let's have 1 active doc with all 4 words AND 1 archived exact slug, PLUS 1 query with 0 active lexical matches!
        _node(
            "active-lex-1",
            summary="Doctor provisioned identity roster check never failed",
            tags=["doctor", "identity"],
            status="open",
        ),
        _node(
            "archived-slug-target",
            summary="RESOLVED: doctor-identity-never-provisioned archived",
            tags=["slug-doctor-identity-never-provisioned"],
            status="archived",
        ),
        _node(
            "cold-slug-target",
            summary="lineage-false-archival-2026-06-14 root cause",
            tags=["slug-lineage-false-archival"],
            status="cold",
        ),
        _node(
            "archived-partial-or",
            summary="Unrelated archived note mentioning continuity only",
            tags=["legacy"],
            status="archived",
        ),
    ]
    # 9 active semantic-only fillers and 3 active lexical control hits
    for i in range(1, 10):
        docs.append(
            _node(
                f"sem-filler-{i}",
                summary=f"General governance note {i}",
                tags=["governance"],
                status="open",
            )
        )
    for i in range(1, 4):
        docs.append(
            _node(
                f"control-lex-{i}",
                summary=f"Exact control phrase alpha beta {i}",
                tags=["control"],
                status="open",
            )
        )
    docs.append(
        _node(
            "archived-control-extra",
            summary="Exact control phrase alpha beta in archive",
            tags=["control"],
            status="archived",
        )
    )

    sem_fill = [(f"sem-filler-{i}", round(0.62 - i * 0.02, 3)) for i in range(1, 10)]
    semantic_map = {
        "doctor-identity-never-provisioned": [("active-lex-1", 0.65), *sem_fill],
        "lineage-false-archival-2026-06-14": list(sem_fill[:6]),
        "session continuity token handoff": list(sem_fill[:6]),
        "control phrase alpha beta": [
            ("control-lex-1", 0.8),
            ("control-lex-2", 0.78),
            ("control-lex-3", 0.76),
            *sem_fill[:4],
        ],
    }
    return _HybridEvalFakeGraph(docs, semantic_map)


@pytest.mark.asyncio
@pytest.mark.parametrize("limit,expect_archived", [(1, False), (3, True), (5, True), (10, True)])
async def test_eval_fixture_recovers_exact_archived_slug_under_hybrid(
    monkeypatch, limit: int, expect_archived: bool
):
    graph = _build_eval_fixture()
    monkeypatch.setenv("UNITARES_ENABLE_HYBRID", "1")
    monkeypatch.setattr(
        "src.mcp_handlers.knowledge.handlers.get_knowledge_graph",
        AsyncMock(return_value=graph),
    )

    res = await handle_search_knowledge_graph(
        {"query": "doctor-identity-never-provisioned", "limit": limit, "response_mode": "full"}
    )
    payload = json.loads(res[0].text)
    ids = [d["id"] for d in payload["discoveries"]]
    assert len(ids) == limit
    assert ids[0] == "active-lex-1"

    if expect_archived:
        assert "archived-slug-target" in ids
        # Archived fallback must always sit after all surviving active items
        arch_idx = ids.index("archived-slug-target")
        assert arch_idx == len(ids) - 1
        assert payload["discoveries"][arch_idx]["retrieval_tier"] == "archived_cold_fallback"
        assert payload["archived_cold_fallback"]["primary_lexical_count"] == 1
        assert payload["archived_cold_fallback"]["active_tail_displaced"] == 1
        assert payload["archived_cold_fallback"]["added"] == 1
        assert "archived-slug-target" not in payload.get("similarity_scores", {})
        assert "archived-slug-target" not in payload.get("rrf_scores", {})
        assert "in lean digests" in payload["archived_cold_fallback"]["note"]
        # Second pass used FTS only (no second semantic_search call)
        assert len(graph.semantic_calls) == 1

        lean_res = await handle_search_knowledge_graph(
            {
                "query": "doctor-identity-never-provisioned",
                "limit": limit,
                "response_mode": "lean",
            }
        )
        lean_payload = json.loads(lean_res[0].text)
        lean_arch = next(
            d for d in lean_payload["discoveries"] if d["id"] == "archived-slug-target"
        )
        assert lean_arch["relevance_basis"] == "lexical_rank_only"
    else:
        assert ids == ["active-lex-1"]
        assert "archived_cold_fallback" not in payload


@pytest.mark.asyncio
async def test_eval_fixture_recovers_exact_archived_even_when_active_or_fallback_matches_3_rows(
    monkeypatch,
):
    """Regression for review P3: 3+ partial OR active matches must not mask 0 AND matches."""
    docs = [
        _node(f"or-partial-{i}", summary=f"Partial doctor mention {i}", status="open")
        for i in range(1, 5)
    ] + [
        _node(
            "archived-exact-and",
            summary="Exact doctor identity never provisioned record",
            status="archived",
        )
    ]
    sem_pairs = [(f"or-partial-{i}", round(0.65 - i * 0.02, 3)) for i in range(1, 5)]
    graph = _HybridEvalFakeGraph(
        docs, {"doctor-identity-never-provisioned": sem_pairs}
    )
    monkeypatch.setenv("UNITARES_ENABLE_HYBRID", "1")
    monkeypatch.setattr(
        "src.mcp_handlers.knowledge.handlers.get_knowledge_graph",
        AsyncMock(return_value=graph),
    )

    res = await handle_search_knowledge_graph(
        {"query": "doctor-identity-never-provisioned", "limit": 4, "response_mode": "full"}
    )
    payload = json.loads(res[0].text)
    ids = [d["id"] for d in payload["discoveries"]]
    assert ids[-1] == "archived-exact-and"
    assert payload["archived_cold_fallback"]["primary_lexical_count"] == 0
    assert payload["archived_cold_fallback"]["active_tail_displaced"] == 1
    assert "Only 0 active result(s) matched all query terms lexically" in (
        payload["archived_cold_fallback"]["note"]
    )


@pytest.mark.asyncio
async def test_eval_fixture_zero_active_lexical_recovers_cold_and_clears_false_miss(
    monkeypatch,
):
    graph = _build_eval_fixture()
    monkeypatch.setenv("UNITARES_ENABLE_HYBRID", "1")
    monkeypatch.setattr(
        "src.mcp_handlers.knowledge.handlers.get_knowledge_graph",
        AsyncMock(return_value=graph),
    )

    res = await handle_search_knowledge_graph(
        {"query": "lineage-false-archival-2026-06-14", "limit": 3, "response_mode": "full"}
    )
    payload = json.loads(res[0].text)
    ids = [d["id"] for d in payload["discoveries"]]
    assert ids == ["sem-filler-1", "sem-filler-2", "cold-slug-target"]
    assert payload["archived_cold_fallback"]["primary_lexical_count"] == 0
    assert payload.get("low_confidence") is not True


@pytest.mark.asyncio
async def test_eval_fixture_partial_or_archived_does_not_displace_active_and_controls_hold(
    monkeypatch,
):
    graph = _build_eval_fixture()
    monkeypatch.setenv("UNITARES_ENABLE_HYBRID", "1")
    monkeypatch.setattr(
        "src.mcp_handlers.knowledge.handlers.get_knowledge_graph",
        AsyncMock(return_value=graph),
    )

    # Broad multi-term query with only a 1-word partial match in archive -> 0 displacement
    broad = json.loads(
        (
            await handle_search_knowledge_graph(
                {"query": "session continuity token handoff", "limit": 5, "response_mode": "full"}
            )
        )[0].text
    )
    assert [d["id"] for d in broad["discoveries"]] == [f"sem-filler-{i}" for i in range(1, 6)]
    assert "archived_cold_fallback" not in broad

    # Control query with >=3 active lexical matches -> second pass skipped completely
    graph.fts_calls.clear()
    ctrl = json.loads(
        (
            await handle_search_knowledge_graph(
                {"query": "control phrase alpha beta", "limit": 5, "response_mode": "full"}
            )
        )[0].text
    )
    assert "archived-control-extra" not in [d["id"] for d in ctrl["discoveries"]]
    assert "archived_cold_fallback" not in ctrl
    assert len(graph.fts_calls) == 1

    # Explicit include_archived=False opt-out -> respected
    opt_out = json.loads(
        (
            await handle_search_knowledge_graph(
                {
                    "query": "doctor-identity-never-provisioned",
                    "limit": 5,
                    "include_archived": False,
                    "include_cold": False,
                    "response_mode": "full",
                }
            )
        )[0].text
    )
    assert "archived-slug-target" not in [d["id"] for d in opt_out["discoveries"]]


# ---------------------------------------------------------------------------
# 3. `knowledge(action="list")` (`get_stats` / `kg_stats`) cold exclusion & sort
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_age_and_postgres_stats_exclude_cold_and_sort_descending(
    live_postgres_backend,
):
    db = live_postgres_backend
    await db.kg_add_discovery(_node("s1", agent_id="writer-low", dtype="bug_found", status="open"))
    await db.kg_add_discovery(_node("s2", agent_id="writer-top", dtype="note", status="open"))
    await db.kg_add_discovery(_node("s3", agent_id="writer-top", dtype="note", status="resolved"))
    await db.kg_add_discovery(_node("s4", agent_id="writer-cold-only", dtype="insight", status="cold"))

    pg_kg = KnowledgeGraphPostgres()
    pg_kg._db = db
    stats_active = await pg_kg.get_stats(epoch_scope="all", including_cold=False)
    assert stats_active["total_discoveries"] == 3
    assert "writer-cold-only" not in stats_active["by_agent"]
    assert "insight" not in stats_active["by_type"]
    assert list(stats_active["by_agent"].items()) == [("writer-top", 2), ("writer-low", 1)]
    assert list(stats_active["by_type"].items()) == [("note", 2), ("bug_found", 1)]
    assert sum(stats_active["by_type"].values()) == stats_active["total_discoveries"]
    assert sum(stats_active["by_agent"].values()) == stats_active["total_discoveries"]

    # AGE get_stats Cypher filtering & descending Counter order
    age_kg = KnowledgeGraphAGE()
    mock_db = AsyncMock()
    mock_db.graph_available = AsyncMock(return_value=True)
    mock_db.kg_tag_stats = AsyncMock(
        return_value={"by_tag": {}, "total_tags": 0, "total_tag_assignments": 0}
    )
    mock_db.graph_query = AsyncMock(
        side_effect=[
            [4],  # total including 1 cold
            [["z-low", "a-top", "a-top"]],  # non-cold agents
            [["bug_found", "note", "note"]],  # non-cold types
            [["open", "open", "resolved", "cold"]],  # all statuses
            [10],  # edges
        ]
    )
    age_kg._db = mock_db
    age_kg._indexes_created = True

    age_stats = await age_kg.get_stats(including_cold=False)
    assert age_stats["total_discoveries"] == 3
    assert list(age_stats["by_agent"].items()) == [("a-top", 2), ("z-low", 1)]
    assert list(age_stats["by_type"].items()) == [("note", 2), ("bug_found", 1)]
    queries = [c.args[0] for c in mock_db.graph_query.await_args_list]
    assert "coalesce(d.status, '') <> 'cold'" in queries[1]
    assert "coalesce(d.status, '') <> 'cold'" in queries[2]


# ---------------------------------------------------------------------------
# 4. Self-echoing `knowledge_changes` suppression + cross-agent preservation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_self_edits_suppress_self_notice_but_preserve_prior_cross_agent_notice(
    live_postgres_backend, monkeypatch, no_live_embeddings
):
    db = live_postgres_backend
    pg_kg = KnowledgeGraphPostgres()
    pg_kg._db = db
    owner, peer = _uid(), _uid()

    # Proven owner creates and updates own discovery -> 0 self-notices, peer mention still works
    monkeypatch.setattr("src.mcp_handlers.context.get_session_proof_origin", lambda: "caller_asserted")
    monkeypatch.setattr("src.mcp_handlers.context.get_context_agent_id", lambda: owner)

    disc = _node("self-owned-1", agent_id=owner, tags=[f"notify-agent-{peer}", f"notify-agent-{owner}"])
    await db.kg_add_discovery(disc)
    assert (await notices.read_notices(owner, db=db))["notices"] == []
    assert len((await notices.read_notices(peer, db=db))["notices"]) == 1

    await pg_kg.update_discovery("self-owned-1", {"details": "owner self-addendum"})
    assert (await notices.read_notices(owner, db=db))["notices"] == []

    # Peer updates owner's discovery -> queues unread notice rev1 for owner
    monkeypatch.setattr("src.mcp_handlers.context.get_context_agent_id", lambda: peer)
    await pg_kg.update_discovery("self-owned-1", {"details": "peer follow-up"})
    unread = await notices.read_notices(owner, db=db)
    assert len(unread["notices"]) == 1
    peer_rev = unread["notices"][0]["revision"]

    # Owner subsequently edits own discovery BEFORE acknowledging peer_rev -> peer_rev preserved!
    monkeypatch.setattr("src.mcp_handlers.context.get_context_agent_id", lambda: owner)
    await pg_kg.update_discovery("self-owned-1", {"summary": "owner revised headline"})
    after_self = await notices.read_notices(owner, db=db)
    assert len(after_self["notices"]) == 1
    assert after_self["notices"][0]["revision"] == peer_rev

    # Unproven / server_inferred caller CANNOT suppress owner's notice
    await notices.read_notices(owner, acknowledge=[peer_rev], db=db)
    monkeypatch.setattr("src.mcp_handlers.context.get_session_proof_origin", lambda: "server_inferred")
    monkeypatch.setattr("src.mcp_handlers.context.get_context_agent_id", lambda: owner)
    await pg_kg.update_discovery("self-owned-1", {"details": "inferred edit must notify"})
    assert len((await notices.read_notices(owner, db=db))["notices"]) == 1


# ---------------------------------------------------------------------------
# 5. Topic-scoped `consolidation_hint` on `store_finding`
# ---------------------------------------------------------------------------


def test_consolidation_hint_skips_broad_meta_tags_and_reports_specific_topic(monkeypatch):
    monkeypatch.setattr(sched, "_hint_queue", sched.OrderedDict())
    # 4 open items sharing only broad tags ('dogfood', 'detection') + scattered singletons -> no hint
    broad_similar = [
        _node(f"b-{i}", agent_id=f"a-{i}", tags=["dogfood", "detection", f"unique-{i}"])
        for i in range(4)
    ]
    state_broad = SimpleNamespace(
        similar=broad_similar,
        similar_discoveries=[d.to_dict(include_details=False) for d in broad_similar],
        discovery=_node("new-broad", tags=["dogfood", "detection", "unique-new"]),
    )
    resp_broad: dict = {}
    _attach_store_related_discoveries(resp_broad, state_broad)
    assert "related_discoveries" in resp_broad
    assert "consolidation_hint" not in resp_broad
    assert sched.pending_hints() == {}

    # 3 open items sharing specific topic 'lease-plane' + 1 unrelated open item -> accurate count=3
    specific_similar = [
        _node("lp-1", agent_id="a-1", tags=["lease-plane", "dogfood"]),
        _node("lp-2", agent_id="a-2", tags=["lease-plane"]),
        _node("lp-3", agent_id="a-2", tags=["lease-plane"]),
        _node("other-4", agent_id="a-9", tags=["dogfood"]),
    ]
    state_specific = SimpleNamespace(
        similar=specific_similar,
        similar_discoveries=[d.to_dict(include_details=False) for d in specific_similar],
        discovery=_node("new-lp", tags=["lease-plane", "dogfood"]),
    )
    resp_specific: dict = {}
    _attach_store_related_discoveries(resp_specific, state_specific)
    hint = resp_specific["consolidation_hint"]
    assert "3 other open discoveries from 2 agent(s) share topic tag 'lease-plane'" in hint
    assert "excluding this new entry" in hint
    assert "This issue has been found" not in hint


# ---------------------------------------------------------------------------
# 6. Router `describe_tool(..., lite=true)`
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_describe_tool_router_lite_surfaces_actions_and_common_fields():
    unqualified = json.loads(
        (await handle_describe_tool({"tool_name": "knowledge", "lite": True}))[0].text
    )
    assert "actions" in unqualified
    assert {"search", "store", "update", "details", "notices"}.issubset(
        set(unqualified["actions"])
    )
    assert "action='...'" in unqualified["note"]
    param_names = [p.split(":")[0].split(" (")[0] for p in unqualified["parameters"]]
    assert param_names[0] == "action"
    assert "discovery_id" in param_names
    assert "acknowledge_gap" not in param_names

    # Narrowed router action still shows action-specific fields (`notices` -> `acknowledge`)
    notices_view = json.loads(
        (
            await handle_describe_tool(
                {"tool_name": "knowledge", "action": "notices", "lite": True}
            )
        )[0].text
    )
    notices_params = [p.split(":")[0].split(" (")[0] for p in notices_view["parameters"]]
    assert "acknowledge" in notices_params
