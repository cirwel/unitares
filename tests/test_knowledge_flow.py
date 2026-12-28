"""Cross-agent knowledge flow (/v1/knowledge/flow, Discoveries panel).

query_cross_agent_knowledge_flow had no caller, and as written it could not
run: graph_query maps one return expression to its single result column, and
the builder returned three bare columns (an AGE column-arity error). These
tests pin the builder's runnable shape, the label resolution, and the route's
gate and graph-unavailable answer.
"""

from __future__ import annotations

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from src import knowledge_flow as kf
from src.db.age_queries import query_cross_agent_knowledge_flow
from src.http_routes import overview


# --- builder ------------------------------------------------------------------

def test_builder_returns_one_map_expression():
    cypher, params = query_cross_agent_knowledge_flow(limit=10)
    assert params == {}
    returns = [line.strip() for line in cypher.splitlines() if line.strip().startswith("RETURN")]
    assert returns == ["RETURN {builder: builder, source: source, links: links}"]
    assert "LIMIT 10" in cypher


def test_builder_follows_related_to_from_the_citing_discovery():
    cypher, _ = query_cross_agent_knowledge_flow()
    # Directed: the store path writes RELATED_TO from the new discovery to the
    # ones it cites. An undirected match would count every pair both ways.
    assert "(d1:Discovery)-[:RELATED_TO]->(d2:Discovery)" in cypher


@pytest.mark.parametrize("raw, expected", [(0, 1), (-5, 1), (7, 7)])
def test_builder_limit_is_at_least_one(raw, expected):
    cypher, _ = query_cross_agent_knowledge_flow(limit=raw)
    assert f"LIMIT {expected}" in cypher


@pytest.mark.parametrize("raw, expected", [(None, 25), ("x", 25), ("0", 1), ("500", 100), ("40", 40)])
def test_route_limit_is_clamped(raw, expected):
    assert kf.clamp_limit(raw) == expected


# --- query --------------------------------------------------------------------

class _Conn:
    def __init__(self, labels=None):
        self.labels = labels or {}
        self.fetched = []

    async def fetch(self, sql, *args):
        ids = list(args[0])
        self.fetched.append(ids)
        return [{"id": i, "label": self.labels.get(i)} for i in ids]


class _DB:
    def __init__(self, rows, labels=None, graph="available", *, fail_flow=None):
        self.rows = rows
        self.graph = graph
        self.fail_flow = fail_flow
        self.conn = _Conn(labels or {})
        self.queries = []

    async def graph_status(self):
        return self.graph

    async def kg_query_knowledge_flow(self, limit=25):
        self.queries.append(("kg_query_knowledge_flow", (limit,)))
        if self.fail_flow is not None:
            raise self.fail_flow
        return self.rows

    def acquire(self):
        conn = self.conn

        class _Ctx:
            async def __aenter__(self):
                return conn

            async def __aexit__(self, *a):
                return False
        return _Ctx()


@pytest.mark.asyncio
async def test_flows_carry_labels_and_fall_back_to_ids():
    db = _DB(
        [{"builder": "b-1", "source": "s-1", "links": 4}, {"builder": "b-2", "source": "s-1", "links": 1}],
        labels={"b-1": "builder-one", "s-1": "source-one"},
    )
    out = await kf.query_knowledge_flow(db, limit=5)
    assert out["success"] and out["graph_available"] and out["limit"] == 5
    assert out["flows"][0] == {
        "builder": "b-1", "source": "s-1", "links": 4,
        "builder_label": "builder-one", "source_label": "source-one",
    }
    assert out["flows"][1]["builder_label"] is None
    assert db.conn.fetched == [["b-1", "b-2", "s-1"]]
    assert db.queries == [("kg_query_knowledge_flow", (5,))]


@pytest.mark.asyncio
async def test_malformed_rows_are_skipped():
    db = _DB([{"builder": "b-1"}, "not-a-row", {"builder": "b-1", "source": "s-1", "links": None}])
    out = await kf.query_knowledge_flow(db)
    assert out["flows"] == [{"builder": "b-1", "source": "s-1", "links": 0, "builder_label": None, "source_label": None}]


@pytest.mark.asyncio
async def test_query_knowledge_flow_uses_sql_without_requiring_age():
    db = _DB([{"builder": "b-1", "source": "s-1", "links": 2}], graph="absent")
    out = await kf.query_knowledge_flow(db)
    assert out["success"] is True
    assert out["graph_available"] is True
    assert out["flows"] == [
        {"builder": "b-1", "source": "s-1", "links": 2, "builder_label": None, "source_label": None}
    ]


# --- graph_status: absent vs probe failure -------------------------------------
#
# graph_available() folds every failure into False. The panel must not tell a
# reader "no graph backend" when the backend exists and its probe failed, so
# graph_status keeps the two apart. These run the real GraphMixin probe chain
# against a fake connection.

class _AgeConn:
    def __init__(self, *, installed, probe_error=None, ext_error=None, unprivileged=False):
        self.installed, self.probe_error, self.ext_error = installed, probe_error, ext_error
        self.unprivileged = unprivileged

    async def fetchval(self, sql, *args):
        if sql == "SELECT current_setting('is_superuser') = 'off'":
            return self.unprivileged
        if "pg_extension" in sql:
            if self.ext_error:
                raise self.ext_error
            return self.installed
        if "ag_graph" in sql:
            return True
        raise AssertionError(f"unexpected fetchval: {sql}")

    async def execute(self, sql, *args):
        if self.unprivileged and "LOAD 'age'" in sql:
            raise AssertionError('Non-superuser must use administrator preload')
        if not self.installed and "LOAD 'age'" in sql:
            raise RuntimeError("could not access file \"age\"")
        return None

    async def fetch(self, sql, *args):
        if "cypher(" in sql:
            if self.probe_error:
                raise self.probe_error
            return [{"result": "1"}]
        return [{"id": "b-1", "label": None}]


