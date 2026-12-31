"""Tests for SQL-canonical SUPERSEDES persistence, backfill, and error surfacing."""

from __future__ import annotations

import asyncio
import copy
import re
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.db.mixins.knowledge_graph import KnowledgeGraphMixin
from src.knowledge_graph import DiscoveryNode
from src.storage.knowledge_graph_age import KnowledgeGraphAGE
from src.storage.knowledge_graph_postgres import KnowledgeGraphPostgres
from tests.helpers import parse_result


class _FakeSQLConn:
    """In-memory SQL test double for KnowledgeGraphMixin supersession methods."""

    def __init__(self, discoveries: dict[str, dict]):
        self.discoveries = discoveries
        self.edges: list[tuple[str, str, str, str, float, str | None]] = []
        self.edge_metadata: dict[tuple[str, str, str], dict] = {}
        self.pending_mirrors: set[tuple[str, str]] = set()
        self.tx_entries = 0
        self.tx_exits = 0
        self.advisory_lock_calls = 0
        self.sql_events: list[str] = []
        self._tx_depth = 0
        self._advisory_lock = asyncio.Lock()
        self._advisory_held = False
        self._fetchval_yield = False

    @asynccontextmanager
    async def transaction(self):
        self.tx_entries += 1
        snap_disc = copy.deepcopy(self.discoveries)
        snap_edges = list(self.edges)
        snap_meta = copy.deepcopy(self.edge_metadata)
        snap_pending = set(self.pending_mirrors)
        self._tx_depth += 1
        try:
            yield self
        except BaseException:
            self.discoveries.clear()
            self.discoveries.update(snap_disc)
            self.edges[:] = snap_edges
            self.edge_metadata.clear()
            self.edge_metadata.update(snap_meta)
            self.pending_mirrors.clear()
            self.pending_mirrors.update(snap_pending)
            raise
        finally:
            self._tx_depth -= 1
            if self._tx_depth == 0 and self._advisory_held:
                self._advisory_held = False
                self._advisory_lock.release()
            self.tx_exits += 1

    def _is_active_supersedes(self, src: str, dst: str, etype: str) -> bool:
        if etype != "supersedes":
            return False
        meta = self.edge_metadata.get((src, dst, etype)) or {}
        return not bool(meta.get("inactive_on_reopen"))

    async def fetch(self, sql: str, *args):
        if "WITH RECURSIVE reach(" in sql:
            reach: set[str] = set(args[0])
            adj: dict[str, list[tuple[str, int]]] = {}
            for idx, (src, dst, etype, *_) in enumerate(self.edges):
                if self._is_active_supersedes(src, dst, etype):
                    adj.setdefault(dst, []).append((src, idx))
            queue_n = list(reach)
            while queue_n:
                node_id = queue_n.pop(0)
                for nxt, _idx in adj.get(node_id, ()):
                    if nxt not in reach:
                        reach.add(nxt)
                        queue_n.append(nxt)
            out_rows = []
            for u in reach:
                for v, idx in adj.get(u, ()):
                    disc = self.discoveries.get(v)
                    out_rows.append(
                        {
                            "u": u,
                            "v": v,
                            "edge_created_at": f"edge-{idx:06d}",
                            "node_exists": v if disc is not None else None,
                            "status": (disc.get("status") or "open") if disc is not None else "open",
                            "closure_class": disc.get("closure_class") if disc is not None else None,
                            "node_created_at": disc.get("created_at") if disc is not None else None,
                        }
                    )
            return out_rows
        if "c.response_to_id = ANY($1::text[])" in sql:
            target_set = set(args[0])
            rows = []
            for did, row in self.discoveries.items():
                parent_id = row.get("response_to_id")
                if (
                    parent_id in target_set
                    and row.get("response_type") in {"correction", "supersedes"}
                    and did != parent_id
                ):
                    parent = self.discoveries.get(parent_id) or {}
                    rows.append(
                        {
                            "response_to_id": parent_id,
                            "id": did,
                            "status": row.get("status") or "open",
                            "closure_class": row.get("closure_class"),
                            "created_at": row.get("created_at") or "",
                            "provenance": row.get("provenance"),
                            "has_supersedes_edge": any(
                                self._is_active_supersedes(src, dst, et) and dst == did
                                for src, dst, et, *_ in self.edges
                            ),
                            "parent_summary": parent.get("summary"),
                            "parent_details": parent.get("details"),
                            "parent_provenance": parent.get("provenance"),
                        }
                    )
            rows.sort(key=lambda r: (r["created_at"], r["id"]), reverse=True)
            return rows
        if "response_to_id = ANY($1::text[])" in sql:
            # Apply the statement's own lists and order, so dropping one from
            # the query changes what this returns.
            def listed(pattern):
                found = re.search(pattern + r" \(([^)]*)\)", sql)
                return set(re.findall(r"'(\w+)'", found.group(1))) if found else None
            types = listed(r"AND response_type IN")
            excluded = listed(r"'open'\) NOT IN") or set()
            rows = [
                {"response_to_id": row["response_to_id"], "id": did, "at": row["created_at"]}
                for did, row in self.discoveries.items()
                if row.get("response_to_id") in set(args[0])
                and (types is None or row.get("response_type") in types)
                and (row.get("status") or "open") not in excluded
                and not ("AND id <> response_to_id" in sql and did == row["response_to_id"])
            ]
            if "ORDER BY created_at DESC, id DESC" in sql:
                rows.sort(key=lambda row: (row["at"], row["id"]), reverse=True)
            return rows
        if "SELECT id, response_to_id, provenance" in sql and "FROM knowledge.discoveries" in sql:
            ids = set(args[0])
            return [
                {
                    "id": did,
                    "response_to_id": row.get("response_to_id"),
                    "provenance": row.get("provenance"),
                }
                for did, row in self.discoveries.items()
                if did in ids
            ]
        if "FROM knowledge.discoveries" in sql and "ANY($1::text[])" in sql:
            ids = set(args[0])
            return [
                {"id": did, "agent_id": row["agent_id"]}
                for did, row in self.discoveries.items()
                if did in ids
            ]
        if "SELECT src_id" in sql and "FROM knowledge.discovery_edges" in sql and "dst_id = $1" in sql:
            dst_id = args[0]
            return [
                {"src_id": src}
                for src, dst, etype, *_ in self.edges
                if etype == "supersedes" and dst == dst_id
            ]
        if "FROM knowledge.discovery_edges e" in sql and "JOIN knowledge.discoveries d" in sql:
            return [
                {
                    "src_id": src,
                    "dst_id": dst,
                    "metadata": {"age_mirror_pending": True} if (src, dst) in self.pending_mirrors else None,
                    "status": self.discoveries[dst].get("status", "open"),
                    "details": self.discoveries[dst].get("details", ""),
                    "updated_at": self.discoveries[dst].get("updated_at"),
                    "closure_class": self.discoveries[dst].get("closure_class"),
                }
                for src, dst, etype, *_ in self.edges
                if etype == "supersedes" and dst in self.discoveries
            ]
        if "FROM knowledge.discoveries" in sql and "ORDER BY created_at" in sql:
            return [
                {"id": did, **row}
                for did, row in self.discoveries.items()
            ]
        if "FROM knowledge.discovery_edges" in sql and "WHERE edge_type IN ('related', 'supersedes')" in sql:
            import json
            return [
                {
                    "src_id": src,
                    "dst_id": dst,
                    "edge_type": etype,
                    "weight": weight,
                    "metadata": json.dumps({"age_mirror_pending": True}) if (src, dst) in self.pending_mirrors else "{}",
                }
                for src, dst, etype, _resp, weight, _by in self.edges
                if etype in ("related", "supersedes")
            ]
        if "FROM knowledge.discovery_edges" in sql and "dst_id = ANY" in sql:
            ids = set(args[0])
            return [
                {"dst_id": dst, "src_id": src}
                for src, dst, etype, *_ in self.edges
                if etype == "supersedes" and dst in ids
            ]
        return []

    async def fetchval(self, sql: str, *args):
        if "FROM knowledge.discovery_edges" in sql and "age_mirror_pending" in sql:
            if "WHERE dst_id = $1" in sql:
                dst_id = args[0]
                return any(dst == dst_id for _src, dst in self.pending_mirrors)
            return bool(self.pending_mirrors)
        if "WITH RECURSIVE chain" in sql:
            if self._fetchval_yield:
                await asyncio.sleep(0)
            start_id, target_id = args[0], args[1]
            visited: set[str] = set()
            stack = [start_id]
            while stack:
                cur = stack.pop()
                if cur in visited:
                    continue
                visited.add(cur)
                for src, dst, etype, *_ in self.edges:
                    if self._is_active_supersedes(src, dst, etype) and src == cur:
                        if dst == target_id:
                            return 1
                        stack.append(dst)
            return None
        if "FROM knowledge.discoveries WHERE id = $1" in sql:
            self.sql_events.append("select_for_update" if "FOR UPDATE" in sql else "select")
            did = args[0]
            if did not in self.discoveries:
                return None
            return {"id": did, **self.discoveries[did]}
        if "UPDATE knowledge.discoveries" in sql:
            self.sql_events.append("update")
            did = args[0]
            if did not in self.discoveries:
                return None
            if "status" in sql and len(args) > 1:
                self.discoveries[did]["status"] = args[1]
            return did
        return None

    async def fetchrow(self, sql: str, *args):
        if "FROM knowledge.discoveries WHERE id = $1" in sql:
            self.sql_events.append("select_for_update" if "FOR UPDATE" in sql else "select")
            did = args[0]
            if did not in self.discoveries:
                return None
            return {"id": did, **self.discoveries[did]}
        if "UPDATE knowledge.discoveries" in sql:
            self.sql_events.append("update")
            did = args[0]
            if did not in self.discoveries:
                return None
            row = self.discoveries[did]
            import json as _json
            import re as _re
            for col, idx_str in _re.findall(r"\b(status|details|closure_class|updated_at|provenance)\s*=\s*\$(\d+)", sql):
                idx = int(idx_str) - 1
                if 0 <= idx < len(args):
                    val = args[idx]
                    if col == "provenance" and isinstance(val, str):
                        try:
                            val = _json.loads(val)
                        except Exception:
                            pass
                    row[col] = val
            return {"id": did, **row}
        return None

    async def execute(self, sql: str, *args):
        if "UPDATE knowledge.discovery_edges" in sql and "inactive_on_reopen" in sql:
            dst_id = args[0]
            actor = args[1] if len(args) > 1 else None
            updated = 0
            for src, dst, etype, *_ in self.edges:
                if dst == dst_id and self._is_active_supersedes(src, dst, etype):
                    meta = dict(self.edge_metadata.get((src, dst, etype)) or {})
                    meta.update(
                        {
                            "inactive_on_reopen": True,
                            "reopened_at": "2026-12-29T00:00:00+00:00",
                            "reopened_by": actor or "unknown",
                        }
                    )
                    self.edge_metadata[(src, dst, etype)] = meta
                    updated += 1
            return f"UPDATE {updated}"
        if "DELETE FROM knowledge.discovery_edges WHERE dst_id = $1 AND edge_type = 'supersedes'" in sql:
            dst_id = args[0]
            self.edges[:] = [
                e for e in self.edges if not (e[1] == dst_id and e[2] == "supersedes")
            ]
            return "DELETE 1"
        if "pg_advisory_xact_lock" in sql:
            self.advisory_lock_calls += 1
            self.sql_events.append("lock")
            if not self._advisory_held:
                await self._advisory_lock.acquire()
                self._advisory_held = True
            return "SELECT 1"
        if "UPDATE knowledge.discovery_edges" in sql and "age_mirror_pending" in sql:
            if "'{\"age_mirror_pending\": true}'" in sql:
                self.pending_mirrors.add((args[0], args[1]))
            else:
                dst_id = args[0]
                if len(args) >= 2:
                    confirmed = set(args[1])
                    all_sql_sources = {
                        src
                        for src, dst, etype, *_ in self.edges
                        if etype == "supersedes" and dst == dst_id
                    }
                    if all_sql_sources <= confirmed:
                        self.pending_mirrors = {
                            (src, dst)
                            for src, dst in self.pending_mirrors
                            if not (dst == dst_id and src in confirmed)
                        }
                else:
                    self.pending_mirrors = {
                        (src, dst) for src, dst in self.pending_mirrors if dst != dst_id
                    }
            return "UPDATE 1"
        if "INSERT INTO knowledge.discovery_edges" in sql:
            src, dst, created_by = args[0], args[1], args[2]
            if not any(e[0] == src and e[1] == dst and e[2] == "supersedes" for e in self.edges):
                self.edges.append((src, dst, "supersedes", "supersedes", 1.0, created_by))
            elif "DO UPDATE" in sql:
                meta = dict(self.edge_metadata.get((src, dst, "supersedes")) or {})
                if meta.get("inactive_on_reopen"):
                    meta.pop("inactive_on_reopen", None)
                    self.edge_metadata[(src, dst, "supersedes")] = meta
            return "INSERT 0 1"
        return "OK"

    async def executemany(self, sql: str, rows):
        if "INSERT INTO knowledge.discovery_edges" in sql:
            for src, dst, created_by in rows:
                if not any(e[0] == src and e[1] == dst and e[2] == "supersedes" for e in self.edges):
                    self.edges.append((src, dst, "supersedes", "supersedes", 1.0, created_by))


