"""Trajectory signature schema 2 and the end of schema-1 lineage gating.

Pins the decisions in docs/analysis/trajectory-identity-replay-2026-11-29.md:
the schema-2 producer reads behavioral reading histories, drift is scaled by
the agent's long-run spread (not the window's), signatures of another schema or
instrument era are never compared, schema 2 is a measurement-only shadow under
its own metadata key that never touches the anchor genesis, and schema-1
lineage between server-made signatures no longer gates.
"""

import math
import random
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.behavioral_trajectory import (
    V2_MIN_LONG_RUN_READINGS,
    V2_WINDOW,
    compute_behavioral_signature_v2,
)
from src.trajectory_identity import (
    TrajectorySignature,
    assess_lineage,
    bhattacharyya_similarity,
    caller_signature_dict,
    compute_trust_tier,
    operating_point_similarity,
    store_genesis_signature,
    update_current_signature,
)

ERA_A = {"era": "SH1", "id": "SH1:aaaa"}
ERA_B = {"era": "SH2", "id": "SH2:bbbb"}


def _long_run(sd=0.05, count=500):
    return {axis: {"count": count, "mean": 0.5, "std": sd} for axis in "EISV"}


def _v2(means, *, sd=0.05, instrument=ERA_A, updates=300, readings=1000):
    histories = {axis: [means[axis]] * V2_WINDOW for axis in means}
    return compute_behavioral_signature_v2(
        histories=histories,
        long_run=_long_run(sd),
        update_count=updates,
        instrument=instrument,
        reading_counts={axis: readings for axis in means},
    )


# --- producer ---------------------------------------------------------------


def test_producer_records_axes_on_their_own_and_lists_unknowns():
    sig = compute_behavioral_signature_v2(
        histories={"E": [0.6] * 30, "I": [0.7] * 3, "S": [0.2] * 25, "V": []},
        long_run={"E": {"count": 100, "std": 0.04}, "S": {"count": 10, "std": 0.02}},
        update_count=100,
        instrument=ERA_A,
        task_type_counts={"mixed": 9, "bugfix": 1},
    )
    axes = sig["attractor"]["axes"]
    assert set(axes) == {"E", "S"}  # I has 3 readings, V none
    assert axes["E"]["n"] == V2_WINDOW
    assert axes["E"]["long_run_sd"] == 0.04
    assert "long_run_sd" not in axes["S"]  # 10 readings < V2_MIN_LONG_RUN_READINGS
    assert sig["schema_version"] == 2
    assert sig["instrument"] == ERA_A
    # No copies of the attractor and no coherence-derived free credit.
    assert sig["beliefs"] == {}
    assert sig["recovery"] == {}
    assert sig["homeostatic"] is None
    assert "valence_tendency" not in sig["relational"]
    assert "vector" not in sig["preferences"]
    assert sig["preferences"]["task_type_distribution"]["mixed"] == 0.9
    assert sig["stability_score"] is None
    assert sig["identity_confidence"] == 0.5  # maturity alone: 100/200


def test_producer_returns_none_without_enough_readings():
    assert compute_behavioral_signature_v2(
        histories={"E": [0.5] * 4}, long_run={}, update_count=50
    ) is None


def test_producer_drops_non_finite_readings():
    sig = compute_behavioral_signature_v2(
        histories={"E": [0.5] * 5 + [float("nan"), None, "x"]},
        long_run={},
        update_count=50,
    )
    assert sig["attractor"]["axes"]["E"]["n"] == 5


def test_signature_round_trips_schema_fields():
    sig = TrajectorySignature.from_dict(_v2({"E": 0.6, "S": 0.2}))
    again = TrajectorySignature.from_dict(sig.to_dict())
    assert again.schema_version == 2
    assert again.instrument == ERA_A
    assert again.stability_score is None


def test_schema_one_dict_shape_is_unchanged():
    data = TrajectorySignature(attractor={"center": [0.5] * 4}).to_dict()
    assert "schema_version" not in data and "instrument" not in data


# --- the statistic ----------------------------------------------------------


