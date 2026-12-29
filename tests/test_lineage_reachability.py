"""Transitive lineage-succession reachability over canonical relational
``core.identities`` (shadow mode by default).

Pins the recoverable-by-construction contract: any failure yields an EMPTY set
(caller keeps single-hop behavior), and the relational CTE over
``core.identities`` is the sole authoritative path (never invokes AGE
``db.graph_query``).
"""

import pytest
from unittest.mock import AsyncMock, patch

from src.mcp_handlers.lifecycle import lineage_reachability as lr


class _AcquireCtx:
    def __init__(self, conn):
        self._conn = conn

    async def __aenter__(self):
        return self._conn

    async def __aexit__(self, *a):
        return False


class _DbWithConn:
    def __init__(self, conn):
        self._conn = conn

    def acquire(self):
        return _AcquireCtx(self._conn)


# --------------------------------------------------------------------------
# reachable_ancestors — recoverability + CTE-authoritative contract
# --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_empty_input_returns_empty():
    assert await lr.reachable_ancestors([]) == set()
    assert await lr.reachable_ancestors([None, ""]) == set()


@pytest.mark.asyncio
async def test_reachable_ancestors_returns_cte_set_and_never_calls_graph_query():
    conn = AsyncMock()
    conn.fetch = AsyncMock(return_value=[{"agent_id": "a"}, {"agent_id": "b"}])
    db = _DbWithConn(conn)
    db.graph_query = AsyncMock(side_effect=AssertionError("graph_query must not be called"))
    with patch.object(lr, "get_db", return_value=db):
        result = await lr.reachable_ancestors({"child1"})
    assert result == {"a", "b"}
    db.graph_query.assert_not_called()


@pytest.mark.asyncio
async def test_cte_failure_returns_empty_recoverable():
    with patch.object(lr, "get_db", return_value=object()), \
         patch.object(lr, "_cte_ancestors", AsyncMock(side_effect=RuntimeError("db down"))):
        assert await lr.reachable_ancestors({"child1"}) == set()


@pytest.mark.asyncio
async def test_get_db_failure_returns_empty():
    with patch.object(lr, "get_db", side_effect=RuntimeError("no db")):
        assert await lr.reachable_ancestors({"child1"}) == set()


# --------------------------------------------------------------------------
# _cte_ancestors — succession filter + parsing
# --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_cte_ancestors_parses_and_filters_nulls():
    conn = AsyncMock()
    conn.fetch = AsyncMock(
        return_value=[{"agent_id": "p1"}, {"agent_id": "gp1"}, {"agent_id": None}]
    )
    out = await lr._cte_ancestors(_DbWithConn(conn), {"c1"}, 5)
    assert out == {"p1", "gp1"}
    # The non-succession exclusion list is passed to the query.
    passed = conn.fetch.await_args.args
    assert list(lr._NON_SUCCESSION_SPAWN_REASONS) == passed[2]
    assert "dialectic_reviewer" in passed[2]


@pytest.mark.asyncio
async def test_cte_depth_is_clamped():
    conn = AsyncMock()
    conn.fetch = AsyncMock(return_value=[])
    await lr._cte_ancestors(_DbWithConn(conn), {"c1"}, 999)
    assert conn.fetch.await_args.args[3] == lr._MAX_DEPTH  # clamped


# --------------------------------------------------------------------------
# measure_transitive_expansion — shadow delta
# --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_measure_reports_delta_beyond_single_hop():
    with patch.object(lr, "reachable_ancestors", AsyncMock(return_value={"p1", "gp1", "ggp1"})):
        summary = await lr.measure_transitive_expansion({"c1"}, {"p1"})
    assert summary == {
        "single_hop": 1,
        "transitive_total": 3,
        "new_beyond_single_hop": 2,
    }


@pytest.mark.asyncio
async def test_measure_no_expansion_when_subset():
    with patch.object(lr, "reachable_ancestors", AsyncMock(return_value={"p1"})):
        summary = await lr.measure_transitive_expansion({"c1"}, {"p1", "p2"})
    assert summary["new_beyond_single_hop"] == 0