class _FakeSQLDB(KnowledgeGraphMixin):
    def __init__(self, discoveries: dict[str, dict]):
        self.conn = _FakeSQLConn(discoveries)
        self.graph_available = AsyncMock(return_value=False)
        self.graph_query = AsyncMock(return_value=[])

    @asynccontextmanager
    async def acquire(self):
        yield self.conn

    @asynccontextmanager
    async def transaction(self):
        async with self.conn.transaction() as tx_conn:
            yield tx_conn


@pytest.mark.asyncio
async def test_kg_supersede_with_status_commits_edge_and_status_atomically_and_rejects_cycles():
    db = _FakeSQLDB({
        "d1": {"agent_id": "a1", "status": "open"},
        "d2": {"agent_id": "a2", "status": "open"},
    })

    res = await db.kg_supersede_with_status(
        "d2",
        "d1",
        status_updates={"status": "superseded", "updated_at": "2026-12-02T00:00:00+00:00"},
    )
    assert res["success"] is True
    assert res["status_flipped"] is True
    assert db.conn.tx_entries == 1
    assert db.conn.tx_exits == 1
    assert db.conn.discoveries["d1"]["status"] == "superseded"
    assert [(e[0], e[1], e[2]) for e in db.conn.edges] == [("d2", "d1", "supersedes")]
    assert await db.kg_get_superseded_by(["d1"]) == {"d1": ["d2"]}

    # Reverse supersession must be rejected as a cycle without mutating d2 status.
    cyc = await db.kg_supersede_with_status(
        "d1",
        "d2",
        status_updates={"status": "superseded"},
    )
    assert cyc["success"] is False
    assert "cycle" in cyc["error"].lower()
    assert db.conn.discoveries["d2"]["status"] == "open"

    # Self-supersession is rejected cleanly.
    self_res = await db.kg_add_supersedes_edge("d1", "d1")
    assert self_res["success"] is False


@pytest.mark.asyncio
async def test_postgres_backend_supersede_and_update_record_sql_edge():
    db = _FakeSQLDB({
        "old-1": {"agent_id": "a1", "status": "open"},
        "new-1": {"agent_id": "a2", "status": "open"},
        "new-2": {"agent_id": "a3", "status": "open"},
    })
    pg = KnowledgeGraphPostgres()
    pg._get_db = AsyncMock(return_value=db)

    res = await pg.supersede_discovery("new-1", "old-1")
    assert res["success"] is True
    assert await pg.get_superseded_by(["old-1"]) == {"old-1": ["new-1"]}

    ok = await pg.update_discovery(
        "old-1",
        {"status": "superseded", "superseded_by": "new-2", "updated_at": "2026-12-02T00:00:00+00:00"},
    )
    assert ok is True
    assert await pg.get_superseded_by(["old-1"]) == {"old-1": ["new-2", "new-1"]}


@pytest.mark.asyncio
async def test_age_backend_writes_sql_first_and_reads_sql_when_synced():
    db = _FakeSQLDB({
        "old-1": {"agent_id": "a1", "status": "open"},
        "new-1": {"agent_id": "a2", "status": "open"},
    })
    db.graph_available = AsyncMock(return_value=True)
    db.graph_query = AsyncMock(return_value=[{"r": "ok"}])
    kg = KnowledgeGraphAGE()
    kg._get_db = AsyncMock(return_value=db)

    res = await kg.supersede_discovery("new-1", "old-1")
    assert res["success"] is True
    assert [(e[0], e[1]) for e in db.conn.edges] == [("new-1", "old-1")]
    db.graph_query.assert_awaited_once()

    # Once synced, get_superseded_by uses SQL directly without hitting Cypher.
    db.graph_query.reset_mock()
    kg._supersedes_synced = True
    assert await kg.get_superseded_by(["old-1"]) == {"old-1": ["new-1"]}
    db.graph_query.assert_not_awaited()


@pytest.mark.asyncio
async def test_sync_supersedes_from_age_backfills_sql_and_rehydrate_rebuilds_supersedes():
    db = _FakeSQLDB({
        "old-1": {"agent_id": "a1", "status": "open"},
        "new-1": {"agent_id": "a2", "status": "open"},
    })
    db.graph_query = AsyncMock(return_value=[{"src_id": "new-1", "dst_id": "old-1"}])
    kg = KnowledgeGraphAGE()
    kg._get_db = AsyncMock(return_value=db)

    synced = await kg._sync_supersedes_from_age()
    assert synced == 1
    assert kg._supersedes_synced is True
    # Preserves older endpoint status ('open') without rewriting it.
    assert db.conn.discoveries["old-1"]["status"] == "open"
    assert await db.kg_get_superseded_by(["old-1"]) == {"old-1": ["new-1"]}

    # Verify _rehydrate_from_postgres rebuilds supersedes edges too.
    disc_rows = [
        {"id": "old-1", "related_to": []},
        {"id": "new-1", "related_to": []},
    ]
    edge_rows = [
        {"src_id": "new-1", "dst_id": "old-1", "edge_type": "supersedes", "weight": 1.0, "metadata": None}
    ]
    rehydrate_conn = MagicMock()
    rehydrate_conn.fetch = AsyncMock(side_effect=[disc_rows, edge_rows])

    @asynccontextmanager
    async def acquire_ctx():
        yield rehydrate_conn

    rehydrate_db = MagicMock()
    rehydrate_db.acquire = acquire_ctx
    rehydrate_db.transaction = acquire_ctx
    rehydrate_db.graph_query = AsyncMock(return_value=[])
    kg2 = KnowledgeGraphAGE()
    kg2._get_db = AsyncMock(return_value=rehydrate_db)
    kg2._import_discovery_row = AsyncMock()

    restored = await kg2._rehydrate_from_postgres()
    assert restored == {"discoveries": 2, "related_edges": 0, "supersedes_edges": 1}
    sup_calls = [c for c in rehydrate_db.graph_query.await_args_list if "SUPERSEDES" in c.args[0]]
    assert len(sup_calls) == 1
    assert sup_calls[0].args[1] == {"new_id": "new-1", "old_id": "old-1"}