def test_operating_point_similarity_is_shift_in_long_run_sd():
    gen = {"E": {"mean": 0.50, "long_run_sd": 0.05}}
    cur = {"E": {"mean": 0.60, "long_run_sd": 0.05}}  # a 2-sd shift
    assert operating_point_similarity(cur, gen) == pytest.approx(math.exp(-4 / 8))
    assert operating_point_similarity(gen, gen) == 1.0


def test_operating_point_similarity_falls_back_to_genesis_spread():
    gen = {"E": {"mean": 0.5, "long_run_sd": 0.1}}
    cur = {"E": {"mean": 0.6}}
    assert operating_point_similarity(cur, gen) == pytest.approx(math.exp(-1 / 8))


def test_operating_point_similarity_none_without_a_spread():
    assert operating_point_similarity({"E": {"mean": 0.5}}, {"E": {"mean": 0.6}}) is None
    assert operating_point_similarity({}, {}) is None


def test_no_drift_control_passes_where_window_variance_fails():
    """Two adjacent windows of one stationary but autocorrelated, smoothed series.

    Nothing about the agent changed, so a continuity score should be near 1.
    Scaling by the window's own variance (schema 1's method) reads ordinary
    wander as many-sigma drift; scaling by the long-run spread does not. The
    live replay found the same: adjacent windows scored a median 0.073 under
    window variance and 0.985 under the long-run spread, though 2 of the 5
    identities it could score still fell below 0.6.
    """
    rng = random.Random(7)
    series, x, ema = [], 0.0, 0.5
    for _ in range(4000):
        x = 0.98 * x + rng.gauss(0, 0.02)  # slow wander
        ema = 0.9 * ema + 0.1 * (0.5 + x)  # the estimator's smoothing
        series.append(ema)
    sd = math.sqrt(sum((v - sum(series) / len(series)) ** 2 for v in series) / len(series))

    long_run_scores, window_scores = [], []
    for start in range(1000, 3900, 97):
        a, b = series[start:start + V2_WINDOW], series[start + V2_WINDOW:start + 2 * V2_WINDOW]
        ma, mb = sum(a) / V2_WINDOW, sum(b) / V2_WINDOW
        long_run_scores.append(operating_point_similarity(
            {"E": {"mean": mb, "long_run_sd": sd}}, {"E": {"mean": ma, "long_run_sd": sd}}
        ))
        va = sum((v - ma) ** 2 for v in a) / V2_WINDOW
        vb = sum((v - mb) ** 2 for v in b) / V2_WINDOW
        window_scores.append(bhattacharyya_similarity([mb], [[vb + 1e-6]], [ma], [[va + 1e-6]]))

    long_run_median = sorted(long_run_scores)[len(long_run_scores) // 2]
    window_median = sorted(window_scores)[len(window_scores) // 2]
    assert long_run_median > 0.9
    assert window_median < 0.6


# --- comparability and gating -----------------------------------------------


def test_comparability_by_schema_and_era():
    v1 = TrajectorySignature(attractor={"center": [0.5] * 4})
    a = TrajectorySignature.from_dict(_v2({"E": 0.5}))
    b = TrajectorySignature.from_dict(_v2({"E": 0.5}, instrument=ERA_B))
    unstamped = TrajectorySignature.from_dict(_v2({"E": 0.5}, instrument=None))
    assert a.comparability(a) == (True, None)
    assert a.comparability(v1) == (False, "schema_version_differs")
    assert a.comparability(b) == (False, "instrument_era_differs")
    assert a.comparability(unstamped) == (False, "instrument_era_differs")
    assert unstamped.comparability(unstamped) == (True, None)


def test_schema_two_lineage_is_reported_but_never_gates():
    gen = TrajectorySignature.from_dict(_v2({"E": 0.5}))
    cur = TrajectorySignature.from_dict(_v2({"E": 0.9}))  # an 8-sd shift
    lineage = assess_lineage(cur, gen)
    assert lineage["similarity"] < 0.01
    assert lineage["gates"] is False


def test_schema_two_without_spread_reports_no_reading():
    gen = TrajectorySignature.from_dict(compute_behavioral_signature_v2(
        histories={"E": [0.5] * 20}, long_run={}, update_count=20, instrument=ERA_A))
    lineage = assess_lineage(gen, gen)
    assert lineage["similarity"] is None
    assert lineage["reason"] == "insufficient_long_run_history"


def test_schema_one_still_gates():
    sig = TrajectorySignature(attractor={"center": [0.5] * 4})
    assert assess_lineage(sig, sig)["gates"] is True


def test_schema_one_similarity_does_not_weight_homeostatic():
    base = {"attractor": {"center": [0.5, 0.5, 0.5, 0.5]}, "recovery": {"tau_estimate": 3.0}}
    plain = TrajectorySignature.from_dict(base)
    other = TrajectorySignature.from_dict({**base, "attractor": {"center": [0.6, 0.4, 0.5, 0.5]}})
    with_eta = TrajectorySignature.from_dict({**base, "homeostatic": {"set_point": [0.5] * 4, "recovery_tau": 3.0}})
    other_eta = TrajectorySignature.from_dict({
        **base,
        "attractor": {"center": [0.6, 0.4, 0.5, 0.5]},
        "homeostatic": {"set_point": [0.1] * 4, "recovery_tau": 90.0},
    })
    assert other.similarity(plain) == pytest.approx(other_eta.similarity(with_eta))


def test_caller_signature_is_held_to_schema_one():
    supplied = {"attractor": {"center": [0.5] * 4}, "schema_version": 2, "instrument": ERA_B, "unknown": []}
    cleaned = caller_signature_dict(supplied)
    assert "schema_version" not in cleaned and "instrument" not in cleaned
    assert TrajectorySignature.from_dict(cleaned).schema_version == 1
    assert supplied["schema_version"] == 2  # the caller's dict is not mutated


# --- trust tier ---------------------------------------------------------------


def _tier(genesis, current, prev_tier=None):
    md = {"trajectory_genesis": genesis, "trajectory_current": current}
    if prev_tier is not None:
        md["trust_tier"] = {"tier": prev_tier}
    return compute_trust_tier(md)


def test_tier_ignores_ungated_lineage_and_reports_the_reading():
    gen, cur = _v2({"E": 0.5}), _v2({"E": 0.9})
    tier = _tier(gen, cur)
    assert tier["tier"] == 2
    assert tier["lineage_similarity"] is None
    assert tier["lineage_reading"] < 0.01


def test_unknown_lineage_keeps_an_earned_tier_three_but_never_promotes():
    gen, cur = _v2({"E": 0.5}, updates=400), _v2({"E": 0.5}, updates=400)
    assert _tier(gen, cur, prev_tier=3)["tier"] == 3
    assert _tier(gen, cur, prev_tier=2)["tier"] == 2


# --- reseed ------------------------------------------------------------------


def _db_with(metadata):
    identity = MagicMock()
    identity.metadata = metadata
    db = AsyncMock()
    db.get_identity = AsyncMock(return_value=identity)
    db.update_identity_metadata = AsyncMock()
    return db


async def _passthrough_tier(agent_id, metadata, **_kw):
    return compute_trust_tier(metadata)


@pytest.mark.asyncio
async def test_same_era_low_lineage_raises_no_anomaly_or_drift_event():
    db = _db_with({"trajectory_genesis": _v2({"E": 0.5}), "trust_tier": {"tier": 2}})
    cur = TrajectorySignature.from_dict(_v2({"E": 0.9}))
    with patch("src.db.get_db", return_value=db), \
         patch("src.identity.trust_tier_routing.resolve_trust_tier", side_effect=_passthrough_tier), \
         patch("src.audit_db.append_audit_event_async", new_callable=AsyncMock) as audit, \
         patch("src.broadcaster.broadcaster_instance"):
        result = await update_current_signature("agent-1", cur)
    assert result["lineage_similarity"] < 0.01
    assert result["lineage_gates"] is False
    assert result["is_anomaly"] is False
    audit.assert_not_called()


@pytest.mark.asyncio
async def test_ungated_low_lineage_does_not_open_the_reseed_guard():
    genesis = _v2({"E": 0.5}, updates=100)
    db = _db_with({"trajectory_genesis": genesis, "trust_tier": {"tier": 1}})
    cur = TrajectorySignature.from_dict(_v2({"E": 0.9}, updates=110))
    with patch("src.db.get_db", return_value=db):
        reseeded = await store_genesis_signature("agent-1", cur)
    assert reseeded is False  # confidence 0.55 is not 1.5x 0.5, and lineage may not gate


# --- the producer wiring ------------------------------------------------------


def _ctx(arguments, behavioral):
    from types import SimpleNamespace

    monitor = SimpleNamespace(
        state=SimpleNamespace(update_count=250, E_history=[0.9] * 50, I_history=[0.9] * 50,
                              S_history=[0.9] * 50, V_history=[0.9] * 50),
        _behavioral_state=behavioral,
    )
    return SimpleNamespace(arguments=arguments, monitor=monitor, meta=None, task_type="mixed",
                           agent_uuid="agent-1-uuid", response_data={})


@pytest.mark.asyncio
async def test_enrichment_holds_a_caller_signature_to_schema_one():
    from src.mcp_handlers.updates.enrichment_helpers import _enrich_trajectory_identity_impl

    captured = {}

    async def fake_update(agent_id, sig):
        captured["sig"] = sig
        return {"error": "stop here"}

    supplied = {"attractor": {"center": [0.5] * 4}, "schema_version": 2, "instrument": ERA_B}
    with patch("src.trajectory_identity.update_current_signature", side_effect=fake_update):
        await _enrich_trajectory_identity_impl(_ctx({"trajectory_signature": supplied}, None))

    assert captured["sig"].schema_version == 1
    assert captured["sig"].instrument is None


# --- council findings, 2026-11-29 --------------------------------------------


@pytest.mark.asyncio
async def test_verify_reports_not_checked_when_nothing_is_comparable():
    from src.trajectory_identity import verify_trajectory_identity

    db = _db_with({"trajectory_genesis": _v2({"E": 0.5}), "trajectory_current": _v2({"E": 0.5})})
    caller = TrajectorySignature(attractor={"center": [0.0] * 4})  # any signature at all
    with patch("src.db.get_db", return_value=db):
        result = await verify_trajectory_identity("agent-1", caller)
    assert result["verified"] is None
    assert result["checked"] is False


@pytest.mark.asyncio
async def test_resume_treats_an_incomparable_signature_as_unverified():
    from src.mcp_handlers.identity.resolution import _soft_verify_trajectory

    with patch("src.trajectory_identity.get_trajectory_status",
               new=AsyncMock(return_value={"has_genesis": True})), \
         patch("src.trajectory_identity.verify_trajectory_identity",
               new=AsyncMock(return_value={"verified": None, "checked": False, "tiers": {}})):
        result = await _soft_verify_trajectory("agent-1", {"attractor": {"center": [0.5] * 4}}, "test")
    assert result == {"verified": False, "checked": False, "warning": "trajectory_unverified"}


def test_tier_three_is_not_retained_when_lineage_could_not_be_assessed():
    # No current signature: lineage is unknown for no recorded reason.
    md = {"trajectory_genesis": _v2({"E": 0.5}, updates=400), "trust_tier": {"tier": 3}}
    assert compute_trust_tier(md)["tier"] == 2


@pytest.mark.asyncio
async def test_enrichment_skips_the_shadow_without_an_instrument_era():
    from src.behavioral_state import BehavioralEISV
    from src.mcp_handlers.updates.enrichment_helpers import _enrich_trajectory_identity_impl

    behavioral = BehavioralEISV()
    for i in range(60):
        behavioral.update(0.6 + 0.01 * (i % 3), 0.7, 0.2)
    with patch("src.trajectory_identity.update_current_signature",
               new=AsyncMock(return_value={"error": "stop here"})), \
         patch("src.trajectory_identity.update_behavioral_shadow", new_callable=AsyncMock) as shadow, \
         patch("src.eisv_instrument.stamp", return_value=None):
        await _enrich_trajectory_identity_impl(
            _ctx({"trajectory_signature": {"attractor": {"center": [0.5] * 4}}}, behavioral))
    shadow.assert_not_called()


# --- the anchor genesis and schema-1 gating -----------------------------------


def _server_v1(center):
    return {"attractor": {"center": center}, "relational": {"agent_type": "non_embodied"},
            "observation_count": 300, "identity_confidence": 0.9}


@pytest.mark.asyncio
async def test_no_signature_rebases_the_anchor_genesis():
    genesis = _server_v1([0.5] * 4)
    db = _db_with({"trajectory_genesis": genesis, "trust_tier": {"tier": 3}})
    server_v2 = TrajectorySignature.from_dict(_v2({"E": 0.9}, instrument=ERA_B))
    with patch("src.db.get_db", return_value=db), \
         patch("src.identity.trust_tier_routing.resolve_trust_tier", side_effect=_passthrough_tier), \
         patch("src.audit_db.append_audit_event_async", new_callable=AsyncMock) as audit, \
         patch("src.broadcaster.broadcaster_instance"):
        result = await update_current_signature("agent-1", server_v2)
    saved = db.update_identity_metadata.call_args[0][1]
    assert saved["trajectory_genesis"] == genesis
    assert "trajectory_genesis_history" not in saved
    assert result["lineage_similarity"] is None
    assert result["lineage_status"] == "schema_version_differs"
    assert result["is_anomaly"] is False
    audit.assert_not_called()


@pytest.mark.asyncio
async def test_server_made_schema_one_lineage_no_longer_gates():
    db = _db_with({"trajectory_genesis": _server_v1([0.5] * 4), "trust_tier": {"tier": 2}})
    current = TrajectorySignature.from_dict(_server_v1([0.9, 0.1, 0.9, 0.1]))  # far from genesis
    with patch("src.db.get_db", return_value=db), \
         patch("src.identity.trust_tier_routing.resolve_trust_tier", side_effect=_passthrough_tier), \
         patch("src.audit_db.append_audit_event_async", new_callable=AsyncMock) as audit, \
         patch("src.broadcaster.broadcaster_instance"):
        result = await update_current_signature("agent-1", current)
    assert result["lineage_similarity"] < 0.6
    assert result["lineage_gates"] is False
    assert result["lineage_status"] == "server_schema_1_ungated"
    assert result["is_anomaly"] is False
    audit.assert_not_called()


@pytest.mark.asyncio
async def test_caller_signed_schema_one_lineage_still_gates():
    genesis = {"attractor": {"center": [0.5] * 4}, "observation_count": 300}
    db = _db_with({"trajectory_genesis": genesis, "trust_tier": {"tier": 2}})
    current = TrajectorySignature(attractor={"center": [0.9, 0.1, 0.9, 0.1]}, observation_count=300)
    with patch("src.db.get_db", return_value=db), \
         patch("src.identity.trust_tier_routing.resolve_trust_tier", side_effect=_passthrough_tier), \
         patch("src.audit_db.append_audit_event_async", new_callable=AsyncMock), \
         patch("src.broadcaster.broadcaster_instance"):
        result = await update_current_signature("agent-1", current)
    assert result["lineage_gates"] is True
    assert result["is_anomaly"] is True


@pytest.mark.asyncio
async def test_a_stale_drift_alert_clears_once_when_lineage_stops_gating():
    db = _db_with({"trajectory_genesis": _server_v1([0.5] * 4), "trust_tier": {"tier": 2},
                   "trajectory_drift_emit": {"lineage_similarity": 0.3}})
    current = TrajectorySignature.from_dict(_server_v1([0.9, 0.1, 0.9, 0.1]))
    with patch("src.db.get_db", return_value=db), \
         patch("src.identity.trust_tier_routing.resolve_trust_tier", side_effect=_passthrough_tier), \
         patch("src.audit_db.append_audit_event_async", new_callable=AsyncMock) as audit, \
         patch("src.broadcaster.broadcaster_instance"):
        await update_current_signature("agent-1", current)
    assert audit.call_args[0][0]["event_type"] == "trajectory_drift_resolved"
    assert db.update_identity_metadata.call_args[0][1]["trajectory_drift_emit"] is None


def test_server_made_ungated_lineage_leaves_tier_to_maturity():
    tier = _tier(_server_v1([0.5] * 4), _server_v1([0.9, 0.1, 0.9, 0.1]))
    assert tier["tier"] == 2
    assert tier["lineage_similarity"] is None
    assert tier["lineage_reading"] < 0.6


# --- the schema-2 shadow --------------------------------------------------------


def _shadow_call(db, signature):
    from src.trajectory_identity import update_behavioral_shadow

    async def run():
        with patch("src.db.get_db", return_value=db):
            return await update_behavioral_shadow("agent-1", TrajectorySignature.from_dict(signature))
    return run()


@pytest.mark.asyncio
async def test_shadow_writes_only_its_own_key_and_waits_for_a_full_window():
    from src.trajectory_identity import BEHAVIORAL_SHADOW_KEY

    db = _db_with({"trajectory_genesis": _server_v1([0.5] * 4), "trust_tier": {"tier": 3}})
    young = compute_behavioral_signature_v2(
        histories={"E": [0.5] * 8}, long_run=_long_run(), update_count=8, instrument=ERA_A)
    result = await _shadow_call(db, young)
    written = db.update_identity_metadata.call_args[0][1]
    assert list(written) == [BEHAVIORAL_SHADOW_KEY]  # the anchor genesis is untouched
    assert result["status"] == "genesis_pending"
    assert not written[BEHAVIORAL_SHADOW_KEY].get("genesis")
    assert result["gates"] is False


@pytest.mark.asyncio
async def test_shadow_creates_measures_and_archives_on_an_era_change():
    from src.trajectory_identity import BEHAVIORAL_SHADOW_KEY

    def stored(db):
        return db.update_identity_metadata.call_args[0][1][BEHAVIORAL_SHADOW_KEY]

    db = _db_with({})
    first = await _shadow_call(db, _v2({"E": 0.5}, readings=1000))
    assert first["status"] == "genesis_pending"  # era first seen: no readings counted in it yet
    db = _db_with({BEHAVIORAL_SHADOW_KEY: stored(db)})
    second = await _shadow_call(db, _v2({"E": 0.5}, readings=1000 + V2_WINDOW))
    assert second["status"] == "genesis_created"
    shadow = stored(db)

    db = _db_with({BEHAVIORAL_SHADOW_KEY: shadow})
    later = await _shadow_call(db, _v2({"E": 0.6}, readings=1100))  # a 2-sd move at sd 0.05
    assert later["status"] == "measured"
    assert later["similarity"] == pytest.approx(math.exp(-0.5), abs=1e-4)
    shadow = db.update_identity_metadata.call_args[0][1][BEHAVIORAL_SHADOW_KEY]

    db = _db_with({BEHAVIORAL_SHADOW_KEY: shadow})
    after = await _shadow_call(db, _v2({"E": 0.6}, instrument=ERA_B, readings=1101))
    assert after["genesis_archived"] == "instrument_era_differs"
    assert after["status"] == "genesis_pending"  # the new era needs its own full window
    archived = stored(db)
    assert archived["archive"][-1]["genesis"]["instrument"] == ERA_A

    db = _db_with({BEHAVIORAL_SHADOW_KEY: archived})
    renewed = await _shadow_call(db, _v2({"E": 0.6}, instrument=ERA_B, readings=1101 + V2_WINDOW))
    assert renewed["status"] == "genesis_created"
    assert stored(db)["genesis"]["instrument"] == ERA_B


@pytest.mark.asyncio
async def test_enrichment_feeds_the_shadow_from_behavioral_readings():
    from src.behavioral_state import BehavioralEISV
    from src.mcp_handlers.updates.enrichment_helpers import _enrich_trajectory_identity_impl

    behavioral = BehavioralEISV()
    for i in range(60):
        behavioral.update(0.6 + 0.01 * (i % 3), 0.7, 0.2)
    captured = {}

    async def fake_update(agent_id, sig):
        captured["legacy"] = sig
        return {"error": "stop here"}

    async def fake_shadow(agent_id, sig):
        captured["shadow"] = sig
        return {"similarity": None, "status": "genesis_created", "gates": False}

    ctx = _ctx({"trajectory_signature": {"attractor": {"center": [0.5] * 4}}}, behavioral)
    with patch("src.trajectory_identity.update_current_signature", side_effect=fake_update), \
         patch("src.trajectory_identity.update_behavioral_shadow", side_effect=fake_shadow), \
         patch("src.eisv_instrument.stamp", return_value={"era": "SH1", "id": "SH1:aaaa"}):
        await _enrich_trajectory_identity_impl(ctx)

    assert captured["legacy"].schema_version == 1
    shadow = captured["shadow"]
    assert shadow.schema_version == 2
    assert shadow.instrument == {"era": "SH1", "id": "SH1:aaaa"}
    axes = shadow.attractor["axes"]
    assert axes["E"]["mean"] == pytest.approx(behavioral.E, abs=0.05)
    assert axes["E"]["long_run_sd"] == pytest.approx(behavioral._baseline_E.std)
    assert axes["E"]["long_run_n"] == behavioral._baseline_E.count
    # The reading counter reaches the signature (the era boundary depends on it).
    assert axes["E"]["readings_total"] == behavioral.readings["E"] == 60


# --- second-family findings (codex), 2026-11-29 ---------------------------------


def test_a_caller_cannot_claim_the_server_marker():
    supplied = {"attractor": {"center": [0.5] * 4}, "relational": {"agent_type": "non_embodied", "valence_tendency": 0.1}}
    cleaned = caller_signature_dict(supplied)
    assert "agent_type" not in cleaned["relational"]
    assert cleaned["relational"]["valence_tendency"] == 0.1
    assert supplied["relational"]["agent_type"] == "non_embodied"  # not mutated


def test_a_pair_with_one_server_made_side_does_not_gate():
    caller = TrajectorySignature.from_dict(caller_signature_dict(
        {"attractor": {"center": [0.9, 0.1, 0.9, 0.1]}, "relational": {"agent_type": "non_embodied"}}))
    server_genesis = TrajectorySignature.from_dict(_server_v1([0.5] * 4))
    lineage = assess_lineage(caller, server_genesis)
    assert lineage["gates"] is False
    assert lineage["reason"] == "server_schema_1_ungated"


@pytest.mark.asyncio
async def test_verify_skips_ungated_tiers_and_reports_no_similarity():
    from src.trajectory_identity import verify_trajectory_identity

    db = _db_with({"trajectory_genesis": _server_v1([0.5] * 4),
                   "trajectory_current": _server_v1([0.9, 0.1, 0.9, 0.1])})
    caller = TrajectorySignature(attractor={"center": [0.9, 0.1, 0.9, 0.1]})
    with patch("src.db.get_db", return_value=db):
        result = await verify_trajectory_identity("agent-1", caller)
    assert result["checked"] is False and result["verified"] is None
    for tier in result["tiers"].values():
        assert tier["skipped"] is True
        assert "similarity" not in tier  # the middleware feeds `similarity` into identity assurance


@pytest.mark.asyncio
async def test_new_era_genesis_waits_for_readings_taken_in_that_era():
    from src.trajectory_identity import BEHAVIORAL_SHADOW_KEY

    # 19 old readings and one new one in the window: the era is first seen now.
    db = _db_with({})
    result = await _shadow_call(db, _v2({"E": 0.5}, instrument=ERA_B, readings=500))
    assert result["status"] == "genesis_pending"
    shadow = db.update_identity_metadata.call_args[0][1][BEHAVIORAL_SHADOW_KEY]
    db = _db_with({BEHAVIORAL_SHADOW_KEY: shadow})
    result = await _shadow_call(db, _v2({"E": 0.5}, instrument=ERA_B, readings=500 + V2_WINDOW - 1))
    assert result["status"] == "genesis_pending"


@pytest.mark.asyncio
async def test_an_axis_whose_counter_restarted_counts_all_its_readings():
    from src.trajectory_identity import BEHAVIORAL_SHADOW_KEY

    db = _db_with({})
    await _shadow_call(db, _v2({"E": 0.5}, readings=900))
    shadow = db.update_identity_metadata.call_args[0][1][BEHAVIORAL_SHADOW_KEY]
    db = _db_with({BEHAVIORAL_SHADOW_KEY: shadow})
    result = await _shadow_call(db, _v2({"E": 0.5}, readings=V2_WINDOW))  # counter reset, 20 new readings
    assert result["status"] == "genesis_created"


def test_a_configuration_change_within_an_era_is_not_comparable():
    a = TrajectorySignature.from_dict(_v2({"E": 0.5}, instrument={"era": "SH1", "id": "SH1:aaaa"}))
    b = TrajectorySignature.from_dict(_v2({"E": 0.5}, instrument={"era": "SH1", "id": "SH1:bbbb"}))
    assert a.comparability(b) == (False, "instrument_era_differs")


@pytest.mark.asyncio
async def test_an_axis_that_arrives_late_gets_its_own_start():
    from src.trajectory_identity import BEHAVIORAL_SHADOW_KEY

    def sig(e_reads, s_reads, with_s):
        histories = {"E": [0.5] * V2_WINDOW}
        counts = {"E": e_reads}
        long_run = {"E": {"count": 500, "std": 0.0}}  # E has no measurable spread
        if with_s:
            histories["S"] = [0.2] * V2_WINDOW
            counts["S"] = s_reads
            long_run["S"] = {"count": 500, "std": 0.05}
        return compute_behavioral_signature_v2(histories=histories, long_run=long_run, update_count=500,
                                               instrument=ERA_A, reading_counts=counts)

    db = _db_with({})
    await _shadow_call(db, sig(400, None, with_s=False))  # S has no readings yet
    db = _db_with({BEHAVIORAL_SHADOW_KEY: db.update_identity_metadata.call_args[0][1][BEHAVIORAL_SHADOW_KEY]})
    await _shadow_call(db, sig(410, 30, with_s=True))  # S appears: its start is recorded now
    db = _db_with({BEHAVIORAL_SHADOW_KEY: db.update_identity_metadata.call_args[0][1][BEHAVIORAL_SHADOW_KEY]})
    result = await _shadow_call(db, sig(440, 30 + V2_WINDOW, with_s=True))
    assert result["status"] == "genesis_created"
    genesis = db.update_identity_metadata.call_args[0][1][BEHAVIORAL_SHADOW_KEY]["genesis"]
    assert set(genesis["attractor"]["axes"]) == {"S"}


@pytest.mark.asyncio
async def test_axes_that_qualify_later_join_the_shadow_genesis():
    from src.trajectory_identity import BEHAVIORAL_SHADOW_KEY

    def sig(e_reads, s_reads):
        return compute_behavioral_signature_v2(
            histories={"E": [0.5] * V2_WINDOW, "S": [0.2] * V2_WINDOW},
            long_run=_long_run(), update_count=500, instrument=ERA_A,
            reading_counts={"E": e_reads, "S": s_reads})

    def stored(db):
        return db.update_identity_metadata.call_args[0][1][BEHAVIORAL_SHADOW_KEY]

    db = _db_with({})
    await _shadow_call(db, sig(100, 100))  # instrument first seen: both start at 100
    db = _db_with({BEHAVIORAL_SHADOW_KEY: stored(db)})
    first = await _shadow_call(db, sig(100 + V2_WINDOW, 110))  # E qualifies, S is held part of the time
    assert first["status"] == "genesis_created"
    assert set(stored(db)["genesis"]["attractor"]["axes"]) == {"E"}
    db = _db_with({BEHAVIORAL_SHADOW_KEY: stored(db)})
    later = await _shadow_call(db, sig(130, 100 + V2_WINDOW))
    assert later["genesis_axes_added"] == ["S"]
    assert set(stored(db)["genesis"]["attractor"]["axes"]) == {"E", "S"}
