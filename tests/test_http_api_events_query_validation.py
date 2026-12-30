"""Regression tests for numeric query parameter validation on GET /api/events.

Dogfood finding ba1d993b04852f12 (2026-12-28):
GET /api/events?limit=not-an-integer returned HTTP 500 with an uncaught
ValueError ("invalid literal for int() with base 10: 'not-an-integer'")
instead of a structured HTTP 400 client-validation error. The same unguarded
int() path existed for `since` and negative/out-of-range values.
"""

from unittest.mock import AsyncMock, patch

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from src.event_detector import event_detector
from src.http_api import http_events


@pytest.fixture(autouse=True)
def clear_events():
    event_detector.clear_events()
    event_detector._recent_fingerprints.clear()
    event_detector._event_counter = 0
    yield
    event_detector.clear_events()
    event_detector._recent_fingerprints.clear()
    event_detector._event_counter = 0


@pytest.fixture(autouse=True)
def _no_http_api_token(monkeypatch):
    monkeypatch.delenv("UNITARES_HTTP_API_TOKEN", raising=False)


@pytest.fixture
def client():
    app = Starlette(routes=[Route("/api/events", http_events, methods=["GET"])])
    return TestClient(app, client=("127.0.0.1", 50000))


def _seed(count: int = 3):
    for i in range(count):
        event_detector.record_event({
            "type": "agent_new",
            "message": f"event {i}",
            "severity": "info",
            "fingerprint": f"seed-validation-{i}",
        })


@pytest.mark.parametrize(
    "raw_limit",
    [
        "not-an-integer",
        "",
        "   ",
        "1.5",
        "1_000",
        "true",
        "0",
        "-1",
        "-50",
        "1001",
        "9" * 5000,
    ],
)
def test_events_invalid_limit_returns_400(client, raw_limit):
    mock_db = AsyncMock(return_value=[])
    with patch("src.audit_db.query_audit_events_async", new=mock_db):
        r = client.get("/api/events", params={"limit": raw_limit})

    assert r.status_code == 400
    body = r.json()
    assert body["success"] is False
    assert body["parameter"] == "limit"
    assert body["events"] == []
    assert "limit" in body["error"]
    mock_db.assert_not_awaited()


@pytest.mark.parametrize(
    "raw_since",
    [
        "not-an-integer",
        "",
        "   ",
        "1.5",
        "1_0",
        "2026-12-28T00:00:00Z",
        "-1",
        "9" * 5000,
    ],
)
def test_events_invalid_since_returns_400(client, raw_since):
    mock_db = AsyncMock(return_value=[])
    with patch("src.audit_db.query_audit_events_async", new=mock_db):
        r = client.get("/api/events", params={"since": raw_since})

    assert r.status_code == 400
    body = r.json()
    assert body["success"] is False
    assert body["parameter"] == "since"
    assert body["events"] == []
    assert "since" in body["error"]
    mock_db.assert_not_awaited()


def test_events_valid_limit_and_since_still_work(client):
    _seed(4)
    with patch("src.audit_db.query_audit_events_async", new=AsyncMock(return_value=[])):
        r_limit = client.get("/api/events?limit=2")
        assert r_limit.status_code == 200
        assert r_limit.json()["count"] == 2

        r_padded = client.get("/api/events", params={"limit": " 3 ", "since": " 1 "})
        assert r_padded.status_code == 200
        body = r_padded.json()
        assert body["success"] is True
        assert body["count"] == 3
        assert all(e["event_id"] > 1 for e in body["events"])

        r_max = client.get("/api/events?limit=1000&since=0")
        assert r_max.status_code == 200
        assert r_max.json()["count"] == 4