@pytest.mark.asyncio
async def test_store_supersedes_surfaces_edge_warning_even_when_target_exists():
    import uuid
    from src.mcp_handlers.knowledge import handlers as kg_handlers
    from src.mcp_handlers.knowledge import mutation_helpers

    agent_uuid = str(uuid.uuid4())
    meta = MagicMock()
    meta.status = "active"
    meta.health_status = "healthy"
    meta.total_updates = 5
    meta.label = "TestAgent"
    meta.display_name = "TestAgent"
    meta.structured_id = "test_agent"
    meta.parent_agent_id = None
    meta.spawn_reason = None
    meta.created_at = "2026-01-01T00:00:00"
    meta.paused_at = None
    mock_server = MagicMock()
    mock_server.agent_metadata = {agent_uuid: meta}
    mock_server.monitors = {}

    predecessor = DiscoveryNode(
        id="old-disc-1",
        agent_id="other-agent",
        type="note",
        summary="original",
        status="open",
        tags=["routine"],
    )
    mock_graph = AsyncMock()
    mock_graph.get_discovery = AsyncMock(return_value=predecessor)
    mock_graph.find_similar = AsyncMock(return_value=[])
    mock_graph.add_discovery = AsyncMock(return_value=True)
    mock_graph.update_discovery = AsyncMock(return_value=True)
    mock_graph.supersede_discovery = AsyncMock(
        return_value={"success": False, "error": "edge insert failed"}
    )

    with (
        patch("src.mcp_handlers.context.get_context_agent_id", return_value=None),
        patch("src.mcp_handlers.context.get_context_resolved_agent_id", return_value=agent_uuid),
        patch("src.mcp_handlers.shared.get_mcp_server", return_value=mock_server),
        patch.object(kg_handlers, "mcp_server", mock_server),
        patch.object(mutation_helpers, "mcp_server", mock_server),
        patch.object(kg_handlers, "get_knowledge_graph", AsyncMock(return_value=mock_graph)),
        patch.object(mutation_helpers, "get_knowledge_graph", AsyncMock(return_value=mock_graph)),
    ):
        result = await kg_handlers.handle_store_knowledge_graph({
            "agent_id": agent_uuid,
            "summary": "replacement",
            "supersedes": "old-disc-1",
        })

    data = parse_result(result)
    assert data["success"] is True
    assert data["superseded"] == "old-disc-1"
    assert "_supersedes_warning" in data
    assert "edge insert failed" in data["_supersedes_warning"]


@pytest.mark.asyncio
async def test_handle_supersede_discovery_uses_atomic_path_for_non_mock_graph():
    import uuid
    from src.mcp_handlers.knowledge import handlers as kg_handlers
    from src.mcp_handlers.knowledge import mutation_helpers

    agent_uuid = str(uuid.uuid4())
    mock_server = MagicMock()
    mock_server.agent_metadata = {agent_uuid: MagicMock(status="active", label="TestAgent")}
    mock_server.monitors = {}

    class _RealLikeGraph:
        def __init__(self):
            self.called = None

        async def supersede_discovery(self, new_id: str, old_id: str):
            raise AssertionError("non-atomic path should not be called")

        async def supersede_discovery_atomic(self, new_id: str, old_id: str, status_updates: dict):
            self.called = (new_id, old_id, status_updates)
            return {"success": True, "new_id": new_id, "old_id": old_id, "status_flipped": True}

    graph = _RealLikeGraph()
    with (
        patch("src.mcp_handlers.context.get_context_agent_id", return_value=agent_uuid),
        patch("src.mcp_handlers.context.get_context_resolved_agent_id", return_value=agent_uuid),
        patch("src.mcp_handlers.shared.get_mcp_server", return_value=mock_server),
        patch.object(kg_handlers, "mcp_server", mock_server),
        patch.object(mutation_helpers, "mcp_server", mock_server),
        patch.object(kg_handlers, "get_knowledge_graph", AsyncMock(return_value=graph)),
        patch.object(mutation_helpers, "get_knowledge_graph", AsyncMock(return_value=graph)),
    ):
        result = await kg_handlers.handle_supersede_discovery({
            "agent_id": agent_uuid,
            "discovery_id": "new-1",
            "supersedes_id": "old-1",
        })

    data = parse_result(result)
    assert data["success"] is True
    assert graph.called is not None
    assert graph.called[0] == "new-1"
    assert graph.called[1] == "old-1"
    assert graph.called[2]["status"] == "superseded"


@pytest.mark.asyncio
async def test_reconcile_supersedes_script_preserves_status_and_reports_unresolved():
    from scripts.diagnostics.reconcile_supersedes_edges import reconcile_supersedes

    class _FakeReconcileConn:
        def __init__(self):
            self.sql_edges = set()
            self.discoveries = {
                "new-1": {"agent_id": "a1", "status": "open"},
                "old-archived": {"agent_id": "a2", "status": "archived"},
                "orphan-sup": {"agent_id": "a3", "status": "superseded"},
            }
            self.age_edges = [("new-1", "old-archived")]

        @asynccontextmanager
        async def transaction(self):
            yield self

        async def fetchval(self, sql: str, *args):
            if "to_regclass" in sql:
                return True
            return None

        async def fetch(self, sql: str, *args):
            if '"governance_graph"."SUPERSEDES"' in sql:
                return [{"src_id": s, "dst_id": d} for s, d in self.age_edges]
            if "FROM knowledge.discovery_edges" in sql:
                return [{"src_id": s, "dst_id": d} for s, d in sorted(self.sql_edges)]
            if "WHERE id = ANY" in sql and "status IS DISTINCT FROM 'superseded'" in sql:
                ids = set(args[0])
                return [
                    {"id": did, "status": row["status"]}
                    for did, row in self.discoveries.items()
                    if did in ids and row["status"] != "superseded"
                ]
            if "WHERE id = ANY" in sql:
                ids = set(args[0])
                return [
                    {"id": did, "agent_id": row["agent_id"]}
                    for did, row in self.discoveries.items()
                    if did in ids
                ]
            if "WHERE d.status = 'superseded'" in sql:
                return [
                    {"id": did, "created_at": None}
                    for did, row in self.discoveries.items()
                    if row["status"] == "superseded"
                ]
            return []

        async def executemany(self, sql: str, rows):
            for src_id, dst_id, _created_by in rows:
                self.sql_edges.add((src_id, dst_id))

        async def close(self):
            pass

    fake_conn = _FakeReconcileConn()
    with patch("scripts.diagnostics.reconcile_supersedes_edges.asyncpg.connect", AsyncMock(return_value=fake_conn)):
        dry = await reconcile_supersedes("postgresql://fake", apply=False)
        assert dry["age_only_count"] == 1
        assert dry["applied"] == 0
        assert dry["non_superseded_targets"] == [{"discovery_id": "old-archived", "status": "archived"}]
        assert dry["unresolved_superseded_ids"] == ["orphan-sup"]

    with patch("scripts.diagnostics.reconcile_supersedes_edges.asyncpg.connect", AsyncMock(return_value=fake_conn)):
        applied = await reconcile_supersedes("postgresql://fake", apply=True)
        assert applied["applied"] == 1
        assert applied["age_only_count"] == 0
        # Preserves non-'superseded' older endpoint status.
        assert fake_conn.discoveries["old-archived"]["status"] == "archived"


@pytest.mark.asyncio
async def test_rejected_superseded_by_rolls_back_status_on_postgres_and_age():
    db = _FakeSQLDB({
        "d1": {"agent_id": "a1", "status": "open"},
        "d2": {"agent_id": "a2", "status": "open"},
    })
    pg = KnowledgeGraphPostgres()
    pg._get_db = AsyncMock(return_value=db)

    # Missing target -> returns False and rolls back d1 status to 'open'.
    ok_missing = await pg.update_discovery("d1", {"status": "superseded", "superseded_by": "missing"})
    assert ok_missing is False
    assert db.conn.discoveries["d1"]["status"] == "open"
    assert db.conn.edges == []

    # Self-supersession -> returns False and rolls back d1 status.
    ok_self = await pg.update_discovery("d1", {"status": "superseded", "superseded_by": "d1"})
    assert ok_self is False
    assert db.conn.discoveries["d1"]["status"] == "open"

    # AGE SQL-fallback & AGE Cypher-sync paths also roll back rejected edges.
    kg = KnowledgeGraphAGE()
    kg._get_db = AsyncMock(return_value=db)
    ok_age_sql = await kg._sql_update_discovery("d1", {"status": "superseded", "superseded_by": "missing"})
    assert ok_age_sql is False
    assert db.conn.discoveries["d1"]["status"] == "open"

    db.graph_available = AsyncMock(return_value=True)
    db.graph_query = AsyncMock(return_value=[{"d.id": "d1"}])
    with (
        patch.object(kg, "_sync_discovery_tags", AsyncMock()),
        patch("src.knowledge_notices.set_notice_actor", AsyncMock()),
    ):
        ok_age_main = await kg.update_discovery("d1", {"status": "superseded", "superseded_by": "missing"})
    assert ok_age_main is False
    assert db.conn.discoveries["d1"]["status"] == "open"
    assert db.conn.edges == []

    # Cycle rejection on update_discovery: d2 -> d1 succeeds, then d1 -> d2 rolls back.
    assert await pg.update_discovery("d1", {"status": "superseded", "superseded_by": "d2"}) is True
    assert db.conn.discoveries["d1"]["status"] == "superseded"
    assert await pg.update_discovery("d2", {"status": "superseded", "superseded_by": "d1"}) is False
    assert db.conn.discoveries["d2"]["status"] == "open"


