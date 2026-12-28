"""Migrations that join Apache AGE tables must not compare graph ids directly.

The `=` for `graphid` lives in `ag_catalog`, which is not on the search path a
migration runs with. Migration 089 compared them directly and failed on every
database that has the graph, after passing on test databases that do not.
"""

import re
from pathlib import Path

import pytest

MIGRATIONS = sorted((Path(__file__).resolve().parents[1] / "db/postgres/migrations").glob("*.sql"))
GRAPH_ID = r"\b\w+\.(?:id|start_id|end_id)\b"
BARE_JOIN = re.compile(rf"ON\s+{GRAPH_ID}\s*=\s*{GRAPH_ID}", re.IGNORECASE)


def _graph_joins(sql: str) -> list[str]:
    """Join conditions on a line that names an edge's start or end."""
    return [line.strip() for line in sql.splitlines() if re.search(r"\b(start_id|end_id)\b", line)]


@pytest.mark.parametrize("path", MIGRATIONS, ids=lambda p: p.name)
def test_graph_ids_are_compared_as_text(path):
    bare = [line for line in _graph_joins(path.read_text()) if BARE_JOIN.search(line)]
    assert not bare, f"compare graph ids as text (id::text = start_id::text): {bare}"


def test_the_check_sees_a_bare_comparison():
    assert BARE_JOIN.search('JOIN g."Discovery" s ON s.id = e.start_id')
    assert not BARE_JOIN.search('JOIN g."Discovery" s ON s.id::text = e.start_id::text')