def _mixin_db(**conn_kwargs):
    from src.db.mixins.graph import GraphMixin

    conn = _AgeConn(**conn_kwargs)

    class _Backend(GraphMixin):
        _age_graph = "governance_graph"

        def acquire(self):
            class _Ctx:
                async def __aenter__(self):
                    return conn

                async def __aexit__(self, *a):
                    return False
            return _Ctx()

        async def graph_query(self, cypher, params):
            return []

    return _Backend()


@pytest.mark.asyncio
async def test_graph_status_absent_when_age_is_not_installed():
    assert await _mixin_db(installed=False).graph_status() == "absent"


@pytest.mark.asyncio
async def test_graph_status_error_when_the_probe_fails_on_an_installed_graph():
    db = _mixin_db(installed=True, probe_error=RuntimeError("connection reset"))
    assert await db.graph_available() is False  # the boolean cannot tell them apart
    assert await db.graph_status() == "error"


@pytest.mark.asyncio
async def test_graph_status_error_when_the_extension_check_fails():
    db = _mixin_db(installed=True, ext_error=RuntimeError("timeout"))
    assert await db.graph_status() == "error"


@pytest.mark.asyncio
@pytest.mark.parametrize('unprivileged', [False, True])
async def test_graph_status_available_when_the_probe_succeeds(unprivileged):
    assert await _mixin_db(installed=True, unprivileged=unprivileged).graph_status() == "available"


@pytest.mark.asyncio
async def test_base_backend_without_graph_support_is_absent():
    from src.db.base import DatabaseBackend

    class _NoGraph:
        graph_available = DatabaseBackend.graph_available
        graph_status = DatabaseBackend.graph_status

    assert await _NoGraph().graph_status() == "absent"


@pytest.mark.asyncio
async def test_no_links_skips_the_label_lookup():
    db = _DB([])
    out = await kf.query_knowledge_flow(db)
    assert out["graph_available"] and out["flows"] == []
    assert db.conn.fetched == []


# --- route --------------------------------------------------------------------

@pytest.fixture
def _local_posture(monkeypatch):
    for key in ("UNITARES_HTTP_API_TOKEN", "UNITARES_MCP_BEARER_TOKENS", "UNITARES_REST_STRICT"):
        monkeypatch.delenv(key, raising=False)


def _client(peer):
    app = Starlette(routes=[Route("/v1/knowledge/flow", overview.http_knowledge_flow, methods=["GET"])])
    return TestClient(app, client=peer)


def test_route_is_gated(_local_posture):
    r = _client(("203.0.113.7", 44444)).get("/v1/knowledge/flow")
    assert r.status_code == 401
    assert "flows" not in r.text


def test_route_serves_flows(_local_posture, monkeypatch):
    db = _DB([{"builder": "b-1", "source": "s-1", "links": 3}], labels={"b-1": "b"})
    monkeypatch.setattr("src.db.get_db", lambda: db)
    body = _client(("127.0.0.1", 50000)).get("/v1/knowledge/flow?limit=500").json()
    assert body["success"] and body["limit"] == 100
    assert body["flows"][0]["links"] == 3 and body["flows"][0]["builder_label"] == "b"


def test_route_failure_is_a_500_without_detail(_local_posture, monkeypatch):
    monkeypatch.setattr("src.db.get_db", lambda: _DB([], fail_flow=RuntimeError("secret detail")))
    r = _client(("127.0.0.1", 50000)).get("/v1/knowledge/flow")
    assert r.status_code == 500
    assert "secret detail" not in r.text


def test_route_probe_failure_is_503_without_detail(_local_posture, monkeypatch):
    monkeypatch.setattr("src.db.get_db", lambda: _DB([], fail_flow=ConnectionError("secret detail")))
    r = _client(("127.0.0.1", 50000)).get("/v1/knowledge/flow")
    assert r.status_code == 503
    body = r.json()
    assert body["success"] is False
    assert "graph_available" not in body
    assert "secret detail" not in r.text


def test_route_asyncpg_disconnect_is_503_without_detail(_local_posture, monkeypatch):
    asyncpg = pytest.importorskip("asyncpg")
    monkeypatch.setattr(
        "src.db.get_db",
        lambda: _DB([], fail_flow=asyncpg.ConnectionDoesNotExistError("secret detail")),
    )
    r = _client(("127.0.0.1", 50000)).get("/v1/knowledge/flow")
    assert r.status_code == 503
    body = r.json()
    assert body["success"] is False
    assert "secret detail" not in r.text


def test_route_serves_empty_flows_without_age(_local_posture, monkeypatch):
    monkeypatch.setattr("src.db.get_db", lambda: _DB([], graph="absent"))
    r = _client(("127.0.0.1", 50000)).get("/v1/knowledge/flow")
    assert r.status_code == 200
    assert r.json() == {"success": True, "graph_available": True, "limit": 25, "flows": []}


def test_route_is_registered():
    from src import http_api

    import inspect

    assert http_api.http_knowledge_flow is overview.http_knowledge_flow
    assert 'Route("/v1/knowledge/flow", http_knowledge_flow, methods=["GET"])' in inspect.getsource(http_api)