@pytest.mark.asyncio
async def test_concurrent_supersede_requests_serialize_and_reject_cycle():
    class _SharedStore:
        def __init__(self):
            self.discoveries = {
                "a": {"agent_id": "u1", "type": "note", "summary": "a", "status": "open"},
                "b": {"agent_id": "u2", "type": "note", "summary": "b", "status": "open"},
            }
            self.edges: list[tuple[str, str, str, str, float, str | None]] = []
            self.advisory_lock = asyncio.Lock()
            self.advisory_lock_calls = 0

    class _PoolTxConn:
        def __init__(self, store: _SharedStore, after_cycle_check):
            self.store = store
            self.after_cycle_check = after_cycle_check
            self._tx_depth = 0
            self._held = False
            self._staged_edges: list[tuple[str, str, str, str, float, str | None]] = []
            self._staged_status: dict[str, str] = {}

        @asynccontextmanager
        async def transaction(self):
            self._tx_depth += 1
            try:
                yield self
                if self._tx_depth == 1:
                    for edge in self._staged_edges:
                        if not any(
                            e[0] == edge[0] and e[1] == edge[1] and e[2] == edge[2]
                            for e in self.store.edges
                        ):
                            self.store.edges.append(edge)
                    for did, st in self._staged_status.items():
                        self.store.discoveries[did]["status"] = st
                    self._staged_edges.clear()
                    self._staged_status.clear()
            except BaseException:
                if self._tx_depth == 1:
                    self._staged_edges.clear()
                    self._staged_status.clear()
                raise
            finally:
                self._tx_depth -= 1
                if self._tx_depth == 0 and self._held:
                    self._held = False
                    self.store.advisory_lock.release()

        async def fetch(self, sql: str, *args):
            if "FROM knowledge.discoveries" in sql and "ANY($1::text[])" in sql:
                ids = set(args[0])
                return [
                    {"id": did, "agent_id": row["agent_id"]}
                    for did, row in self.store.discoveries.items()
                    if did in ids
                ]
            return []

        async def fetchval(self, sql: str, *args):
            if "WITH RECURSIVE chain" in sql:
                start_id, target_id = args[0], args[1]
                # Read only committed edges (READ COMMITTED snapshot before insert).
                committed = list(self.store.edges)
                visited: set[str] = set()
                stack = [start_id]
                found = None
                while stack:
                    cur = stack.pop()
                    if cur in visited:
                        continue
                    visited.add(cur)
                    for src, dst, etype, *_ in committed:
                        if etype == "supersedes" and src == cur:
                            if dst == target_id:
                                found = 1
                                break
                            stack.append(dst)
                    if found:
                        break
                await self.after_cycle_check()
                return found
            return None

        async def fetchrow(self, sql: str, *args):
            if "UPDATE knowledge.discoveries" in sql:
                did = args[0]
                if did not in self.store.discoveries:
                    return None
                row = dict(self.store.discoveries[did])
                if len(args) > 1:
                    self._staged_status[did] = args[1]
                    row["status"] = args[1]
                return {"id": did, **row}
            return None

        async def execute(self, sql: str, *args):
            if "pg_advisory_xact_lock" in sql:
                self.store.advisory_lock_calls += 1
                if not self._held:
                    await self.store.advisory_lock.acquire()
                    self._held = True
                return "SELECT 1"
            if "INSERT INTO knowledge.discovery_edges" in sql:
                src, dst, created_by = args[0], args[1], args[2]
                self._staged_edges.append(
                    (src, dst, "supersedes", "supersedes", 1.0, created_by)
                )
                return "INSERT 0 1"
            return "OK"

    class _PoolDB(KnowledgeGraphMixin):
        def __init__(self, after_cycle_check):
            self.store = _SharedStore()
            self._after_cycle_check = after_cycle_check

        @asynccontextmanager
        async def acquire(self):
            yield _PoolTxConn(self.store, self._after_cycle_check)

    # First, prove the interleaving produces a cycle when the advisory lock is bypassed.
    barrier = asyncio.Barrier(2)

    async def _wait_barrier():
        try:
            await asyncio.wait_for(barrier.wait(), timeout=0.05)
        except (TimeoutError, asyncio.BrokenBarrierError):
            pass

    unlocked_db = _PoolDB(_wait_barrier)
    with patch("src.db.mixins.knowledge_graph.acquire_supersedes_advisory_lock", AsyncMock()):
        u_ab, u_ba = await asyncio.gather(
            unlocked_db.kg_supersede_with_status("a", "b", status_updates={"status": "superseded"}),
            unlocked_db.kg_supersede_with_status("b", "a", status_updates={"status": "superseded"}),
        )
    assert u_ab["success"] is True and u_ba["success"] is True
    assert len(unlocked_db.store.edges) == 2  # cycle created without serialization

    # Now run the exact same concurrent race with the advisory lock enabled.
    barrier2 = asyncio.Barrier(2)

    async def _wait_barrier_locked():
        try:
            await asyncio.wait_for(barrier2.wait(), timeout=0.05)
        except (TimeoutError, asyncio.BrokenBarrierError):
            pass

    locked_db = _PoolDB(_wait_barrier_locked)
    res_ab, res_ba = await asyncio.gather(
        locked_db.kg_supersede_with_status("a", "b", status_updates={"status": "superseded"}),
        locked_db.kg_supersede_with_status("b", "a", status_updates={"status": "superseded"}),
    )

    assert locked_db.store.advisory_lock_calls == 2
    assert sorted([res_ab["success"], res_ba["success"]]) == [False, True]
    assert len(locked_db.store.edges) == 1
    winner = res_ab if res_ab["success"] else res_ba
    loser = res_ba if res_ab["success"] else res_ab
    assert "cycle" in loser["error"].lower()
    assert locked_db.store.discoveries[winner["old_id"]]["status"] == "superseded"
    assert locked_db.store.discoveries[winner["new_id"]]["status"] == "open"


@pytest.mark.asyncio
async def test_age_update_discovery_acquires_sql_lock_before_cypher_vertex():
    db = _FakeSQLDB({
        "d1": {"agent_id": "a1", "type": "note", "summary": "s", "status": "open"},
    })
    db.graph_available = AsyncMock(return_value=True)
    events = []

    orig_fetchval = db.conn.fetchval

    async def _track_fetchval(sql, *args):
        if "SELECT id FROM knowledge.discoveries WHERE id = $1 FOR UPDATE" in sql:
            events.append("sql_for_update")
            return args[0]
        return await orig_fetchval(sql, *args)

    async def _track_graph_query(cypher, params, **kwargs):
        if "SET " in cypher:
            events.append("age_cypher")
            return [{"d.id": "d1"}]
        return []

    db.conn.fetchval = _track_fetchval
    db.graph_query = _track_graph_query

    kg = KnowledgeGraphAGE()
    kg._get_db = AsyncMock(return_value=db)
    with (
        patch.object(kg, "_sync_discovery_tags", AsyncMock()),
        patch("src.knowledge_notices.set_notice_actor", AsyncMock()),
    ):
        assert await kg.update_discovery("d1", {"status": "closed"}) is True

    assert events[:2] == ["sql_for_update", "age_cypher"]


@pytest.mark.asyncio
async def test_atomic_supersede_preserves_json_string_closure_evidence_and_startup_repair_failure_marks_stale():
    # 1) asyncpg JSONB string closure_evidence from RETURNING row must NOT double-encode.
    from src.knowledge_graph import closure_evidence_from_stored

    db = _FakeSQLDB({
        "old-ev": {
            "agent_id": "a1",
            "type": "bug_found",
            "summary": "old",
            "status": "open",
            "details": "d",
            "closure_evidence": '{"pr": 3490}',
        },
        "new-ev": {"agent_id": "a2", "type": "note", "summary": "new", "status": "open", "details": "n"},
    })
    db.graph_available = AsyncMock(return_value=True)
    captured = []

    async def _capture(cypher, params, **kwargs):
        captured.append((cypher, params))
        return [{"d.id": "old-ev"}]

    db.graph_query = _capture
    kg = KnowledgeGraphAGE()
    kg._get_db = AsyncMock(return_value=db)
    res = await kg.supersede_discovery_atomic(
        new_id="new-ev",
        old_id="old-ev",
        status_updates={"status": "superseded"},
    )
    assert res["success"] is True
    set_params = next(p for c, p in captured if "SET d." in c)
    assert closure_evidence_from_stored(set_params["val_closure_evidence"]) == {"pr": 3490}

    # 2) Failed startup repair marks target stale so subsequent reads fall back to SQL and retry.
    db2 = _FakeSQLDB({
        "old-1": {"agent_id": "a1", "type": "note", "summary": "old", "status": "superseded", "details": "sql details"},
        "new-1": {"agent_id": "a2", "type": "note", "summary": "new", "status": "open", "details": "new"},
    })
    db2.conn.edges.append(("new-1", "old-1", "supersedes", "supersedes", 1.0, "a2"))
    # Startup query finds missing edge, then repair attempt fails transiently.
    db2.graph_query = AsyncMock(side_effect=[[], RuntimeError("AGE transient fail")])

    kg2 = KnowledgeGraphAGE()
    kg2._get_db = AsyncMock(return_value=db2)
    await kg2._sync_supersedes_from_age()
    assert "old-1" in kg2._stale_age_nodes


@pytest.mark.asyncio
async def test_other_process_and_delayed_startup_recover_from_durable_pending_age_mirror():
    db = _FakeSQLDB({
        "old-1": {
            "agent_id": "a1",
            "type": "note",
            "summary": "old summary",
            "status": "open",
            "details": "initial",
            "created_at": None,
            "updated_at": None,
        },
        "new-1": {"agent_id": "a2", "type": "note", "summary": "new", "status": "open", "details": "new"},
    })
    # Writer commits SQL supersede while AGE mirror fails -> durable SQL pending flag set.
    db.graph_available = AsyncMock(return_value=True)
    db.graph_query = AsyncMock(side_effect=RuntimeError("AGE down"))
    kg_writer = KnowledgeGraphAGE()
    kg_writer._get_db = AsyncMock(return_value=db)
    await kg_writer.supersede_discovery_atomic(
        new_id="new-1",
        old_id="old-1",
        status_updates={"status": "superseded", "details": "initial\n\nSaved notes"},
    )
    assert ("new-1", "old-1") in db.conn.pending_mirrors

    # Independent second reader instance (empty in-memory _stale_age_nodes) reads after AGE recovers.
    kg_reader = KnowledgeGraphAGE()
    kg_reader._get_db = AsyncMock(return_value=db)
    assert kg_reader._stale_age_nodes == set()
    db.graph_query = AsyncMock(
        return_value=[{"d": {"id": "old-1", "agent_id": "a1", "type": "note", "summary": "old summary", "details": "initial", "status": "open", "tags": "[]"}}]
    )
    node = await kg_reader.get_discovery("old-1")
    assert node is not None
    assert node.status == "superseded"
    assert "Saved notes" in node.details
    assert db.conn.pending_mirrors == set()

    # Restart scenario: load() ran while AGE was down, then AGE recovers before a later read.
    kg_restarted = KnowledgeGraphAGE()
    kg_restarted._get_db = AsyncMock(return_value=db)
    db.graph_available = AsyncMock(return_value=False)
    await kg_restarted.load()
    assert kg_restarted._load_sync_pending is True

    db.graph_available = AsyncMock(return_value=True)
    db.graph_query = AsyncMock(
        side_effect=[
            [],  # _sync_supersedes_from_age MATCH
            [{"d.id": "old-1"}],  # repair SET
            [{"r": "ok"}],  # repair MERGE SUPERSEDES
            [{"d": {"id": "old-1", "agent_id": "a1", "type": "note", "summary": "old summary", "details": "initial\n\nSaved notes", "status": "superseded", "tags": "[]"}}],
        ]
    )
    recovered = await kg_restarted.get_discovery("old-1")
    assert recovered is not None
    assert kg_restarted._load_sync_pending is False
    assert kg_restarted._supersedes_synced is True


