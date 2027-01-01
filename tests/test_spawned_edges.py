"""Tests for SPAWNED edge Cypher query builder in src.db.age_queries."""

from datetime import datetime

from src.db.age_queries import create_spawned_edge


class TestCreateSpawnedEdgeCypher:
    """Test query builder output for SPAWNED edges."""

    def test_basic_spawned_edge(self):
        """SPAWNED edge with no optional props."""
        cypher, params = create_spawned_edge("parent-123", "child-456")
        assert "MATCH (parent:Agent" in cypher
        assert "MATCH (child:Agent" in cypher
        assert "MERGE (parent)-[r:SPAWNED" in cypher
        assert params["parent_id"] == "parent-123"
        assert params["child_id"] == "child-456"

    def test_spawned_edge_with_reason(self):
        """SPAWNED edge includes spawn_reason property."""
        cypher, params = create_spawned_edge(
            "parent-123", "child-456", spawn_reason="thread_fork"
        )
        assert "spawn_reason" in cypher
        assert params["spawn_reason"] == "thread_fork"

    def test_spawned_edge_with_timestamp(self):
        """SPAWNED edge includes at property."""
        ts = datetime(2026, 3, 6, 12, 0, 0)
        cypher, params = create_spawned_edge(
            "parent-123", "child-456", at=ts
        )
        assert "at" in cypher
        assert params["at"] == "2026-03-06T12:00:00"

    def test_spawned_edge_with_all_props(self):
        """SPAWNED edge with both reason and timestamp."""
        ts = datetime(2026, 3, 6, 12, 0, 0)
        cypher, params = create_spawned_edge(
            "parent-123", "child-456",
            spawn_reason="escalation", at=ts
        )
        assert "spawn_reason" in cypher
        assert "at" in cypher
        assert params["spawn_reason"] == "escalation"
        assert params["at"] == "2026-03-06T12:00:00"

    def test_spawned_edge_returns_r(self):
        """Query returns the edge."""
        cypher, _ = create_spawned_edge("p", "c")
        assert "RETURN r" in cypher
