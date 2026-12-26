"""Telemetry projections on the per-agent append-only history endpoint."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from src.eisv_telemetry import build_eisv_telemetry_envelope
from src.http_api import http_agent_history


class _Acquire:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, *_args):
        return False


class _DB:
    def __init__(self, rows, *, identity_ids=(1,)):
        self._rows = rows
        self._identity_ids = list(identity_ids)
        self.conn = type("Conn", (), {})()

        async def _fetch(sql, *args):
            if "FROM core.identities" in sql:
                return [{"identity_id": iid} for iid in self._identity_ids]
            return self._rows

        self.conn.fetch = AsyncMock(side_effect=_fetch)

    def acquire(self):
        return _Acquire(self.conn)


def _envelope():
    return build_eisv_telemetry_envelope(
        metrics={"E": 0.6, "I": 0.8, "S": 0.2, "V": -0.2,
                 "primary_eisv_source": "behavioral"},
        behavioral_snapshot={
            "E": 0.6, "I": 0.8, "S": 0.2, "V": -0.2,
            "confidence": 0.8, "raw_obs": [0.7, 0.8, 0.2],
            "obs_source": "physical",
        },
        submitted_sensor={"E": 0.7, "I": 0.8, "S": 0.2, "V": -0.1},
        submitted_source="physical",
        derivation={"kind": "caller_published_sensor", "missing_inputs": []},
        policy_evaluation={"action": "proceed", "sub_action": "guide"},
        enforcement={"requested": False, "applied": False},
        measurement_id="measurement-1",
    )


def _row():
    return {
        "recorded_at": datetime(2026, 8, 9, 18, 0, tzinfo=timezone.utc),
        "e": 0.6,
        "i": 0.8,
        "s_entropy": 0.2,
        "v": -0.2,
        "coherence": 0.5,
        "risk_score": 0.1,
        "state_json": {"E": 0.6, "eisv_telemetry": _envelope()},
        "epistemic_class": "agent_report",
        "telemetry_available": True,
        "total": 1,
        "agent_report_total": 1,
        "substrate_total": 0,
        "telemetry_total": 1,
    }


def _client():
    app = Starlette(routes=[
        Route("/v1/agents/{agent_id}/history", http_agent_history, methods=["GET"]),
    ])
    return TestClient(app)


def test_history_returns_compact_source_and_actuator_summary_by_default():
    db = _DB([_row()])
    with patch("src.http_routes.access._check_http_auth", return_value=True), \
         patch("src.db.get_db", return_value=db):
        response = _client().get("/v1/agents/agent-1/history")

    assert response.status_code == 200
    point = response.json()["points"][0]
    assert point["telemetry"]["measurement_source"] == "physical"
    assert point["telemetry"]["behavioral_confidence"] == 0.8
    assert point["epistemic_class"] == "agent_report"
    assert point["telemetry_available"] is True
    assert "telemetry_envelope" not in point
    assert response.json()["telemetry_included"] is False
    assert response.json()["observation_summary"] == {
        "state_rows": 1,
        "agent_reports": 1,
        "substrate_rows": 0,
        "other_rows": 0,
        "telemetry_envelopes": 1,
    }


def test_history_can_opt_into_the_full_append_only_envelope():
    db = _DB([_row()])
    with patch("src.http_routes.access._check_http_auth", return_value=True), \
         patch("src.db.get_db", return_value=db):
        response = _client().get(
            "/v1/agents/agent-1/history?include_telemetry=true"
        )

    point = response.json()["points"][0]
    assert point["telemetry_envelope"]["schema"] == "eisv.telemetry.v1"
    assert point["telemetry_envelope"]["measurement_id"] == "measurement-1"
    assert response.json()["telemetry_included"] is True


def test_history_exposes_legacy_substrate_rows_without_calling_them_reports():
    row = _row()
    row.update({
        "state_json": {"E": 0.6, "epistemic_class": "substrate_interpretation"},
        "epistemic_class": "substrate_interpretation",
        "telemetry_available": False,
        "total": 42,
        "agent_report_total": 0,
        "substrate_total": 42,
        "telemetry_total": 0,
    })
    db = _DB([row])
    with patch("src.http_routes.access._check_http_auth", return_value=True), \
         patch("src.db.get_db", return_value=db):
        response = _client().get("/v1/agents/agent-1/history")

    payload = response.json()
    assert payload["observation_summary"] == {
        "state_rows": 42,
        "agent_reports": 0,
        "substrate_rows": 42,
        "other_rows": 0,
        "telemetry_envelopes": 0,
    }
    assert payload["points"][0]["telemetry"]["schema"] == (
        "eisv.telemetry.summary.legacy"
    )
    assert payload["points"][0]["telemetry"]["missing_inputs"] == [
        "eisv_telemetry"
    ]


def test_history_carries_the_action_and_verdict_paired_with_each_risk():
    """The governance action / verdict tier persisted alongside risk_score.

    Both live in state_json (record_agent_state writes them there), so the
    endpoint reads them from the row it already selects — no extra column,
    no join. Verified against 30d of live core.agent_state on 2026-08-27:
    39,335 non-synthetic rows, 100% carrying action + verdict + risk_score,
    vocabulary guide / approve / cirs_block / risk_pause.
    """
    row = _row()
    row["state_json"] = {
        **row["state_json"], "action": "risk_pause", "verdict": "high-risk",
    }
    db = _DB([row])
    with patch("src.http_routes.access._check_http_auth", return_value=True), \
         patch("src.db.get_db", return_value=db):
        response = _client().get("/v1/agents/agent-1/history")

    point = response.json()["points"][0]
    assert point["action"] == "risk_pause"
    assert point["verdict"] == "high-risk"
    # The risk it is paired with must still be the persisted, pre-adjustment
    # value — the trajectory-identity enrichment rewrites the response
    # envelope, never this state row.
    assert point["risk"] == 0.1


def test_history_reports_a_missing_action_as_null_not_as_approve():
    """Rows written before the action-write carry neither key.

    Defaulting those to 'approve'/'safe' would invent a clean governance
    record the data does not support, and would silently inflate any
    approve-rate a consumer computes from this endpoint.
    """
    db = _DB([_row()])  # state_json has no action/verdict
    with patch("src.http_routes.access._check_http_auth", return_value=True), \
         patch("src.db.get_db", return_value=db):
        response = _client().get("/v1/agents/agent-1/history")

    point = response.json()["points"][0]
    assert point["action"] is None
    assert point["verdict"] is None


@pytest.mark.parametrize("option,envelope_indexes", [
    ("latest", [2]), ("true", [0, 1, 2]), ("false", []),
])
def test_history_envelope_modes_preserve_points(option, envelope_indexes):
    rows = [_row() for _ in range(3)]
    for index, row in enumerate(rows):
        row["recorded_at"] += timedelta(hours=index)
        row["total"] = 3
    db = _DB(rows)
    with patch("src.http_routes.access._check_http_auth", return_value=True), \
         patch("src.db.get_db", return_value=db):
        response = _client().get(
            f"/v1/agents/agent-1/history?include_telemetry={option}"
        )
    payload = response.json()
    assert len(payload["points"]) == 3
    assert [i for i, point in enumerate(payload["points"])
            if "telemetry_envelope" in point] == envelope_indexes
    assert all("telemetry" in point for point in payload["points"])
    assert payload["telemetry_included"] is bool(envelope_indexes)
    # One identity resolution query + one state query serves both trajectory
    # statistics and every envelope mode.
    assert db.conn.fetch.await_count == 2


def test_latest_envelope_does_not_substitute_an_older_measurement():
    rows = [_row(), _row()]
    rows[-1]["state_json"] = {"E": 0.6}
    rows[-1]["telemetry_available"] = False
    rows[-1]["recorded_at"] += timedelta(hours=1)
    db = _DB(rows)
    with patch("src.http_routes.access._check_http_auth", return_value=True), \
         patch("src.db.get_db", return_value=db):
        payload = _client().get(
            "/v1/agents/agent-1/history?include_telemetry=latest"
        ).json()
    assert not any("telemetry_envelope" in point for point in payload["points"])
    assert payload["telemetry_mode"] == "latest"


def test_missing_history_has_no_invented_duration_cadence_or_slopes():
    db = _DB([])
    with patch("src.http_routes.access._check_http_auth", return_value=True), \
         patch("src.db.get_db", return_value=db):
        payload = _client().get("/v1/agents/agent-1/history?mode=all").json()
    context = payload["trajectory_context"]
    assert context["status"] == "no_observations"
    assert context["subject"] == {"kind": "agent", "agent_id": "agent-1"}
    assert context["source"] == "core.agent_state"
    assert context["policy_applied"] is False
    assert context["observations"] == context["points_returned"] == 0
    assert context["elapsed_seconds"] is None
    assert context["first_observed_at"] is context["last_observed_at"] is None
    assert context["cadence"]["gap_count"] == 0
    assert context["cadence"]["median_seconds"] is None
    assert context["slopes_per_hour"] == dict.fromkeys("EISV")


def test_unknown_agent_skips_state_history_query():
    db = _DB([_row()], identity_ids=())
    with patch("src.http_routes.access._check_http_auth", return_value=True), \
         patch("src.db.get_db", return_value=db):
        payload = _client().get("/v1/agents/unknown-agent/history").json()
    assert payload["points"] == []
    assert payload["trajectory_context"]["status"] == "no_observations"
    assert db.conn.fetch.await_count == 1


async def _query_fixture_history(fixture_rows, mode="recent", limit=3):
    """Run the endpoint's actual SQL over inline data, in a read-only transaction.

    The existing test database supplies only the PostgreSQL engine. These CTEs
    require no schema, migrations, temporary tables, or writes. Missing local
    PostgreSQL skips only these SQL integration cases; CI provides it.
    """
    asyncpg = pytest.importorskip("asyncpg")
    from tests.test_db_utils import TEST_DB_URL

    try:
        conn = await asyncpg.connect(TEST_DB_URL, timeout=2)
    except (OSError, asyncpg.PostgresError):
        pytest.skip("PostgreSQL test connection unavailable")
    try:
        db = _DB([])
        with patch("src.http_routes.access._check_http_auth", return_value=True), \
             patch("src.db.get_db", return_value=db):
            response = _client().get(
                f"/v1/agents/agent-1/history?mode={mode}&limit={limit}"
            )
        assert response.status_code == 200
        sql, *arguments = db.conn.fetch.call_args.args
        sql = sql.replace("core.agent_state", "fixture_states")
        fixture_ctes = """
            WITH fixture_states AS (
                SELECT * FROM jsonb_to_recordset($4::jsonb) AS fixture(
                    state_id bigint, identity_id bigint, recorded_at timestamptz,
                    integrity real, entropy real, volatility real, coherence real,
                    risk_score real, state_json jsonb, epistemic_class text,
                    synthetic boolean
                )
            ),
        """
        sql = fixture_ctes + sql.strip().removeprefix("WITH ")
        async with conn.transaction(readonly=True):
            rows = await conn.fetch(sql, *arguments, json.dumps(fixture_rows))
        # Pass raw asyncpg.Record rows directly (where JSONB arrives as str, matching
        # src/db/postgres_backend.py which registers no custom JSONB codec).
        db = _DB(rows)
        with patch("src.http_routes.access._check_http_auth", return_value=True), \
             patch("src.db.get_db", return_value=db):
            return _client().get(
                f"/v1/agents/agent-1/history?mode={mode}&limit={limit}"
            ).json()
    finally:
        await conn.close()


def _fixture_rows(hours):
    start = datetime(2026, 8, 9, 0, 0, tzinfo=timezone.utc)
    rows = []
    for index, hour in enumerate(hours):
        envelope = _envelope()
        envelope["measurement"]["primary"]["source"] = (
            "ode_fallback" if index < 2 else "behavioral"
        )
        envelope["measurement"]["behavioral"]["observation_source"] = (
            "physical" if index < 5 else "behavioral_sensor"
        )
        envelope["measurement"]["behavioral"]["warmup"] = {
            "phase": "cold" if index < 4 else "baselined"
        }
        rows.append({
            "state_id": index + 1, "identity_id": 1,
            "recorded_at": (start + timedelta(hours=hour)).isoformat(),
            "integrity": hour / 40, "entropy": 0.2, "volatility": -hour / 100,
            "coherence": 0.5, "risk_score": 0.1,
            "state_json": {"E": float(index == 3), "eisv_telemetry": envelope},
            "epistemic_class": "agent_report", "synthetic": False,
        })
    return rows


@pytest.mark.asyncio
async def test_recent_scope_excludes_prior_gaps_and_regime_transitions():
    payload = await _query_fixture_history(_fixture_rows([0, 1, 2, 10, 11, 12, 13, 20]))
    context = payload["trajectory_context"]
    assert context["observations"] == context["points_returned"] == 3
    assert context["total_observations"] == 8
    assert context["elapsed_seconds"] == 8 * 3600
    assert context["requested_window"]["basis"] == "latest_observations"
    assert context["cadence"]["gap_count"] == 2
    assert context["cadence"]["median_seconds"] == 4 * 3600
    assert context["cadence"]["max_seconds"] == 7 * 3600
    assert context["transitions"]["primary_source"] == 0
    assert context["transitions"]["measurement_source"] == 0
    assert context["transitions"]["maturity_phase"] == 0
    assert context["slopes_per_hour"]["E"] == 0
    assert context["slopes_per_hour"]["I"] == pytest.approx(0.025)
    assert context["slopes_per_hour"]["V"] == pytest.approx(-0.01)


@pytest.mark.asyncio
async def test_all_scope_statistics_use_observations_before_decimation():
    payload = await _query_fixture_history(
        _fixture_rows([0, 1, 2, 10, 11, 12, 13, 20]), mode="all"
    )
    context = payload["trajectory_context"]
    assert context["observations"] == 8
    assert context["points_returned"] == 5
    assert context["sampling"] == "event_index_decimation"
    assert context["elapsed_seconds"] == 20 * 3600
    assert context["cadence"]["gap_count"] == 7
    assert context["cadence"]["median_seconds"] == 3600
    assert context["cadence"]["p95_seconds"] == pytest.approx(7.7 * 3600)
    assert context["cadence"]["max_seconds"] == 8 * 3600
    # The first source transition occurs on a point omitted by decimation.
    assert context["transitions"]["primary_source"] == 1
    assert context["transitions"]["measurement_source"] == 2
    assert context["transitions"]["maturity_phase"] == 1
    assert context["slopes_per_hour"]["E"] == pytest.approx(11 / 2751)
    assert context["slopes_per_hour"]["I"] == pytest.approx(0.025)
    assert context["slopes_per_hour"]["S"] == pytest.approx(0)
    assert context["slopes_per_hour"]["V"] == pytest.approx(-0.01)
    assert context["slope_observations"] == dict.fromkeys("EISV", 8)


@pytest.mark.asyncio
async def test_chart_runs_retain_hidden_source_and_instrument_changes():
    rows = _fixture_rows(range(9))
    for index, row in enumerate(rows):
        state = row["state_json"]
        measurement = state["eisv_telemetry"]["measurement"]
        measurement["primary"]["source"] = "behavioral"
        measurement["behavioral"]["observation_source"] = (
            "continuity_fallback" if index == 4 else "behavioral_sensor"
        )
        measurement["coherence"] = {
            "source": "legacy_tanh_v", "role": "ode_control_feedback",
        }
        state["eisv_instrument"] = {"id": "v1" if index < 6 else "v2"}
    payload = await _query_fixture_history(rows, mode="all", limit=2)
    # Decimation retains rows 1,4,8,9; both the fallback and return to the
    # behavioral sensor are hidden, but the chart still cannot connect 4->8.
    assert [p["chart_segments"]["eisv"] for p in payload["points"]] == [1, 1, 4, 4]
    # Coherence does not change producer at the behavioral-input boundary.
    # Its own run breaks only when the instrument version changes.
    assert [p["chart_segments"]["coherence"] for p in payload["points"]] == [1, 1, 2, 2]


@pytest.mark.asyncio
async def test_chart_runs_track_coherence_producer_independently():
    rows = _fixture_rows([0, 1, 2])
    for index, row in enumerate(rows):
        measurement = row["state_json"]["eisv_telemetry"]["measurement"]
        measurement["primary"]["source"] = "behavioral"
        measurement["coherence"] = {
            "source": "legacy_tanh_v" if index == 0 else "manifold",
            "role": "ode_control_feedback" if index == 0 else "eis_structural_measurement",
        }
    payload = await _query_fixture_history(rows)
    assert [p["chart_segments"]["eisv"] for p in payload["points"]] == [1, 1, 1]
    assert [p["chart_segments"]["coherence"] for p in payload["points"]] == [1, 2, 2]


@pytest.mark.asyncio
@pytest.mark.parametrize("hours", [[0], [0, 0]])
async def test_zero_time_span_never_produces_a_slope(hours):
    payload = await _query_fixture_history(_fixture_rows(hours))
    context = payload["trajectory_context"]
    assert context["observations"] == len(hours)
    assert context["cadence"]["gap_count"] == len(hours) - 1
    assert context["slopes_per_hour"] == dict.fromkeys("EISV")
    assert context["elapsed_seconds"] == (None if len(hours) == 1 else 0)


@pytest.mark.asyncio
async def test_statistics_preserve_missing_values_and_exclude_bootstrap_rows():
    rows = _fixture_rows([0, 1, 2, 3])
    del rows[0]["state_json"]["E"]
    del rows[1]["state_json"]["eisv_telemetry"]
    rows[2]["synthetic"] = True
    payload = await _query_fixture_history(rows, mode="all")
    context = payload["trajectory_context"]
    assert context["observations"] == context["total_observations"] == 3
    assert context["cadence"]["gap_count"] == 2
    assert context["cadence"]["max_seconds"] == 2 * 3600
    assert context["transitions"]["unknown_source_observations"] == 1
    assert context["transitions"]["unknown_maturity_observations"] == 1
    assert context["slope_observations"] == {"E": 2, "I": 3, "S": 3, "V": 3}
    assert payload["points"][0]["E"] is None


def test_pause_divergence_endpoint_reads_via_audit_mixin():
    from src.http_routes.telemetry import http_enforcement_divergence

    last_ts = datetime(2026, 11, 18, 12, 0, tzinfo=timezone.utc)
    conn = type("Conn", (), {})()
    conn.fetchrow = AsyncMock(
        side_effect=[
            {"produced": 12, "gap_suppressed": 7, "delivered": 3},
            {"last_delivered": last_ts},
        ]
    )
    conn.fetch = AsyncMock(
        return_value=[{"week": "11-16", "produced": 4, "delivered": 1}]
    )

    class _DivDB:
        def acquire(self):
            return _Acquire(conn)

    app = Starlette(
        routes=[Route("/v1/enforcement/divergence", http_enforcement_divergence, methods=["GET"])]
    )
    with patch("src.http_routes.access._check_http_auth", return_value=True), \
         patch("src.db.get_db", return_value=_DivDB()):
        resp = TestClient(app).get("/v1/enforcement/divergence?days=30")

    assert resp.status_code == 200
    body = resp.json()
    assert body["window_days"] == 30
    assert body["produced_pauses"] == 12
    assert body["gap_suppressed"] == 7
    assert body["delivered_pauses"] == 3
    assert body["last_delivered_at"] == last_ts.isoformat()
    assert body["weekly"] == [{"week": "11-16", "produced": 4, "delivered": 1}]


def test_history_projects_behavioral_innovation_without_full_envelope():
    row = _row()
    env = build_eisv_telemetry_envelope(
        metrics={
            "E": 0.68, "I": 0.75, "S": 0.24, "V": -0.07,
            "primary_eisv_source": "behavioral",
        },
        behavioral_snapshot={
            "E": 0.68, "I": 0.75, "S": 0.24, "V": -0.07,
            "confidence": 0.8,
            "raw_obs": [0.62, 0.75, 0.30],
            "innovation": {"E": -0.068, "I": None, "S": 0.071, "V": None},
            "obs_source": "behavioral_sensor",
        },
        submitted_sensor=None,
        submitted_source=None,
        derivation={"kind": "behavioral_sensor", "missing_inputs": []},
        policy_evaluation={"action": "proceed", "sub_action": "approve"},
        enforcement={"requested": False, "applied": False},
        measurement_id="measurement-inn-1",
    )
    row["state_json"] = {"E": 0.68, "eisv_telemetry": env}
    db = _DB([row])
    with patch("src.http_routes.access._check_http_auth", return_value=True), \
         patch("src.db.get_db", return_value=db):
        response = _client().get("/v1/agents/agent-1/history")

    assert response.status_code == 200
    point = response.json()["points"][0]
    assert "telemetry_envelope" not in point
    assert point["telemetry"]["behavioral_innovation"] == {
        "E": -0.068,
        "I": None,
        "S": 0.071,
        "V": None,
    }

    legacy_row = _row()
    legacy_row["state_json"] = {
        "E": 0.61,
        "behavioral_eisv": {
            "obs_source": "behavioral_sensor",
            "confidence": 0.5,
            "innovation": {"E": -0.031, "I": None, "S": 0.022, "V": None},
        },
    }
    with patch("src.http_routes.access._check_http_auth", return_value=True), \
         patch("src.db.get_db", return_value=_DB([legacy_row])):
        legacy_resp = _client().get("/v1/agents/agent-1/history")
    assert legacy_resp.json()["points"][0]["telemetry"]["behavioral_innovation"] == {
        "E": -0.031, "I": None, "S": 0.022, "V": None,
    }


def test_history_projects_axis_readings_stated_confidence_and_composition_shifts():
    from src.behavioral_state import BehavioralEISV

    base_time = datetime(2026, 12, 25, 6, 0, tzinfo=timezone.utc)

    def _derivation(include_outcomes: bool) -> dict:
        return {
            "kind": "behavioral_sensor",
            "missing_inputs": [],
            "components": {
                "schema": "behavioral.components.v1",
                "dimensions": {
                    "E": {
                        "components": [
                            {"name": "complexity_calibration", "observed": True},
                            {"name": "outcome_success", "observed": include_outcomes},
                        ],
                    },
                    "I": {
                        "components": [
                            {"name": "calibration_accuracy", "observed": False},
                        ],
                    },
                    "S": {
                        "components": [
                            {"name": "drift_norm", "observed": True},
                        ],
                    },
                },
            },
        }

    beh = BehavioralEISV()
    beh.hold_unread = True
    stated_history = []
    rows = []

    specs = [
        ("ode_fallback", False, 0.80),
        ("behavioral", True, 0.85),
        ("behavioral", True, None),
        ("behavioral", True, 0.80),
        ("behavioral", False, 0.60),
    ]
    for idx, (primary, has_outcomes, stated) in enumerate(specs):
        ts = base_time + timedelta(minutes=idx * 5)
        beh.update(0.76 if not has_outcomes else 0.72, None, 0.18)
        snap = beh.to_dict_for_persistence()
        snap["obs_source"] = "behavioral_sensor"
        if stated is not None:
            stated_history.append({"value": stated, "at": ts.isoformat(), "source": "stated"})
        env = build_eisv_telemetry_envelope(
            metrics={
                "E": beh.E, "I": beh.I, "S": beh.S, "V": beh.V,
                "primary_eisv_source": primary,
            },
            behavioral_snapshot=snap,
            submitted_sensor=None,
            submitted_source=None,
            derivation=_derivation(has_outcomes),
            policy_evaluation={"action": "proceed", "sub_action": "approve"},
            enforcement={"requested": False, "applied": False},
            self_report={
                "confidence_reported": stated,
                "confidence_effective": stated,
                "confidence_dampened": False,
            },
            measurement_id=f"m-{idx}",
        )
        rows.append({
            "recorded_at": ts,
            "e": beh.E,
            "i": beh.I,
            "s_entropy": beh.S,
            "v": beh.V,
            "coherence": 0.50,
            "risk_score": 0.10,
            "state_json": {
                "E": beh.E,
                "behavioral_eisv": snap,
                "eisv_telemetry": env,
                "stated_confidence": {"history": [dict(x) for x in stated_history]},
            },
            "epistemic_class": "agent_report",
            "telemetry_available": True,
            "eisv_segment": 1 if primary == "ode_fallback" else 2,
            "coherence_segment": 1,
            "total": len(specs),
            "agent_report_total": len(specs),
            "substrate_total": 0,
            "telemetry_total": len(specs),
        })

    with patch("src.http_routes.access._check_http_auth", return_value=True), \
         patch("src.db.get_db", return_value=_DB(rows)):
        resp = _client().get("/v1/agents/agent-1/history")

    assert resp.status_code == 200
    pts = resp.json()["points"]
    assert len(pts) == 5

    # Point 0: ODE fallback prior, first stated confidence (no median yet).
    assert pts[0]["axis_readings"]["shown_from"] == "ode_fallback"
    assert "ode_prior" in pts[0]["inflection"]["causes"]
    assert pts[0]["stated_confidence"] == {
        "value": 0.8,
        "source": "stated",
        "reference": None,
        "deviation": None,
        "statements": 1,
    }

    # Point 1: source switch ode_fallback -> behavioral; I and V marked never_read.
    assert "source_switch" in pts[1]["inflection"]["causes"]
    assert pts[1]["inflection"]["unscored_axes"] == ["I", "V"]
    assert pts[1]["axis_readings"]["axes"]["I"]["status"] == "never_read"
    assert pts[1]["telemetry"]["behavioral_raw_observation"]["E"] == pytest.approx(0.72)
    assert pts[1]["telemetry"]["active_terms"]["E"] == [
        "complexity_calibration",
        "outcome_success",
    ]

    # Point 2: confidence omitted — must not repeat 0.85 as a stated point.
    assert pts[2]["stated_confidence"]["value"] is None
    assert pts[2]["stated_confidence"]["source"] == "not_stated"

    # Point 4: outcome_success aged out -> tagged composition_shift with dropped E term,
    # and stated confidence 0.60 compared against trailing median 0.80 (n=4).
    assert "composition_shift" in pts[4]["inflection"]["causes"]
    assert pts[4]["inflection"]["dropped_terms"] == {"E": ["outcome_success"]}
    assert pts[4]["stated_confidence"] == {
        "value": 0.6,
        "source": "stated",
        "reference": 0.8,
        "deviation": -0.2,
        "statements": 4,
    }


def test_history_does_not_misattribute_inherited_confidence_to_defaulted_first_row_or_drop_slow_persistence():
    """Regression test for Codex review P2 #1:
    1) A first returned row using gateway-default 0.5 ten seconds after an actual 0.5
       statement must NOT report source='stated'.
    2) A real statement persisted >30s after Phase-3 classification MUST still report
       source='stated'.
    """
    from src.behavioral_state import BehavioralEISV
    from src.mcp_handlers.updates.post_update_helpers import _self_report_record
    from types import SimpleNamespace

    t0 = datetime(2026, 8, 9, 18, 0, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(seconds=10)
    beh = BehavioralEISV()
    beh.hold_unread = True
    for _ in range(6):
        beh.update(0.75, None, 0.18)
    snap = beh.to_dict_for_persistence()
    snap["obs_source"] = "behavioral_sensor"

    # Case 1a: Legacy row (no confidence_statement_source, no SQL lineage) whose first
    # returned row is a gateway default 10s after an actual 0.5 statement.
    legacy_default_env = build_eisv_telemetry_envelope(
        metrics={"E": 0.75, "I": 0.50, "S": 0.18, "V": 0.00, "primary_eisv_source": "behavioral"},
        behavioral_snapshot=snap,
        submitted_sensor=None,
        submitted_source=None,
        derivation={"kind": "behavioral_sensor", "missing_inputs": []},
        policy_evaluation={"action": "proceed", "sub_action": "approve"},
        enforcement={"requested": False, "applied": False},
        self_report={
            "confidence_reported": 0.5,
            "confidence_effective": 0.5,
            "confidence_dampened": False,
        },
        measurement_id="m-legacy-default",
    )
    legacy_default_row = {
        "recorded_at": t1,
        "e": 0.75, "i": 0.50, "s_entropy": 0.18, "v": 0.00,
        "coherence": 0.50, "risk_score": 0.10,
        "state_json": {
            "E": 0.75,
            "behavioral_eisv": snap,
            "eisv_telemetry": legacy_default_env,
            "stated_confidence": {
                "history": [{"value": 0.5, "at": t0.isoformat(), "source": "stated"}],
            },
        },
        "epistemic_class": "agent_report",
        "telemetry_available": True,
        "total": 2,
        "agent_report_total": 2,
        "substrate_total": 0,
        "telemetry_total": 2,
    }
    with patch("src.http_routes.access._check_http_auth", return_value=True), \
         patch("src.db.get_db", return_value=_DB([legacy_default_row])):
        pts = _client().get("/v1/agents/agent-1/history?limit=1").json()["points"]
    assert pts[0]["stated_confidence"]["source"] == "not_stated"
    assert pts[0]["stated_confidence"]["value"] is None

    # Case 1b: Newly persisted gateway-default row carries confidence_statement_source='defaulted'.
    ctx_default = SimpleNamespace(
        arguments={"confidence": 0.5, "confidence_source": "gateway_default"},
        confidence=0.5,
        confidence_dampened=False,
        stated_confidence={"source": "defaulted"},
    )
    new_default_sr = _self_report_record(ctx_default)
    assert new_default_sr["confidence_statement_source"] == "defaulted"
    new_default_env = build_eisv_telemetry_envelope(
        metrics={"E": 0.75, "I": 0.50, "S": 0.18, "V": 0.00, "primary_eisv_source": "behavioral"},
        behavioral_snapshot=snap,
        submitted_sensor=None,
        submitted_source=None,
        derivation={"kind": "behavioral_sensor", "missing_inputs": []},
        policy_evaluation={"action": "proceed", "sub_action": "approve"},
        enforcement={"requested": False, "applied": False},
        observed_at=t0.isoformat(),
        self_report=new_default_sr,
        measurement_id="m-new-default",
    )
    new_default_row = {
        **legacy_default_row,
        "recorded_at": t0,
        "state_json": {
            **legacy_default_row["state_json"],
            "eisv_telemetry": new_default_env,
        },
    }
    with patch("src.http_routes.access._check_http_auth", return_value=True), \
         patch("src.db.get_db", return_value=_DB([new_default_row])):
        pts_new = _client().get("/v1/agents/agent-1/history?limit=1").json()["points"]
    assert pts_new[0]["stated_confidence"]["source"] == "defaulted"
    assert pts_new[0]["stated_confidence"]["value"] is None

    # Case 2: Real statement classified at t0 (Phase 4 observed_at = t0 + 0.2s) and persisted
    # 55s later (>30s) must still report source='stated' and value=0.82.
    slow_persist_at = t0 + timedelta(seconds=55)
    slow_env = build_eisv_telemetry_envelope(
        metrics={"E": 0.75, "I": 0.50, "S": 0.18, "V": 0.00, "primary_eisv_source": "behavioral"},
        behavioral_snapshot=snap,
        submitted_sensor=None,
        submitted_source=None,
        derivation={"kind": "behavioral_sensor", "missing_inputs": []},
        policy_evaluation={"action": "proceed", "sub_action": "approve"},
        enforcement={"requested": False, "applied": False},
        observed_at=(t0 + timedelta(milliseconds=200)).isoformat(),
        self_report={
            "confidence_reported": 0.82,
            "confidence_effective": 0.82,
            "confidence_dampened": False,
        },
        measurement_id="m-slow",
    )
    slow_row = {
        **legacy_default_row,
        "recorded_at": slow_persist_at,
        "total": 1,
        "state_json": {
            "E": 0.75,
            "behavioral_eisv": snap,
            "eisv_telemetry": slow_env,
            "stated_confidence": {
                "history": [{"value": 0.82, "at": t0.isoformat(), "source": "stated"}],
            },
        },
    }
    with patch("src.http_routes.access._check_http_auth", return_value=True), \
         patch("src.db.get_db", return_value=_DB([slow_row])):
        pts_slow = _client().get("/v1/agents/agent-1/history").json()["points"]
    assert pts_slow[0]["stated_confidence"]["source"] == "stated"
    assert pts_slow[0]["stated_confidence"]["value"] == pytest.approx(0.82)


@pytest.mark.asyncio
async def test_sql_decimation_keeps_inflection_on_true_predecessor_and_reports_sampled_gap():
    """Regression test for Codex review P2 #1 & #2 over live SQL (fetch_agent_history_rows):
    - For observations A -> B -> C where outcome_success disappears at B and stays absent at C,
      decimating out B (mode='all', limit=2 returning [A, C]) must NOT tag C's inflection with
      composition_shift; instead C carries sampled_interval_inflection across (A.t, B.t].
    - Slicing mode='recent', limit=1 where row 2 uses gateway-default 0.5 ten seconds after
      row 1's actual 0.5 statement must reconstruct source='not_stated', while a slow (>30s)
      persisted statement on row 3 reconstructs source='stated'.
    """
    from src.behavioral_state import BehavioralEISV

    def _mk_beh_state_json(has_outcomes: bool, stated_history: list, conf_reported: float | None):
        beh = BehavioralEISV()
        beh.hold_unread = True
        for _ in range(6):
            beh.update(0.74, None, 0.18)
        snap = beh.to_dict_for_persistence()
        snap["obs_source"] = "behavioral_sensor"
        derivation = {
            "kind": "behavioral_sensor",
            "missing_inputs": [] if has_outcomes else ["outcome_history"],
            "components": {
                "schema": "eisv.behavioral.components.v1",
                "dimensions": {
                    "E": {
                        "components": [
                            {"name": "complexity_calibration", "observed": True},
                            {"name": "outcome_success", "observed": has_outcomes},
                        ],
                    },
                    "I": {"components": [{"name": "calibration_accuracy", "observed": False}]},
                    "S": {"components": [{"name": "ethical_drift", "observed": True}]},
                },
            },
        }
        env = build_eisv_telemetry_envelope(
            metrics={"E": 0.74, "I": 0.50, "S": 0.18, "V": 0.00, "primary_eisv_source": "behavioral"},
            behavioral_snapshot=snap,
            submitted_sensor=None,
            submitted_source=None,
            derivation=derivation,
            policy_evaluation={"action": "proceed", "sub_action": "approve"},
            enforcement={"requested": False, "applied": False},
            self_report={
                "confidence_reported": conf_reported,
                "confidence_effective": conf_reported if conf_reported is not None else 0.75,
                "confidence_dampened": False,
            },
        )
        return {
            "E": 0.74,
            "behavioral_eisv": snap,
            "eisv_telemetry": env,
            "stated_confidence": {"history": [dict(x) for x in stated_history]},
        }

    t_a = datetime(2026, 8, 9, 18, 0, 0, tzinfo=timezone.utc)
    t_b = t_a + timedelta(seconds=10)
    t_c_classified = t_a + timedelta(seconds=20)
    t_c_persisted = t_c_classified + timedelta(seconds=50)  # 50s persistence lag (>30s)

    h1 = [{"value": 0.5, "at": t_a.isoformat(), "source": "stated"}]
    # B uses gateway-default 0.5 ten seconds later -> history unchanged, outcome_success drops at B.
    h2 = list(h1)
    # C states 0.9 at t_c_classified, persisted 50s later; outcome_success remains absent on C.
    h3 = h1 + [{"value": 0.9, "at": t_c_classified.isoformat(), "source": "stated"}]

    fixtures = [
        {
            "state_id": 1, "identity_id": 1, "recorded_at": t_a.isoformat(),
            "integrity": 0.50, "entropy": 0.18, "volatility": 0.00, "coherence": 0.50,
            "risk_score": 0.10, "epistemic_class": "agent_report", "synthetic": False,
            "state_json": _mk_beh_state_json(True, h1, 0.5),
        },
        {
            "state_id": 2, "identity_id": 1, "recorded_at": t_b.isoformat(),
            "integrity": 0.50, "entropy": 0.18, "volatility": 0.00, "coherence": 0.50,
            "risk_score": 0.10, "epistemic_class": "agent_report", "synthetic": False,
            "state_json": _mk_beh_state_json(False, h2, 0.5),
        },
        {
            "state_id": 3, "identity_id": 1, "recorded_at": t_c_persisted.isoformat(),
            "integrity": 0.50, "entropy": 0.18, "volatility": 0.00, "coherence": 0.50,
            "risk_score": 0.10, "epistemic_class": "agent_report", "synthetic": False,
            "state_json": _mk_beh_state_json(False, h3, 0.9),
        },
    ]

    # Note limit is clamped to >= 2 in http_agent_history. To decimate out B cleanly
    # under rn % GREATEST(1, total / limit) = 0 OR rn = 1 OR rn = total, add a 4th row D
    # so total=4, limit=2 -> step=2 -> returns rn in {1 (A), 2 (B), 4 (D)}! Wait: for A->B->C
    # with B skipped, total=5, limit=2 -> step=2 -> returns rn in {1, 2, 4, 5}, whereas
    # total=7, limit=2 -> step=3 -> returns rn in {1, 3, 6, 7} (skipping rn=2)!
    # Let's check: with 4 rows where B is at rn=2, C is at rn=3, D is at rn=4, and limit=2:
    # step = 4 // 2 = 2 -> sampled rns are 1, 2, 4 (rn=3 skipped!). Let's drop outcome_success
    # at rn=3 (skipped) and keep it absent at rn=4 (sampled)!
    t_d = t_c_persisted + timedelta(seconds=60)
    fixtures_decimated = [
        fixtures[0],  # rn=1: has_outcomes=True
        {             # rn=2: still has_outcomes=True, gateway-default 0.5 10s after rn=1
            **fixtures[1],
            "state_json": _mk_beh_state_json(True, h2, 0.5),
        },
        {             # rn=3 (SKIPPED by step=2): outcome_success drops here!
            **fixtures[2],
            "state_json": _mk_beh_state_json(False, h3, 0.9),
        },
        {             # rn=4 (SAMPLED): outcome_success already absent; no change on rn=3->4!
            "state_id": 4, "identity_id": 1, "recorded_at": t_d.isoformat(),
            "integrity": 0.50, "entropy": 0.18, "volatility": 0.00, "coherence": 0.50,
            "risk_score": 0.10, "epistemic_class": "agent_report", "synthetic": False,
            "state_json": _mk_beh_state_json(False, h3, None),
        },
    ]

    decimated = await _query_fixture_history(fixtures_decimated, mode="all", limit=2)
    pts = decimated["points"]
    assert [p["t"] for p in pts] == [
        t_a.isoformat(),
        t_b.isoformat(),
        t_d.isoformat(),
    ]
    # rn=2 (pts[1]): gateway-default 0.5 10s after rn=1 -> NOT misattributed as stated.
    assert pts[1]["stated_confidence"]["source"] == "not_stated"
    assert pts[1]["stated_confidence"]["value"] is None
    # rn=4 (pts[2]): outcome_success dropped on skipped rn=3, NOT on rn=4!
    assert "composition_shift" not in pts[2]["inflection"]["causes"]
    assert pts[2]["sampled_interval_inflection"] == {
        "after_t": t_b.isoformat(),
        "through_t": t_c_persisted.isoformat(),
        "skipped_observations": 1,
        "causes": ["composition_shift"],
        "dropped_terms": {"E": ["outcome_success"]},
    }

    # Also test mode='recent', limit=2 over [rn=2 (gateway default), rn=3 (50s slow persist)]:
    # pts_recent[0] is rn=2 (FIRST returned row, inheriting rn=1's 0.5 from 10s earlier!).
    recent_slice = await _query_fixture_history(fixtures, mode="recent", limit=2)
    r_pts = recent_slice["points"]
    assert len(r_pts) == 2
    assert r_pts[0]["t"] == t_b.isoformat()
    assert r_pts[0]["stated_confidence"]["source"] == "not_stated"
    assert r_pts[0]["stated_confidence"]["value"] is None
    assert r_pts[1]["t"] == t_c_persisted.isoformat()
    assert r_pts[1]["stated_confidence"]["source"] == "stated"
    assert r_pts[1]["stated_confidence"]["value"] == pytest.approx(0.9)

    # Instrument version change + composition excursion (drop and return across two skipped
    # rows) over raw asyncpg.Record + JSON string state_json:
    # With 7 rows and limit=2 -> step = 7 // 2 = 3 -> sampled rns are {1, 3, 6, 7}, so
    # between rn=3 and rn=6, BOTH rn=4 and rn=5 are skipped!
    # - Between rn=1 and rn=3 (rn=2 skipped): instrument_id changes v1 -> v2 while source
    #   stays behavioral/behavioral_sensor (must report instrument_change, NOT source_excursion).
    # - Between rn=3 and rn=6 (rn=4 and rn=5 skipped): outcome_success drops at rn=4 and
    #   returns at rn=5, so rn=3 and rn=5 have identical active_terms (must still report
    #   composition_excursion via pre-decimation composition_run!).
    def _with_inst(sj: dict, inst_id: str) -> dict:
        return {**sj, "eisv_instrument": {"id": inst_id}}

    seven_rows = []
    for idx, (inst_id, has_out) in enumerate([
        ("era-v1", True),   # rn=1 (sampled)
        ("era-v2", True),   # rn=2 (skipped: instrument_id switches v1 -> v2!)
        ("era-v2", True),   # rn=3 (sampled: same instrument as rn=2)
        ("era-v2", False),  # rn=4 (skipped: outcome_success drops!)
        ("era-v2", True),   # rn=5 (skipped: outcome_success returns!)
        ("era-v2", True),   # rn=6 (sampled: endpoints rn=3 and rn=5 match, excursion in gap!)
        ("era-v2", True),   # rn=7 (sampled)
    ], start=1):
        seven_rows.append({
            "state_id": idx,
            "identity_id": 1,
            "recorded_at": (t_a + timedelta(minutes=idx)).isoformat(),
            "integrity": 0.50, "entropy": 0.18, "volatility": 0.00, "coherence": 0.50,
            "risk_score": 0.10, "epistemic_class": "agent_report", "synthetic": False,
            "state_json": _with_inst(_mk_beh_state_json(has_out, h1, None), inst_id),
        })

    excursion_payload = await _query_fixture_history(seven_rows, mode="all", limit=2)
    e_pts = excursion_payload["points"]
    assert len(e_pts) == 4  # rns 1, 3, 6, 7

    # Gap before rn=3 (e_pts[1], skipping rn=2): instrument_change era-v1 -> era-v2, NOT source_excursion.
    gap_inst = e_pts[1]["sampled_interval_inflection"]
    assert gap_inst["causes"] == ["instrument_change"]
    assert gap_inst["instrument_change"] == {"from": "era-v1", "to": "era-v2"}
    assert "source_excursion" not in gap_inst["causes"]

    # Gap before rn=6 (e_pts[2], skipping rn=4 and rn=5): transient drop+return of outcome_success!
    assert "composition_shift" not in e_pts[2]["inflection"]["causes"]
    gap_comp = e_pts[2]["sampled_interval_inflection"]
    assert gap_comp["skipped_observations"] == 2
    assert gap_comp["causes"] == ["composition_excursion"]
    assert gap_comp["composition_transitions"] == 2


def test_history_decodes_non_mapping_record_rows_with_string_state_json():
    """Unit test without PostgreSQL: mimic asyncpg.Record (neither dict nor Mapping)
    carrying JSON-encoded str state_json and str unsampled_prev.
    """
    class _FakeAsyncpgRecord:
        """Minimal record supporting keys()/getitem/iter-of-keys/dict(rec), not isinstance(dict)."""
        def __init__(self, data: dict):
            self._data = dict(data)

        def keys(self):
            return self._data.keys()

        def __getitem__(self, key):
            return self._data[key]

    t0 = datetime(2026, 8, 9, 18, 0, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(seconds=10)
    raw = _row()
    raw["recorded_at"] = t1
    raw["rn"] = 2
    raw["instrument_id"] = "era-1"
    raw["source_run"] = 0
    raw["instrument_run"] = 0
    raw["composition_run"] = 0
    raw["prev_obs_source_run"] = 0
    raw["prev_obs_instrument_run"] = 0
    raw["prev_obs_composition_run"] = 0
    sj = {
        **raw["state_json"],
        "action": "guide",
        "verdict": "caution",
        "stated_confidence": {
            "history": [{"value": 0.5, "at": t0.isoformat(), "source": "stated"}],
        },
    }
    sj["eisv_telemetry"]["self_report"] = {
        "confidence_reported": 0.5,
        "confidence_effective": 0.5,
        "confidence_dampened": False,
    }
    raw["state_json"] = json.dumps(sj)
    raw["unsampled_prev"] = json.dumps({
        "recorded_at": t0.isoformat(),
        "primary_source": "behavioral",
        "measurement_source": "physical",
        "instrument_id": "era-1",
        "telemetry_available": True,
        "stated_tail": {"value": 0.5, "at": t0.isoformat(), "source": "stated"},
    })
    record = _FakeAsyncpgRecord(raw)
    assert not isinstance(record, dict)

    with patch("src.http_routes.access._check_http_auth", return_value=True), \
         patch("src.db.get_db", return_value=_DB([record])):
        resp = _client().get("/v1/agents/agent-1/history?limit=1")
    assert resp.status_code == 200
    pt = resp.json()["points"][0]
    assert pt["action"] == "guide"
    assert pt["verdict"] == "caution"
    assert pt["telemetry"]["measurement_source"] == "physical"
    # Predecessor stated_tail from unsampled_prev was read despite non-dict Record + str JSONB.
    assert pt["stated_confidence"]["source"] == "not_stated"
    assert pt["stated_confidence"]["value"] is None


@pytest.mark.asyncio
async def test_pending_restore_confidence_unrecorded_legacy_sources_and_plotted_instrument_changes():
    """Regression tests for Round-3 review findings on #3696:
    1) Pending restoration (no state_json.stated_confidence block, self_report has
       confidence_statement_source='stated' and confidence_reported=0.82) reconstructs
       the statement with statements=None rather than returning None.
    2) Un-enveloped legacy rows (telemetry_available=False) do not emit false ode_prior,
       false source_switch, or false source_excursion when followed by enveloped rows.
    3) Plotted rows where instrument_id changes AND active_terms change emit both
       instrument_change and composition_shift on point['inflection'].
    """
    from src.behavioral_state import BehavioralEISV

    t0 = datetime(2026, 8, 9, 18, 0, 0, tzinfo=timezone.utc)
    beh = BehavioralEISV()
    beh.hold_unread = True
    for _ in range(6):
        beh.update(0.75, None, 0.18)
    snap = beh.to_dict_for_persistence()
    snap["obs_source"] = "behavioral_sensor"

    def _deriv(has_out: bool) -> dict:
        return {
            "kind": "behavioral_sensor",
            "missing_inputs": [],
            "components": {
                "schema": "eisv.behavioral.components.v1",
                "dimensions": {
                    "E": {"components": [
                        {"name": "complexity_calibration", "observed": True},
                        {"name": "outcome_success", "observed": has_out},
                    ]},
                    "I": {"components": [{"name": "calibration_accuracy", "observed": False}]},
                    "S": {"components": [{"name": "ethical_drift", "observed": True}]},
                },
            },
        }

    # Row 1: Legacy row with NO eisv_telemetry and NO behavioral_eisv.
    r1_sj = {"E": 0.70}
    # Row 2: Legacy row with behavioral_eisv (inferred behavioral/behavioral_sensor) but NO eisv_telemetry.
    r2_sj = {"E": 0.73, "behavioral_eisv": snap}
    # Row 3 (skipped in mode=all, limit=2 over 4 rows): Enveloped behavioral/behavioral_sensor,
    # pending restoration (no stated_confidence block, confidence_statement_source='stated', 0.82).
    r3_env = build_eisv_telemetry_envelope(
        metrics={"E": 0.75, "I": 0.50, "S": 0.18, "V": 0.00, "primary_eisv_source": "behavioral"},
        behavioral_snapshot=snap,
        submitted_sensor=None,
        submitted_source=None,
        derivation=_deriv(True),
        policy_evaluation={"action": "proceed", "sub_action": "approve"},
        enforcement={"requested": False, "applied": False},
        self_report={
            "confidence_reported": 0.82,
            "confidence_effective": 0.82,
            "confidence_dampened": False,
            "confidence_statement_source": "stated",
        },
    )
    r3_sj = {"E": 0.75, "behavioral_eisv": snap, "eisv_telemetry": r3_env, "eisv_instrument": {"id": "era-v1"}}
    # Row 4: Plotted row where instrument changes era-v1 -> era-v2 AND outcome_success drops!
    r4_env = build_eisv_telemetry_envelope(
        metrics={"E": 0.74, "I": 0.50, "S": 0.18, "V": 0.00, "primary_eisv_source": "behavioral"},
        behavioral_snapshot=snap,
        submitted_sensor=None,
        submitted_source=None,
        derivation=_deriv(False),
        policy_evaluation={"action": "proceed", "sub_action": "approve"},
        enforcement={"requested": False, "applied": False},
    )
    r4_sj = {"E": 0.74, "behavioral_eisv": snap, "eisv_telemetry": r4_env, "eisv_instrument": {"id": "era-v2"}}

    fixtures = [
        {
            "state_id": idx,
            "identity_id": 1,
            "recorded_at": (t0 + timedelta(minutes=idx)).isoformat(),
            "integrity": 0.50, "entropy": 0.18, "volatility": 0.00, "coherence": 0.50,
            "risk_score": 0.10, "epistemic_class": "agent_report", "synthetic": False,
            "state_json": sj,
        }
        for idx, sj in enumerate([r1_sj, r2_sj, r3_sj, r4_sj], start=1)
    ]

    # 1) Full recent mode (all 4 rows plotted):
    recent = await _query_fixture_history(fixtures, mode="recent", limit=4)
    r_pts = recent["points"]
    # Bare legacy row 1 has unrecorded source -> NOT tagged ode_prior.
    assert "ode_prior" not in r_pts[0]["inflection"]["causes"]
    # Legacy row 2 (unstamped) -> enveloped row 3 (era-v1): no false source_switch AND no
    # false instrument_change from unstamped None -> era-v1; row 3 reconstructs pending-restore confidence!
    assert "source_switch" not in r_pts[2]["inflection"]["causes"]
    assert "instrument_change" not in r_pts[2]["inflection"]["causes"]
    assert r_pts[2]["stated_confidence"] == {
        "value": 0.82,
        "source": "stated",
        "reference": None,
        "deviation": None,
        "statements": None,
    }
    # Plotted row 4: reports BOTH instrument_change AND composition_shift!
    assert "instrument_change" in r_pts[3]["inflection"]["causes"]
    assert r_pts[3]["inflection"]["instrument_change"] == {"from": "era-v1", "to": "era-v2"}
    assert "composition_shift" in r_pts[3]["inflection"]["causes"]
    assert r_pts[3]["inflection"]["dropped_terms"] == {"E": ["outcome_success"]}

    # 2) Decimated mode='all', limit=2 over 7 rows where rn=3 is legacy un-enveloped and
    # skipped rows rn=4 (enveloped ode_fallback) and rn=5 (enveloped behavioral) transition
    # before plotted rn=6: must report unplotted_source_transition, NOT source_excursion!
    ode_env = build_eisv_telemetry_envelope(
        metrics={"E": 0.70, "I": 0.80, "S": 0.20, "V": -0.02, "primary_eisv_source": "ode_fallback"},
        behavioral_snapshot=None,
        submitted_sensor=None,
        submitted_source=None,
        derivation={"kind": "ode_fallback", "missing_inputs": []},
        policy_evaluation={"action": "proceed", "sub_action": "approve"},
        enforcement={"requested": False, "applied": False},
    )
    seven_mixed = [
        fixtures[0],  # rn=1 (plotted): legacy
        fixtures[1],  # rn=2 (skipped): legacy
        fixtures[1],  # rn=3 (plotted): legacy (unrecorded source & active_terms=None)
        {             # rn=4 (skipped): enveloped ode_fallback
            **fixtures[2],
            "state_id": 4,
            "recorded_at": (t0 + timedelta(minutes=4)).isoformat(),
            "state_json": {"E": 0.70, "eisv_telemetry": ode_env},
        },
        {             # rn=5 (skipped): enveloped behavioral (source transition rn=4 -> rn=5!)
            **fixtures[2],
            "state_id": 5,
            "recorded_at": (t0 + timedelta(minutes=5)).isoformat(),
        },
        {             # rn=6 (plotted): enveloped behavioral
            **fixtures[3],
            "state_id": 6,
            "recorded_at": (t0 + timedelta(minutes=6)).isoformat(),
        },
        {             # rn=7 (plotted): enveloped behavioral
            **fixtures[3],
            "state_id": 7,
            "recorded_at": (t0 + timedelta(minutes=7)).isoformat(),
        },
    ]
    dec_mixed = await _query_fixture_history(seven_mixed, mode="all", limit=2)
    dm_pts = dec_mixed["points"]
    assert len(dm_pts) == 4  # rns 1, 3, 6, 7
    gap_mixed = dm_pts[2]["sampled_interval_inflection"]
    assert "source_excursion" not in gap_mixed["causes"]
    assert "unplotted_source_transition" in gap_mixed["causes"]

    # 3) ODE-to-behavioral handoff inside sampled gap where plotted rn=3 is ode_fallback
    # carrying behavioral derivation T1, skipped rn=4 is behavioral with T1, and skipped
    # rn=5 is behavioral with T2 (outcome_success dropped): must emit
    # unplotted_composition_transition, NOT composition_excursion!
    ode_with_beh_deriv = build_eisv_telemetry_envelope(
        metrics={"E": 0.70, "I": 0.80, "S": 0.20, "V": -0.02, "primary_eisv_source": "ode_fallback"},
        behavioral_snapshot=snap,
        submitted_sensor=None,
        submitted_source=None,
        derivation=_deriv(True),
        policy_evaluation={"action": "proceed", "sub_action": "approve"},
        enforcement={"requested": False, "applied": False},
    )
    seven_handoff = [
        fixtures[0],
        fixtures[1],
        {  # rn=3 (plotted): ode_fallback primary, yet carries active_terms T1!
            **fixtures[2],
            "state_id": 3,
            "recorded_at": (t0 + timedelta(minutes=3)).isoformat(),
            "state_json": {"E": 0.70, "eisv_telemetry": ode_with_beh_deriv, "eisv_instrument": {"id": "era-v1"}},
        },
        {  # rn=4 (skipped): behavioral with T1, unstamped instrument (None between era-v1 and era-v2!)
            **fixtures[2],
            "state_id": 4,
            "recorded_at": (t0 + timedelta(minutes=4)).isoformat(),
            "state_json": {"E": 0.75, "behavioral_eisv": snap, "eisv_telemetry": r3_env},
        },
        {  # rn=5 (skipped): behavioral with T2 (outcome_success drops), still unstamped
            **fixtures[3],
            "state_id": 5,
            "recorded_at": (t0 + timedelta(minutes=5)).isoformat(),
            "state_json": {"E": 0.74, "behavioral_eisv": snap, "eisv_telemetry": r4_env},
        },
        {  # rn=6 (plotted): behavioral with T2, stamped era-v2 (v1 -> NULL -> NULL -> v2!)
            **fixtures[3],
            "state_id": 6,
            "recorded_at": (t0 + timedelta(minutes=6)).isoformat(),
            "state_json": r4_sj,
        },
        {  # rn=7 (plotted)
            **fixtures[3],
            "state_id": 7,
            "recorded_at": (t0 + timedelta(minutes=7)).isoformat(),
            "state_json": r4_sj,
        },
    ]
    dec_handoff = await _query_fixture_history(seven_handoff, mode="all", limit=2)
    dh_pts = dec_handoff["points"]
    assert len(dh_pts) == 4  # rns 1, 3, 6, 7
    gap_handoff = dh_pts[2]["sampled_interval_inflection"]
    assert "composition_excursion" not in gap_handoff["causes"]
    assert "unplotted_composition_transition" in gap_handoff["causes"]
    # And plotted rn=6 recovers era-v1 -> era-v2 across the unstamped rows!
    assert "instrument_change" in dh_pts[2]["inflection"]["causes"]
    assert dh_pts[2]["inflection"]["instrument_change"] == {
        "from": "era-v1",
        "to": "era-v2",
        "across_unrecorded": True,
    }