@pytest.mark.asyncio
async def test_other_writer_mirrors_all_pending_edges_and_rejects_empty_age_match():
    db = _FakeSQLDB({
        "old-1": {
            "agent_id": "a1",
            "type": "note",
            "summary": "old",
            "status": "open",
            "details": "initial",
            "created_at": None,
            "updated_at": None,
        },
        "new-1": {"agent_id": "a2", "type": "note", "summary": "n1", "status": "open", "details": "d1"},
        "new-2": {"agent_id": "a3", "type": "note", "summary": "n2", "status": "open", "details": "d2"},
        "new-3": {"agent_id": "a4", "type": "note", "summary": "n3", "status": "open", "details": "d3"},
    })
    # Writer A commits new-1 -> old-1 while AGE fails -> pending flag set.
    db.graph_available = AsyncMock(return_value=True)
    db.graph_query = AsyncMock(side_effect=RuntimeError("AGE outage"))
    kg_a = KnowledgeGraphAGE()
    kg_a._get_db = AsyncMock(return_value=db)
    await kg_a.supersede_discovery_atomic("new-1", "old-1", status_updates={"status": "superseded"})
    assert ("new-1", "old-1") in db.conn.pending_mirrors

    # Separate writer B (empty local _stale_age_nodes) supersedes with new-2 -> old-1;
    # both incoming SQL edges (new-1 and new-2) must be mirrored before clearing pending flag.
    kg_b = KnowledgeGraphAGE()
    kg_b._get_db = AsyncMock(return_value=db)
    mirrored_pairs = []

    async def _confirm_edges(cypher, params, **kwargs):
        if "MERGE" in cypher and "SUPERSEDES" in cypher:
            mirrored_pairs.append((params["new_id"], params["old_id"]))
            return [{"r": "ok"}]
        return [{"d.id": "old-1"}]

    db.graph_query = _confirm_edges
    await kg_b.supersede_discovery_atomic("new-2", "old-1", status_updates={"status": "superseded"})
    assert set(mirrored_pairs) == {("new-1", "old-1"), ("new-2", "old-1")}
    assert db.conn.pending_mirrors == set()

    # Empty AGE MATCH result on MERGE SUPERSEDES (e.g., new-3 lacks an AGE vertex)
    # must keep pending_mirrors and _stale_age_nodes set instead of clearing them.
    async def _empty_merge(cypher, params, **kwargs):
        if "MERGE" in cypher and "SUPERSEDES" in cypher and params.get("new_id") == "new-3":
            return []
        return [{"d.id": "old-1"}] if "SET " in cypher else [{"r": "ok"}]

    db.graph_query = _empty_merge
    await kg_b.supersede_discovery_atomic("new-3", "old-1", status_updates={"status": "superseded"})
    assert ("new-3", "old-1") in db.conn.pending_mirrors
    assert "old-1" in kg_b._stale_age_nodes


@pytest.mark.asyncio
async def test_startup_repair_retains_pending_and_stale_when_one_of_two_edges_missing_in_age():
    db = _FakeSQLDB({
        "old-1": {
            "agent_id": "a1",
            "type": "note",
            "summary": "old",
            "status": "superseded",
            "details": "sql",
            "created_at": None,
            "updated_at": None,
        },
        "new-1": {"agent_id": "a2", "type": "note", "summary": "n1", "status": "open", "details": "d1"},
        "new-2": {"agent_id": "a3", "type": "note", "summary": "n2", "status": "open", "details": "d2"},
    })
    db.conn.edges.extend([
        ("new-1", "old-1", "supersedes", "supersedes", 1.0, "a2"),
        ("new-2", "old-1", "supersedes", "supersedes", 1.0, "a3"),
    ])
    db.conn.pending_mirrors.update({("new-1", "old-1"), ("new-2", "old-1")})

    async def _partial_age_repair(cypher, params, **kwargs):
        if "RETURN {src_id:" in cypher:
            return []
        if "SET d." in cypher:
            return [{"d.id": "old-1"}]
        if "MERGE" in cypher and "SUPERSEDES" in cypher:
            # Both AGE vertices exist, but MERGE for new-1 returns [] -> unconfirmed.
            return [] if params.get("new_id") == "new-1" else [{"r": "ok"}]
        if "RETURN new_d.id" in cypher:
            return [{"new_d.id": params.get("new_id")}]
        return []

    db.graph_query = _partial_age_repair
    kg = KnowledgeGraphAGE()
    kg._get_db = AsyncMock(return_value=db)
    await kg._sync_supersedes_from_age()

    assert db.conn.pending_mirrors == {("new-1", "old-1"), ("new-2", "old-1")}
    assert "old-1" in kg._stale_age_nodes
    assert kg._load_sync_pending is False
    assert kg._supersedes_synced is True


@pytest.mark.asyncio
async def test_update_and_supersede_acquire_advisory_lock_before_discovery_update():
    db = _FakeSQLDB({
        "old-1": {"agent_id": "a1", "status": "open"},
        "new-1": {"agent_id": "a2", "status": "open"},
        "new-2": {"agent_id": "a3", "status": "open"},
    })
    pg = KnowledgeGraphPostgres()
    pg._get_db = AsyncMock(return_value=db)

    assert await pg.update_discovery("old-1", {"status": "superseded", "superseded_by": "new-1"}) is True
    assert db.conn.sql_events[0] == "lock"
    assert db.conn.sql_events.index("lock") < db.conn.sql_events.index("update")

    db.conn.sql_events.clear()
    res = await db.kg_supersede_with_status(
        "new-2", "old-1", status_updates={"status": "superseded"}
    )
    assert res["success"] is True
    assert db.conn.sql_events[0] == "lock"
    assert db.conn.sql_events.index("lock") < db.conn.sql_events.index("update")


@pytest.mark.asyncio
async def test_atomic_supersede_schedules_embedding_refresh_and_recovers_stale_age_node():
    db = _FakeSQLDB({
        "old-1": {"agent_id": "a1", "type": "note", "summary": "old summary", "status": "open", "details": "initial"},
        "new-1": {"agent_id": "a2", "type": "note", "summary": "new", "status": "open", "details": "replacement"},
    })
    # Simulate AGE temporarily failing when supersede commits in SQL.
    db.graph_available = AsyncMock(return_value=True)
    db.graph_query = AsyncMock(side_effect=RuntimeError("AGE temporary error"))
    db.conn._row_overrides = True

    kg = KnowledgeGraphAGE()
    kg._get_db = AsyncMock(return_value=db)
    kg._schedule_embedding_refresh = MagicMock()

    res = await kg.supersede_discovery_atomic(
        new_id="new-1",
        old_id="old-1",
        status_updates={"status": "superseded", "details": "initial\n\nResolution notes: replaced by new-1"},
    )
    assert res["success"] is True
    assert "old-1" in kg._stale_age_nodes
    kg._schedule_embedding_refresh.assert_called_once_with("old-1")

    # AGE recovers, still holding stale d.status='open' on the AGE vertex.
    db.graph_query = AsyncMock(
        return_value=[{"d": {"id": "old-1", "agent_id": "a1", "type": "note", "summary": "old summary", "details": "initial", "status": "open", "tags": "[]"}}]
    )
    node = await kg.get_discovery("old-1")
    assert node is not None
    assert node.status == "superseded"
    assert "Resolution notes" in node.details
    assert "old-1" not in kg._stale_age_nodes
    assert "select_for_update" in db.conn.sql_events


@pytest.mark.asyncio
async def test_sync_supersedes_from_age_repairs_missing_edge_and_stale_status_on_startup():
    db = _FakeSQLDB({
        "old-1": {"agent_id": "a1", "type": "note", "summary": "old summary", "status": "superseded", "details": "canonical details"},
        "new-1": {"agent_id": "a2", "type": "note", "summary": "new", "status": "open", "details": "new"},
    })
    db.conn.edges.append(("new-1", "old-1", "supersedes", "supersedes", 1.0, "a2"))
    # AGE currently lacks the SUPERSEDES edge for new-1 -> old-1.
    db.graph_query = AsyncMock(return_value=[])

    kg = KnowledgeGraphAGE()
    kg._get_db = AsyncMock(return_value=db)
    await kg._sync_supersedes_from_age()

    cypher_calls = [c.args[0] for c in db.graph_query.await_args_list]
    assert any("SET d.status" in c for c in cypher_calls)
    assert any("SUPERSEDES" in c and "MERGE" in c for c in cypher_calls)


@pytest.mark.asyncio
async def test_atomic_supersede_retry_without_notes_repairs_full_canonical_details_in_txn():
    db = _FakeSQLDB({
        "old-1": {"agent_id": "a1", "status": "open", "details": "initial", "updated_at": None, "closure_class": None},
        "new-1": {"agent_id": "a2", "status": "open", "details": "rep1"},
        "new-2": {"agent_id": "a3", "status": "open", "details": "rep2"},
    })
    db.graph_available = AsyncMock(return_value=True)
    db.graph_query = AsyncMock(side_effect=RuntimeError("AGE down"))

    kg = KnowledgeGraphAGE()
    kg._get_db = AsyncMock(return_value=db)
    kg._schedule_embedding_refresh = MagicMock()

    # 1st supersede with notes commits SQL details/status while AGE fails (rollback savepoint only).
    res1 = await kg.supersede_discovery_atomic(
        new_id="new-1",
        old_id="old-1",
        status_updates={"status": "superseded", "details": "initial\n\nNotes saved in SQL"},
    )
    assert res1["success"] is True
    assert "old-1" in kg._stale_age_nodes
    assert db.conn.discoveries["old-1"]["details"] == "initial\n\nNotes saved in SQL"

    # 2nd supersede retries without details after AGE recovers:
    # must mirror inside the SQL txn (using conn) AND repair full canonical SQL details.
    mirror_calls = []

    async def _capture_graph_query(cypher, params, **kwargs):
        mirror_calls.append((cypher, params, kwargs.get("conn"), db.conn._tx_depth))
        return [{"d.id": "old-1"}]

    db.graph_query = _capture_graph_query
    res2 = await kg.supersede_discovery_atomic(
        new_id="new-2",
        old_id="old-1",
        status_updates={"status": "superseded"},
    )
    assert res2["success"] is True
    assert "old-1" not in kg._stale_age_nodes
    set_call = next(c for c in mirror_calls if "SET " in c[0])
    assert set_call[1]["val_status"] == "superseded"
    assert set_call[1]["val_details"] == "initial\n\nNotes saved in SQL"
    # Ran while inside the SQL transaction savepoint before outer commit.
    assert set_call[2] is db.conn
    assert set_call[3] >= 2


