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
        # The production pool decodes jsonb; raw asyncpg uses strings.
        result = []
        for row in rows:
            decoded = dict(row)
            decoded["state_json"] = json.loads(decoded["state_json"])
            result.append(decoded)
        db = _DB(result)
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
