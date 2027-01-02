"""Regression tests for missing typing imports and remaining HTTP query int validations.

Covers:
1. Missing `Optional` in `src.mcp_handlers.introspection.tool_introspection` and
   missing `Any` in `src.mcp_handlers.updates.phases` (latent `NameError` under
   `typing.get_type_hints()` and eager annotation evaluation).
2. Remaining unguarded `int(request.query_params.get(...))` paths in
   `src/http_routes/overview.py` (`/api/incidents`, `/api/activity`) and
   `src/http_routes/health.py` (`/debug/memory`).
"""

import inspect
import typing
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from src.http_routes.health import http_debug_memory
from src.http_routes.overview import http_activity, http_incidents


@pytest.fixture(autouse=True)
def _no_http_api_token(monkeypatch):
    monkeypatch.delenv("UNITARES_HTTP_API_TOKEN", raising=False)


@pytest.fixture
def client():
    app = Starlette(
        routes=[
            Route("/api/incidents", http_incidents, methods=["GET"]),
            Route("/api/activity", http_activity, methods=["GET"]),
            Route("/debug/memory", http_debug_memory, methods=["GET"]),
        ]
    )
    return TestClient(app, client=("127.0.0.1", 50000))


def test_tool_introspection_and_phases_type_hints_resolve():
    """Calling typing.get_type_hints() must not raise NameError on missing typing imports."""
    from src.mcp_handlers.introspection import tool_introspection
    from src.mcp_handlers.updates import phases

    for mod in (tool_introspection, phases):
        checked = 0
        for _, fn in inspect.getmembers(mod, inspect.isfunction):
            if fn.__module__ != mod.__name__:
                continue
            hints = typing.get_type_hints(fn)
            assert isinstance(hints, dict)
            checked += 1
        assert checked > 0


@pytest.mark.parametrize("raw_limit", ["not-an-integer", "", "   ", "1.5", "1_000", "9" * 5000])
def test_incidents_invalid_limit_returns_400(client, raw_limit):
    mock_db = AsyncMock(return_value=[])
    with patch("src.audit_db.query_audit_events_async", new=mock_db):
        r = client.get("/api/incidents", params={"limit": raw_limit})

    assert r.status_code == 400
    body = r.json()
    assert body["success"] is False
    assert body["parameter"] == "limit"
    assert body["incidents"] == []
    mock_db.assert_not_awaited()


@pytest.mark.parametrize("param", ["window", "bucket"])
@pytest.mark.parametrize("raw_val", ["not-an-integer", "", "1.5", "1_0", "9" * 5000])
def test_activity_invalid_int_params_return_400(client, param, raw_val):
    r = client.get("/api/activity", params={param: raw_val})
    assert r.status_code == 400
    body = r.json()
    assert body["success"] is False
    assert body["parameter"] == param
    assert body["buckets"] == []


def test_activity_valid_int_params_succeed(client):
    r = client.get("/api/activity?window=60&bucket=5")
    assert r.status_code == 200
    body = r.json()
    assert body["success"] is True
    assert body["window_minutes"] == 60
    assert body["bucket_minutes"] == 5


@pytest.mark.parametrize(
    "raw_top",
    ["not-an-integer", "", "1.5", "1_0", "0", "-1", "501", "9" * 5000],
)
def test_debug_memory_invalid_top_returns_400(client, raw_top):
    with patch("tracemalloc.is_tracing", return_value=True), patch(
        "tracemalloc.take_snapshot"
    ) as mock_snap:
        r = client.get("/debug/memory", params={"top": raw_top})

    assert r.status_code == 400
    body = r.json()
    assert body["success"] is False
    assert body["parameter"] == "top"
    mock_snap.assert_not_called()


def test_debug_memory_valid_top_succeeds(client):
    fake_stat = SimpleNamespace(traceback="foo.py:1", size=1024 * 1024, count=3)
    fake_snap = MagicMock()
    fake_snap.filter_traces.return_value = fake_snap
    fake_snap.statistics.return_value = [fake_stat]

    with patch("tracemalloc.is_tracing", return_value=True), patch(
        "tracemalloc.take_snapshot", return_value=fake_snap
    ), patch("tracemalloc.get_traced_memory", return_value=(1024 * 1024, 2 * 1024 * 1024)):
        r = client.get("/debug/memory?top=5")

    assert r.status_code == 200
    body = r.json()
    assert len(body["top_allocations"]) == 1
    assert body["top_allocations"][0]["count"] == 3