@pytest.mark.asyncio
async def test_partial_age_update_keeps_stale_marker_and_recovery_mirrors_all_fields_and_tags():
    db = _FakeSQLDB({
        "old-1": {"agent_id": "a1", "status": "open", "details": "initial"},
        "new-1": {"agent_id": "a2", "status": "open", "details": "rep"},
    })
    db.graph_available = AsyncMock(return_value=True)
    db.graph_query = AsyncMock(side_effect=RuntimeError("AGE outage"))

    kg = KnowledgeGraphAGE()
    kg._get_db = AsyncMock(return_value=db)
    kg._schedule_embedding_refresh = MagicMock()

    await kg.supersede_discovery_atomic(
        new_id="new-1",
        old_id="old-1",
        status_updates={"status": "superseded", "details": "notes"},
    )
    assert "old-1" in kg._stale_age_nodes

    # AGE comes back; a partial update (severity only) must NOT clear _stale_age_nodes.
    db.graph_query = AsyncMock(return_value=[{"d.id": "old-1"}])
    with patch("src.knowledge_notices.set_notice_actor", AsyncMock()):
        assert await kg.update_discovery("old-1", {"severity": "high"}) is True
    assert "old-1" in kg._stale_age_nodes

    # Full recovery on get_discovery locks & reads SQL inside the repair txn before clearing.
    db.conn.discoveries["old-1"] = {
        "id": "old-1",
        "agent_id": "a1",
        "type": "bug_found",
        "summary": "updated summary",
        "details": "notes",
        "status": "superseded",
        "severity": "high",
        "tags": ["repair-tag"],
        "created_at": "2026-12-01T00:00:00+00:00",
        "updated_at": "2026-12-02T00:00:00+00:00",
        "resolved_at": "2026-12-02T00:00:00+00:00",
        "closure_class": "fixed",
        "closure_evidence": {"pr": 3490},
    }
    captured = []

    async def _capture_repair(cypher, params, **kwargs):
        captured.append((cypher, params, db.conn._tx_depth))
        return [{"d": {"id": "old-1", "agent_id": "a1", "type": "note", "summary": "stale", "details": "initial", "status": "open", "tags": "[]"}}]

    db.graph_query = _capture_repair
    recovered = await kg.get_discovery("old-1")
    assert recovered is not None
    assert recovered.summary == "updated summary"
    assert recovered.tags == ["repair-tag"]
    assert "old-1" not in kg._stale_age_nodes
    assert "select_for_update" in db.conn.sql_events

    set_cipher, set_params, tx_depth = next((c, p, d) for c, p, d in captured if "SET d." in c)
    assert tx_depth >= 1
    for key in ("val_status", "val_resolved_at", "val_updated_at", "val_severity", "val_type", "val_summary", "val_details", "val_tags", "val_closure_class", "val_closure_evidence"):
        assert key in set_params
    assert any("TAGGED" in c and p.get("tag_name") == "repair-tag" for c, p, _ in captured)


@pytest.mark.asyncio
async def test_supersede_discovery_mirror_pending_distinguishes_orphans_from_age_failures():
    # Case 1: SQL-only orphan (MERGE -> [], vertex existence check -> []) must NOT stick pending.
    db_orphan = _FakeSQLDB({
        "old-1": {"agent_id": "a1", "status": "open"},
        "new-1": {"agent_id": "a2", "status": "open"},
    })
    db_orphan.graph_available = AsyncMock(return_value=True)
    db_orphan.graph_query = AsyncMock(side_effect=[[], []])

    kg_orphan = KnowledgeGraphAGE()
    kg_orphan._get_db = AsyncMock(return_value=db_orphan)
    res_orphan = await kg_orphan.supersede_discovery("new-1", "old-1")
    assert res_orphan["success"] is True
    assert db_orphan.conn.pending_mirrors == set()
    assert "old-1" not in kg_orphan._stale_age_nodes

    # Case 2: Both AGE vertices exist yet MERGE returns [] -> marks pending + stale.
    db_empty = _FakeSQLDB({
        "old-1": {"agent_id": "a1", "status": "open"},
        "new-1": {"agent_id": "a2", "status": "open"},
    })
    db_empty.graph_available = AsyncMock(return_value=True)
    db_empty.graph_query = AsyncMock(side_effect=[[], [{"new_d.id": "new-1"}]])

    kg_empty = KnowledgeGraphAGE()
    kg_empty._get_db = AsyncMock(return_value=db_empty)
    res_empty = await kg_empty.supersede_discovery("new-1", "old-1")
    assert res_empty["success"] is True
    assert ("new-1", "old-1") in db_empty.conn.pending_mirrors
    assert "old-1" in kg_empty._stale_age_nodes

    # Case 3: AGE unavailable or MERGE raises -> marks pending + stale.
    db_err = _FakeSQLDB({
        "old-1": {"agent_id": "a1", "status": "open"},
        "new-1": {"agent_id": "a2", "status": "open"},
    })
    db_err.graph_available = AsyncMock(return_value=True)
    db_err.graph_query = AsyncMock(side_effect=RuntimeError("AGE timeout"))

    kg_err = KnowledgeGraphAGE()
    kg_err._get_db = AsyncMock(return_value=db_err)
    res_err = await kg_err.supersede_discovery("new-1", "old-1")
    assert res_err["success"] is True
    assert ("new-1", "old-1") in db_err.conn.pending_mirrors
    assert "old-1" in kg_err._stale_age_nodes

    db_down = _FakeSQLDB({
        "old-1": {"agent_id": "a1", "status": "open"},
        "new-1": {"agent_id": "a2", "status": "open"},
    })
    db_down.graph_available = AsyncMock(return_value=False)

    kg_down = KnowledgeGraphAGE()
    kg_down._get_db = AsyncMock(return_value=db_down)
    res_down = await kg_down.supersede_discovery("new-1", "old-1")
    assert res_down["success"] is True
    assert ("new-1", "old-1") in db_down.conn.pending_mirrors
    assert "old-1" in kg_down._stale_age_nodes


@pytest.mark.asyncio
async def test_unpending_sql_only_missing_vertex_edge_does_not_loop_startup_sync_or_mark_stale():
    db = _FakeSQLDB({
        "old-1": {
            "agent_id": "a1",
            "type": "note",
            "summary": "old",
            "status": "superseded",
            "details": "sql",
        },
        "new-1": {"agent_id": "a2", "type": "note", "summary": "new", "status": "open", "details": "new"},
    })
    # Unpending SQL-only edge whose endpoint vertex is absent in AGE (MERGE -> []).
    db.conn.edges.append(("new-1", "old-1", "supersedes", "supersedes", 1.0, "a2"))
    db.graph_available = AsyncMock(return_value=True)
    db.graph_query = AsyncMock(return_value=[])

    kg = KnowledgeGraphAGE()
    kg._get_db = AsyncMock(return_value=db)
    await kg._sync_supersedes_from_age()

    assert "old-1" not in kg._stale_age_nodes
    assert kg._load_sync_pending is False
    assert kg._supersedes_synced is True

    # Subsequent _ensure_supersedes_synced calls must not repeat the startup scan.
    calls_after_first = db.graph_query.await_count
    with patch.object(kg, "_sync_supersedes_from_age", AsyncMock()) as mock_sync:
        await kg._ensure_supersedes_synced(db)
        mock_sync.assert_not_awaited()
    assert db.graph_query.await_count == calls_after_first


@pytest.mark.asyncio
async def test_load_empty_graph_rehydrate_clears_confirmed_pending_and_retains_unconfirmed():
    # Case 1: Empty AGE graph rehydrates all incoming supersedes edges -> clears pending + stale.
    db_ok = _FakeSQLDB({
        "old-1": {"agent_id": "a1", "type": "note", "summary": "old", "status": "superseded", "details": "d"},
        "new-1": {"agent_id": "a2", "type": "note", "summary": "new", "status": "open", "details": "n"},
    })
    db_ok.conn.edges.append(("new-1", "old-1", "supersedes", "supersedes", 1.0, "a2"))
    db_ok.conn.pending_mirrors.add(("new-1", "old-1"))
    db_ok.graph_available = AsyncMock(return_value=True)
    db_ok.graph_query = AsyncMock(return_value=[{"r": "ok"}])

    kg_ok = KnowledgeGraphAGE()
    kg_ok._get_db = AsyncMock(return_value=db_ok)
    kg_ok._stale_age_nodes.add("old-1")
    kg_ok._count_postgres_discoveries = AsyncMock(return_value=2)
    kg_ok._count_age_discoveries = AsyncMock(return_value=0)
    kg_ok._import_discovery_row = AsyncMock()
    kg_ok._sync_supersedes_from_age = AsyncMock()

    await kg_ok.load()
    assert db_ok.conn.pending_mirrors == set()
    assert "old-1" not in kg_ok._stale_age_nodes
    assert kg_ok._load_sync_pending is False

    # Case 2: Multiple incoming supersedes edges to old-1, one fails to match in AGE -> retain both.
    db_partial = _FakeSQLDB({
        "old-1": {"agent_id": "a1", "type": "note", "summary": "old", "status": "superseded", "details": "d"},
        "new-1": {"agent_id": "a2", "type": "note", "summary": "n1", "status": "open", "details": "d1"},
        "new-2": {"agent_id": "a3", "type": "note", "summary": "n2", "status": "open", "details": "d2"},
    })
    db_partial.conn.edges.extend([
        ("new-1", "old-1", "supersedes", "supersedes", 1.0, "a2"),
        ("new-2", "old-1", "supersedes", "supersedes", 1.0, "a3"),
    ])
    db_partial.conn.pending_mirrors.update({("new-1", "old-1"), ("new-2", "old-1")})
    db_partial.graph_available = AsyncMock(return_value=True)

    async def _rehydrate_partial(cypher, params, **kwargs):
        if "SUPERSEDES" in cypher and params.get("new_id") == "new-2":
            return []
        return [{"r": "ok"}]

    db_partial.graph_query = _rehydrate_partial

    kg_partial = KnowledgeGraphAGE()
    kg_partial._get_db = AsyncMock(return_value=db_partial)
    kg_partial._count_postgres_discoveries = AsyncMock(return_value=3)
    kg_partial._count_age_discoveries = AsyncMock(return_value=0)
    kg_partial._import_discovery_row = AsyncMock()
    kg_partial._sync_supersedes_from_age = AsyncMock()

    await kg_partial.load()
    assert db_partial.conn.pending_mirrors == {("new-1", "old-1"), ("new-2", "old-1")}
    assert "old-1" in kg_partial._stale_age_nodes


@pytest.mark.asyncio
async def test_update_discovery_error_reporting_distinguishes_rejected_supersession_from_not_found():
    from src.mcp_handlers.knowledge import handlers as kg_handlers
    from src.mcp_handlers.knowledge.mutation_helpers import _UpdateResponseError

    old_node = DiscoveryNode(
        id="old-1",
        agent_id="owner-1",
        type="note",
        summary="old",
        details="details",
        status="open",
        severity="low",
    )

    # (a) False without SupersedesEdgeRejectedError -> reports not found, does not misblame superseded_by.
    fake_graph = MagicMock()
    fake_graph.get_discovery = AsyncMock(return_value=old_node)
    fake_graph.update_discovery = AsyncMock(return_value=False)
    fake_graph.pop_last_update_error = MagicMock(return_value=None)

    server = MagicMock()
    server.agent_metadata = {}
    server.monitors = {}
    with (
        patch("src.mcp_handlers.context.get_context_agent_id", return_value="owner-1"),
        patch("src.mcp_handlers.context.get_context_resolved_agent_id", return_value="owner-1"),
        patch("src.mcp_handlers.shared.get_mcp_server", return_value=server),
        patch("src.mcp_handlers.knowledge.handlers.mcp_server", server),
        patch("src.mcp_handlers.knowledge.mutation_helpers.mcp_server", server),
        patch("src.mcp_handlers.knowledge.handlers.get_knowledge_graph", AsyncMock(return_value=fake_graph)),
    ):
        res_not_found = parse_result(
            await kg_handlers.handle_update_discovery_status_graph(
                {"discovery_id": "old-1", "status": "superseded", "superseded_by": "new-1"}
            )
        )
    assert res_not_found["success"] is False
    assert res_not_found["error"] == "Discovery 'old-1' not found"

    # (b) Real KnowledgeGraphPostgres rejects self-supersession -> surfaces exact error message.
    db = _FakeSQLDB({"old-1": {"agent_id": "owner-1", "status": "open"}})
    pg = KnowledgeGraphPostgres()
    pg._get_db = AsyncMock(return_value=db)

    pg_wrapper = MagicMock()
    pg_wrapper.get_discovery = AsyncMock(return_value=old_node)
    pg_wrapper.update_discovery = pg.update_discovery
    pg_wrapper.pop_last_update_error = pg.pop_last_update_error

    with (
        patch("src.mcp_handlers.context.get_context_agent_id", return_value="owner-1"),
        patch("src.mcp_handlers.context.get_context_resolved_agent_id", return_value="owner-1"),
        patch("src.mcp_handlers.shared.get_mcp_server", return_value=server),
        patch("src.mcp_handlers.knowledge.handlers.mcp_server", server),
        patch("src.mcp_handlers.knowledge.mutation_helpers.mcp_server", server),
        patch("src.mcp_handlers.knowledge.handlers.get_knowledge_graph", AsyncMock(return_value=pg_wrapper)),
    ):
        res_rejected = parse_result(
            await kg_handlers.handle_update_discovery_status_graph(
                {"discovery_id": "old-1", "status": "superseded", "superseded_by": "old-1"}
            )
        )
    assert res_rejected["success"] is False
    assert "Failed to update discovery 'old-1':" in res_rejected["error"]
    assert "cannot supersede itself" in res_rejected["error"]
    assert pg.pop_last_update_error() is None


def test_reconcile_supersedes_validated_graph_name(monkeypatch):
    import importlib.util
    from pathlib import Path

    script_path = (
        Path(__file__).resolve().parents[1]
        / "scripts"
        / "diagnostics"
        / "reconcile_supersedes_edges.py"
    )
    spec = importlib.util.spec_from_file_location("reconcile_supersedes_edges", script_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    monkeypatch.delenv("DB_AGE_GRAPH", raising=False)
    assert mod._validated_graph_name() == "governance_graph"

    monkeypatch.setenv("DB_AGE_GRAPH", "custom_env_graph")
    assert mod._validated_graph_name() == "custom_env_graph"
    assert mod._validated_graph_name("custom_graph_2") == "custom_graph_2"

    with pytest.raises(ValueError, match="Invalid AGE graph identifier"):
        mod._validated_graph_name("bad-name; DROP SCHEMA")


@pytest.mark.asyncio
async def test_supersede_discovery_atomic_sql_only_orphan_does_not_stick_pending():
    db = _FakeSQLDB({
        "old-1": {"agent_id": "a1", "status": "open", "details": "sql orphan"},
        "new-1": {"agent_id": "a2", "status": "open", "details": "replacement"},
    })
    db.graph_available = AsyncMock(return_value=True)
    # Neither vertex exists in AGE -> SET, vertex check, MERGE, and endpoint check all return [].
    db.graph_query = AsyncMock(return_value=[])

    kg = KnowledgeGraphAGE()
    kg._get_db = AsyncMock(return_value=db)
    res = await kg.supersede_discovery_atomic(
        new_id="new-1",
        old_id="old-1",
        status_updates={"status": "superseded"},
    )
    assert res["success"] is True
    assert [(e[0], e[1]) for e in db.conn.edges] == [("new-1", "old-1")]
    assert db.conn.pending_mirrors == set()
    assert "old-1" not in kg._stale_age_nodes


@pytest.mark.asyncio
async def test_rehydrate_from_postgres_serializes_with_concurrent_supersede_and_scopes_clear():
    # Part 1: Full rehydration serializes on the supersedes advisory lock so a
    # concurrent supersede cannot land between snapshot fetch and pending clear.
    base_db = _FakeSQLDB({
        "old-1": {"agent_id": "a1", "type": "note", "summary": "old", "status": "open", "details": "initial"},
        "new-1": {"agent_id": "a2", "type": "note", "summary": "n1", "status": "open", "details": "d1"},
        "new-2": {"agent_id": "a3", "type": "note", "summary": "n2", "status": "open", "details": "d2"},
    })
    base_db.conn.edges.append(("new-1", "old-1", "supersedes", "supersedes", 1.0, "a2"))
    base_db.conn.pending_mirrors.add(("new-1", "old-1"))
    base_db.graph_available = AsyncMock(return_value=True)

    class _TxConnHandle:
        def __init__(self, shared: _FakeSQLConn):
            self._shared = shared
            self._tx_depth = 0
            self._advisory_held = False

        @asynccontextmanager
        async def transaction(self):
            self._tx_depth += 1
            try:
                yield self
            finally:
                self._tx_depth -= 1
                if self._tx_depth == 0 and self._advisory_held:
                    self._advisory_held = False
                    self._shared._advisory_lock.release()

        async def execute(self, sql: str, *args):
            if "pg_advisory_xact_lock" in sql:
                self._shared.advisory_lock_calls += 1
                self._shared.sql_events.append("lock")
                if not self._advisory_held:
                    await self._shared._advisory_lock.acquire()
                    self._advisory_held = True
                return "SELECT 1"
            return await self._shared.execute(sql, *args)

        def __getattr__(self, name: str):
            return getattr(self._shared, name)

    @asynccontextmanager
    async def _isolated_tx():
        handle = _TxConnHandle(base_db.conn)
        async with handle.transaction() as tx_conn:
            yield tx_conn

    base_db.transaction = _isolated_tx

    rehydrating = asyncio.Event()
    release_rehydrate = asyncio.Event()
    timeline: list[str] = []

    async def _slow_import(conn, row):
        if row["id"] == "old-1":
            rehydrating.set()
            await release_rehydrate.wait()

    async def _age_behavior(cypher, params, **kwargs):
        if params.get("new_id") == "new-2" or params.get("val_details") == "notes":
            raise RuntimeError("AGE outage during concurrent supersede")
        return [{"r": "ok"}]

    base_db.graph_query = _age_behavior

    kg_rehydrate = KnowledgeGraphAGE()
    kg_rehydrate._get_db = AsyncMock(return_value=base_db)
    kg_rehydrate._import_discovery_row = AsyncMock(side_effect=_slow_import)

    kg_writer = KnowledgeGraphAGE()
    kg_writer._get_db = AsyncMock(return_value=base_db)

    async def _run_rehydrate():
        res = await kg_rehydrate._rehydrate_from_postgres()
        timeline.append("rehydrate_done")
        return res

    async def _run_concurrent_supersede():
        await rehydrating.wait()
        # Even though concurrent writer is allowed to run while rehydrate paused,
        # its advisory lock must wait until rehydrate commits.
        res = await kg_writer.supersede_discovery_atomic(
            "new-2",
            "old-1",
            status_updates={"status": "superseded", "details": "notes"},
        )
        timeline.append("supersede_done")
        return res

    t_rehydrate = asyncio.create_task(_run_rehydrate())
    t_supersede = asyncio.create_task(_run_concurrent_supersede())
    await rehydrating.wait()
    await asyncio.sleep(0.02)
    assert timeline == []  # supersede cannot acquire advisory lock before rehydrate finishes
    release_rehydrate.set()

    res_rehydrate, res_supersede = await asyncio.gather(t_rehydrate, t_supersede)
    assert res_rehydrate["supersedes_edges"] == 1
    assert res_supersede["success"] is True
    assert timeline == ["rehydrate_done", "supersede_done"]
    assert ("new-2", "old-1") in base_db.conn.pending_mirrors
    assert ("new-1", "old-1") not in base_db.conn.pending_mirrors
    assert base_db.conn.discoveries["old-1"]["details"] == "notes"

    # Part 2: Scoped clear refuses to wipe pending flags when an unconfirmed SQL edge exists.
    async with base_db.transaction() as tx_conn:
        await base_db.kg_clear_pending_age_mirror_in_tx(
            tx_conn, "old-1", confirmed_sources=["new-1"]
        )
    assert ("new-2", "old-1") in base_db.conn.pending_mirrors


@pytest.mark.asyncio
async def test_concurrent_atomic_supersede_preserves_both_resolution_notes():
    from src.mcp_handlers.knowledge import handlers as kg_handlers

    base_db = _FakeSQLDB({
        "old-1": {
            "agent_id": "owner-1",
            "type": "bug_found",
            "summary": "old bug",
            "status": "open",
            "severity": "low",
            "details": "Initial details.",
            "tags": [],
        },
        "new-1": {"agent_id": "a1", "type": "note", "summary": "fix 1", "status": "open", "details": "d1"},
        "new-2": {"agent_id": "a2", "type": "note", "summary": "fix 2", "status": "open", "details": "d2"},
    })

    class _IsolatedTxConn:
        def __init__(self, shared: _FakeSQLConn):
            self._shared = shared
            self._tx_depth = 0
            self._advisory_held = False

        @asynccontextmanager
        async def transaction(self):
            self._tx_depth += 1
            try:
                yield self
            finally:
                self._tx_depth -= 1
                if self._tx_depth == 0 and self._advisory_held:
                    self._advisory_held = False
                    self._shared._advisory_lock.release()

        async def execute(self, sql: str, *args):
            if "pg_advisory_xact_lock" in sql:
                self._shared.advisory_lock_calls += 1
                if not self._advisory_held:
                    await self._shared._advisory_lock.acquire()
                    self._advisory_held = True
                return "SELECT 1"
            return await self._shared.execute(sql, *args)

        def __getattr__(self, name: str):
            return getattr(self._shared, name)

    @asynccontextmanager
    async def _isolated_acquire():
        yield _IsolatedTxConn(base_db.conn)

    base_db.acquire = _isolated_acquire

    pg = KnowledgeGraphPostgres()
    pg._get_db = AsyncMock(return_value=base_db)

    prep_count = 0
    both_prepped = asyncio.Event()
    orig_get_discovery = pg.get_discovery

    async def _barrier_get_discovery(discovery_id: str):
        nonlocal prep_count
        node = await orig_get_discovery(discovery_id)
        if discovery_id == "old-1":
            prep_count += 1
            if prep_count == 2:
                both_prepped.set()
            # Hold both callers on their initial _prepare_supersede_notes read so
            # both start with the pre-supersede "Initial details." snapshot.
            await asyncio.wait_for(both_prepped.wait(), timeout=2.0)
        return node

    pg.get_discovery = _barrier_get_discovery  # type: ignore[method-assign]

    server = MagicMock()
    server.agent_metadata = {}
    server.monitors = {}
    with (
        patch("src.mcp_handlers.context.get_context_agent_id", return_value=None),
        patch("src.mcp_handlers.context.get_context_resolved_agent_id", return_value="bound-caller"),
        patch("src.mcp_handlers.shared.get_mcp_server", return_value=server),
        patch("src.mcp_handlers.knowledge.handlers.mcp_server", server),
        patch("src.mcp_handlers.knowledge.mutation_helpers.mcp_server", server),
        patch("src.mcp_handlers.knowledge.mutation_helpers.get_knowledge_graph", AsyncMock(return_value=pg)),
        patch("src.knowledge_notices.set_notice_actor", AsyncMock()),
    ):
        res_a_raw, res_b_raw = await asyncio.gather(
            kg_handlers.handle_supersede_discovery({
                "discovery_id": "new-1",
                "supersedes_id": "old-1",
                "resolution_notes": "First note from A",
            }),
            kg_handlers.handle_supersede_discovery({
                "discovery_id": "new-2",
                "supersedes_id": "old-1",
                "resolution_notes": "Second note from B",
            }),
        )

    res_a = parse_result(res_a_raw)
    res_b = parse_result(res_b_raw)
    assert res_a["success"] is True
    assert res_b["success"] is True
    assert res_a.get("resolution_notes_appended_to") == "old-1"
    assert res_b.get("resolution_notes_appended_to") == "old-1"
    final_details = base_db.conn.discoveries["old-1"]["details"]
    assert "Initial details." in final_details
    assert "First note from A" in final_details
    assert "Second note from B" in final_details


@pytest.mark.asyncio
async def test_get_discovery_recovers_from_sql_when_age_raises_for_stale_target():
    db = _FakeSQLDB({
        "old-1": {
            "agent_id": "a1",
            "type": "note",
            "summary": "old summary",
            "status": "open",
            "details": "initial",
        },
        "new-1": {
            "agent_id": "a2",
            "type": "note",
            "summary": "new",
            "status": "open",
            "details": "replacement",
        },
    })
    db.graph_available = AsyncMock(return_value=True)
    db.graph_query = AsyncMock(side_effect=RuntimeError("AGE still unreachable"))

    kg_writer = KnowledgeGraphAGE()
    kg_writer._get_db = AsyncMock(return_value=db)
    res = await kg_writer.supersede_discovery_atomic(
        new_id="new-1",
        old_id="old-1",
        status_updates={"status": "superseded", "details": "initial\n\nSaved notes"},
    )
    assert res["success"] is True
    assert "old-1" in kg_writer._stale_age_nodes
    assert ("new-1", "old-1") in db.conn.pending_mirrors

    # While AGE remains down (graph_query continues to raise), both the writer instance
    # (stale marker) and a separate reader (durable pending flag) must serve SQL.
    node_writer = await kg_writer.get_discovery("old-1")
    assert node_writer is not None
    assert node_writer.status == "superseded"
    assert "Saved notes" in node_writer.details

    kg_reader = KnowledgeGraphAGE()
    kg_reader._get_db = AsyncMock(return_value=db)
    node_reader = await kg_reader.get_discovery("old-1")
    assert node_reader is not None
    assert node_reader.status == "superseded"
    assert "Saved notes" in node_reader.details


@pytest.mark.asyncio
async def test_pending_mirror_preserves_age_metadata_and_quotes_custom_graph_schema():
    import importlib.util
    from pathlib import Path

    # 1) SQL fallback query() and stale get_discovery() preserve AGE confidence/provenance_chain.
    db = _FakeSQLDB({
        "old-1": {
            "agent_id": "a1",
            "type": "note",
            "summary": "old summary",
            "status": "superseded",
            "details": "sql details",
        },
        "other-1": {
            "agent_id": "a2",
            "type": "insight",
            "summary": "unrelated",
            "status": "open",
            "details": "body",
        },
    })
    db.conn.edges.append(("new-1", "old-1", "supersedes", "supersedes", 1.0, "a2"))
    db.conn.pending_mirrors.add(("new-1", "old-1"))
    db.graph_available = AsyncMock(return_value=True)

    async def _overlay_queries(cypher, params, **kwargs):
        if "WHERE d.id IN" in cypher:
            return [
                {"id": "old-1", "metadata": {"confidence": 0.85, "provenance_chain": ["p0"]}},
                {"id": "other-1", "metadata": {"confidence": 0.91, "provenance_chain": ["p1"]}},
            ]
        if "SET d." in cypher:
            return [{"d.id": "old-1"}]
        return [{"r": "ok"}]

    db.graph_query = _overlay_queries
    db.kg_query = AsyncMock(
        return_value=[
            {
                "id": "other-1",
                "agent_id": "a2",
                "type": "insight",
                "summary": "unrelated",
                "status": "open",
                "details": "body",
            }
        ]
    )

    kg = KnowledgeGraphAGE()
    kg._get_db = AsyncMock(return_value=db)
    kg._supersedes_synced = True

    docs = await kg.query()
    assert len(docs) == 1
    assert docs[0].confidence == 0.91
    assert docs[0].provenance_chain == ["p1"]

    kg._stale_age_nodes.add("old-1")
    node = await kg.get_discovery("old-1")
    assert node is not None
    assert node.confidence == 0.85
    assert node.provenance_chain == ["p0"]

    # 2) reconcile_supersedes quotes mixed-case graph schema names cleanly.
    script_path = (
        Path(__file__).resolve().parents[1]
        / "scripts"
        / "diagnostics"
        / "reconcile_supersedes_edges.py"
    )
    spec = importlib.util.spec_from_file_location("reconcile_supersedes_edges", script_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    seen_sql: list[str] = []

    class _MixedCaseConn:
        async def fetchval(self, sql, *args):
            seen_sql.append(sql)
            return True

        async def fetch(self, sql, *args):
            seen_sql.append(sql)
            return []

        async def close(self):
            pass

    with patch("scripts.diagnostics.reconcile_supersedes_edges.asyncpg.connect", AsyncMock(return_value=_MixedCaseConn())):
        await mod.reconcile_supersedes("postgresql://fake", apply=False, graph_name="CustomGraph")

    assert any('to_regclass(\'"CustomGraph"."SUPERSEDES"\')' in q for q in seen_sql)
    assert any('FROM "CustomGraph"."SUPERSEDES"' in q and 'JOIN "CustomGraph"."Discovery"' in q for q in seen_sql)


@pytest.mark.asyncio
async def test_get_corrected_by_keeps_live_corrections_newest_first_and_is_failsoft():
    def reply(day, response_type="correction", status="open", to="old-1"):
        return {"agent_id": "a2", "status": status, "response_to_id": to,
                "response_type": response_type, "created_at": f"2026-12-{day:02}"}

    db = _FakeSQLDB({
        "old-1": {"agent_id": "a1", "status": "open"},
        "fix-old-cold": reply(2, status="cold"),
        "fix-new": reply(9, "supersedes"),
        "fix-null-status": reply(5, status=None),
        "fix-replaced": reply(10, status="superseded"),
        "fix-disputed": reply(11, status="disputed"),
        "fix-rejected": reply(12, status="wont_fix"),
        "more-detail": reply(13, "elaboration"),
        "objection": reply(14, "disagree"),
        "self": reply(15, to="self"),
    })
    for backend in (KnowledgeGraphPostgres(), KnowledgeGraphAGE()):
        backend._get_db = AsyncMock(return_value=db)
        assert await backend.get_corrected_by(["old-1", "self", "x"]) == {
            "old-1": ["fix-new", "fix-null-status", "fix-old-cold"]}
        assert await backend.get_corrected_by([]) == {}
        backend._get_db = AsyncMock(side_effect=RuntimeError("db down"))
        assert await backend.get_corrected_by(["old-1"]) == {}
