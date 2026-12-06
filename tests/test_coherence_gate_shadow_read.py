"""Tests for the coherence gate shadow soak reader and its positive control.

The positive control running in CI is the point: it makes "the instrument can
fire" a regression-tested property, so a silent soak can never again be read
as evidence without the control run backing it
(coherence-proprioceptive-thresholds-v0.md section 6, step 4).

A control that cannot fail is not a control, so the failure modes are tested
here as directly as the passing ones. See
`docs/operations/positive-control-validity-2026-08-23.md`.
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

import scripts.analysis.coherence_gate_shadow_read as reader
import src.coherence_gate_shadow as gate
from scripts.analysis.coherence_gate_shadow_read import (
    FETCH_QUERY,
    K_SWEEP,
    PRE_REGISTRY_ERA,
    UNMATCHED,
    UNRECORDED,
    classify_era,
    classify_settlement,
    classify_v_freshness,
    positive_control,
    reachability_report,
    render,
    render_by_sensor_class,
    render_positive_control,
    render_soak_report,
    resolve_era_window,
    summarize,
    summarize_by_era_and_sensor,
    summarize_by_sensor_class,
)
from src.behavioral_state import V_MAX, V_MIN
from src.coherence_gate_shadow import (
    K_PAUSE,
    STATISTIC_VERSION,
    deviation_required_for,
    k_reachability,
    max_attainable_magnitude,
)


def _set_tiers(monkeypatch, pause, block, floor):
    """Retarget the tiers everywhere they are read.

    ``evaluate`` and the reachability helpers read the gate module's globals at
    call time; the reader binds its own names at import. Both must move or the
    scenario is built against one k and scored against another.
    """
    for module in (gate, reader):
        monkeypatch.setattr(module, "K_PAUSE", pause, raising=False)
        monkeypatch.setattr(module, "K_BLOCK", block, raising=False)
        monkeypatch.setattr(module, "K_FLOOR", floor, raising=False)


def _row(**overrides):
    base = {
        "agent_id": "agent-a",
        "statistic_version": STATISTIC_VERSION,
        "eligible": True,
        "eligibility_reason": None,
        "scale_source": "sample_std",
        "v_deviation_magnitude": 0.8,
        "would_action": "proceed",
        "agrees": None,
        "fleet_gate_family": None,
    }
    base.update(overrides)
    return base


def test_positive_control_all_scenarios_pass():
    results = positive_control()
    failed = [r for r in results if not r["passed"]]
    assert not failed, f"positive control failed: {failed}"
    # Every candidate tier is exercised.
    fired = {r["would_action"] for r in results}
    assert {"coherence_pause", "hard_block", "hard_block_floor"} <= fired
    assert "CAN fire" in render_positive_control(results)


def test_every_control_scenario_stays_inside_v_domain():
    """The defect this control was repaired for.

    The former `floor_tier` scenario certified `hard_block_floor` from V = 1.10
    while `BehavioralEISV.update` clamps V to [-1, 1] -- a tier validated from a
    state the deployed system cannot reach.
    """
    for result in positive_control():
        assert result["in_domain"], f"{result['scenario']}: {result['reason']}"


def test_each_tier_is_reachable_in_the_floor_scale_regime():
    """Floor scale is where nearly all observed eligible rows live.

    Showing a tier fires only against an empirical sd leaves the dominant
    regime untested, which is what the six-day read's 6,343/6,510 floor-scale
    rows made load-bearing.
    """
    by_name = {r["scenario"]: r for r in positive_control()}
    for tier, expected in (
        ("pause_tier_floor_scale", "coherence_pause"),
        ("block_tier_floor_scale", "hard_block"),
        ("floor_tier_floor_scale", "hard_block_floor"),
    ):
        row = by_name[tier]
        assert row["passed"], row["reason"]
        assert row["scale_source"] == "floor"
        assert row["would_action"] == expected


def test_control_fails_when_a_tier_can_only_fire_out_of_domain(monkeypatch):
    """A k reachable only by leaving V's domain must FAIL, not pass quietly.

    The pre-repair table passed at every one of these.
    """
    _set_tiers(monkeypatch, 3.0, 4.0, 25.0)
    results = positive_control()
    failed = {r["scenario"] for r in results if not r["passed"]}
    assert "floor_tier" in failed
    assert "floor_tier_floor_scale" in failed
    assert "NOT interpretable" in render_positive_control(results)
    offending = next(r for r in results if r["scenario"] == "floor_tier")
    assert offending["in_domain"] is False
    assert "leaves V's domain" in offending["reason"]


def test_control_fails_when_k_exceeds_the_attainable_ceiling(monkeypatch):
    """Above (V_MAX - V_MIN) / floor no state can reach the tier at all."""
    ceiling = max_attainable_magnitude()
    _set_tiers(monkeypatch, 3.0, 4.0, ceiling + 5.0)
    results = positive_control()
    row = next(r for r in results if r["scenario"] == "reachable::k_floor")
    assert row["passed"] is False
    assert "exceeds the maximum attainable magnitude" in row["reason"]


def test_the_attainable_ceiling_is_actually_attained():
    """The ceiling is a tight bound, so `k <= ceiling` is the right comparison.

    A prior pinned at V_MIN with the current value at V_MAX is a legal in-domain
    state: its sample sd is zero, so the floor supplies the scale and the
    magnitude lands exactly on the claimed ceiling. If the bound were merely an
    unreachable upper limit, the boundary case would be wrong by one tier.
    """
    extreme = reader._SyntheticBehavioral(
        V_history=[V_MIN] * 60 + [V_MAX], V=V_MAX
    )
    outcome = gate.evaluate(extreme, fleet_action="proceed")
    assert outcome["scale_source"] == "floor"
    assert outcome["v_deviation_magnitude"] == max_attainable_magnitude()


def test_reachability_is_bounded_by_v_domain_over_the_floor():
    report = reachability_report()
    # V is clamped to [-1, 1] and the calibrated V floor is 0.05.
    assert report["max_attainable_magnitude"] == (V_MAX - V_MIN) / 0.05
    assert report["all_attainable"] is True
    assert k_reachability(report["max_attainable_magnitude"])["attainable"] is True
    assert k_reachability(report["max_attainable_magnitude"] + 1)["attainable"] is False


@pytest.mark.parametrize(
    "k,expected_deviation",
    [(3.0, 0.15), (4.0, 0.20), (5.0, 0.25)],
)
def test_selected_k_states_its_meaning_in_v_units(k, expected_deviation):
    """The operator's k-policy call stated these by hand; the code derives them.

    At the default V alpha, k_pause = 3.0 means
    |V_current - mean(V_recent_prior)| >= 0.15 at floor scale.
    """
    assert deviation_required_for(k) == pytest.approx(expected_deviation)


def test_render_refuses_to_let_a_pass_read_as_efficacy():
    text = render_positive_control(positive_control())
    assert "necessary, never sufficient" in text
    assert "selected for quietness will still" in text


def test_summarize_never_pools_statistic_versions():
    rows = [
        _row(v_deviation_magnitude=6.0, would_action="hard_block_floor"),
        _row(statistic_version="behavioral_v_welford_v1", v_deviation_magnitude=9.9),
    ]
    summary = summarize(rows)
    assert summary["n_rows"] == 2
    assert summary["n_v2"] == 1
    # The v1 row's magnitude must not leak into v2 statistics.
    assert summary["magnitude_percentiles"]["max"] == 6.0


def test_summarize_agreement_excludes_tristate_none():
    rows = [
        _row(agrees=True, fleet_gate_family="fleet_proceeded"),
        _row(agrees=False, fleet_gate_family="cirs_coherence_floor"),
        _row(agrees=None),
        _row(eligible=False, eligibility_reason="behavioral_baseline_immature",
             agrees=None, v_deviation_magnitude=None),
    ]
    summary = summarize(rows)
    agr = summary["agreement"]
    assert agr["n_attributable"] == 2
    assert agr["agree"] == 1
    assert agr["rate"] == 0.5
    assert agr["divergence_by_fleet_family"] == {"cirs_coherence_floor": 1}
    assert summary["ineligible_reasons"] == {"behavioral_baseline_immature": 1}


def test_summarize_k_sweep_is_monotone_and_flags_unfair_zero():
    quiet = [_row(v_deviation_magnitude=m / 10.0) for m in range(1, 21)]
    summary = summarize(quiet)
    counts = [summary["k_sweep"][k] for k in K_SWEEP]
    assert counts == sorted(counts, reverse=True)
    assert summary["fired_any_at_k_pause"] is False
    assert "UNFAIR ZERO GUARD" in render(summary)

    loud = quiet + [_row(v_deviation_magnitude=K_PAUSE + 1.0,
                         would_action="coherence_pause")]
    summary_loud = summarize(loud)
    assert summary_loud["fired_any_at_k_pause"] is True
    assert "UNFAIR ZERO GUARD" not in render(summary_loud)


def test_summarize_per_agent_segmentation():
    rows = [
        _row(agent_id="agent-a", v_deviation_magnitude=1.0),
        _row(agent_id="agent-b", v_deviation_magnitude=5.5,
             would_action="hard_block_floor"),
    ]
    per_agent = summarize(rows)["per_agent"]
    assert per_agent["agent-a"]["fired_floor"] == 0
    assert per_agent["agent-b"]["fired_floor"] == 1


def test_cli_positive_control_and_jsonl_input(tmp_path: Path):
    script = "scripts/analysis/coherence_gate_shadow_read.py"
    proc = subprocess.run(
        [sys.executable, script, "--positive-control", "--json"],
        capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stderr
    assert all(r["passed"] for r in json.loads(proc.stdout))

    export = tmp_path / "shadow.jsonl"
    export.write_text("\n".join(json.dumps(_row()) for _ in range(3)) + "\n")
    proc = subprocess.run(
        [sys.executable, script, "--input", str(export), "--json"],
        capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stderr
    report = json.loads(proc.stdout)
    # JSONL rows carry no sensor class, so they are reported as unmatched.
    assert report["sensor_class_counts"] == {"no_state_row": 3}
    assert report["by_sensor_class"]["no_state_row"]["n_eligible"] == 3


def test_summarize_by_sensor_class_never_pools_classes():
    rows = (
        [dict(_row(), sensor_class="physical", v_deviation_magnitude=2.6)] * 4
        + [dict(_row(), sensor_class="behavioral", v_deviation_magnitude=0.1)] * 6
    )
    report = summarize_by_sensor_class(rows)
    assert report["sensor_class_counts"] == {"behavioral": 6, "physical": 4}
    physical = report["by_sensor_class"]["physical"]
    behavioral = report["by_sensor_class"]["behavioral"]
    assert physical["n_eligible"] == 4 and behavioral["n_eligible"] == 6
    assert physical["magnitude_percentiles"]["max"] == 2.6
    assert behavioral["magnitude_percentiles"]["max"] == 0.1
    text = render_by_sensor_class(dict(report, eisv_era_provenance=["EISV instrument window: a .. b."]))
    assert "## sensor class: behavioral" in text and "## sensor class: physical" in text
    assert text.index("EISV instrument window") < text.index("## sensor class")


# ---------------------------------------------------------------------------
# EISV era guard: a crossing window is refused before any DB connection
# ---------------------------------------------------------------------------

# A century-long window crosses every registered instrument change, whatever
# day the suite runs on.
_CROSSING_WINDOW = ["--window-days", "36500"]


class _ConnectCalled(Exception):
    pass


def _forbid_connect(monkeypatch):
    import asyncpg

    async def _connect(*_args, **_kwargs):
        raise _ConnectCalled()

    monkeypatch.setattr(asyncpg, "connect", _connect, raising=False)


def test_soak_read_refuses_a_cross_era_window_without_connecting(monkeypatch, capsys):
    _forbid_connect(monkeypatch)
    assert reader.main(_CROSSING_WINDOW) == 2
    assert "refused:" in capsys.readouterr().err


def test_soak_read_accepts_allow_cross_era_and_proceeds_to_connect(monkeypatch):
    _forbid_connect(monkeypatch)
    with pytest.raises(_ConnectCalled):
        reader.main(_CROSSING_WINDOW + ["--allow-cross-era", "test: pooled on purpose"])


def test_render_prints_era_provenance_lines():
    summary = summarize([_row()])
    summary["eisv_era_provenance"] = ["EISV instrument window: a .. b."]
    assert "EISV instrument window: a .. b." in render(summary)


def test_fetch_query_reads_state_json_e_never_entropy_or_outcomes():
    """core.agent_state.entropy stores S, not E; outcome_events is out of scope."""
    assert "state_json->>'E'" in FETCH_QUERY
    assert "entropy" not in FETCH_QUERY.lower()
    assert "outcome_events" not in FETCH_QUERY.lower()


def test_era_and_sensor_split_never_pools_eras_or_sensors_and_calls_out_untagged():
    rows = [
        # Pre-registry v1 row: counted in n_rows, excluded from v2 metrics.
        _row(
            agent_id="legacy-v1",
            statistic_version="behavioral_v_welford_v1",
            sensor_class="behavioral",
            v_deviation_magnitude=9.5,
        ),
        # Pre-registry v2 behavioral vs physical vs untagged Pi-plugin sync (e.g. Steward).
        _row(
            agent_id="pre-beh",
            sensor_class="behavioral",
            scale_source="floor",
            v_deviation_magnitude=0.05,
        ),
        _row(
            agent_id="pre-phys",
            sensor_class="physical",
            scale_source="floor",
            v_deviation_magnitude=2.4,
        ),
        _row(
            agent_id="9a6681ec-1d16-4143-ada9-282f14483fea",
            agent_label="Steward",
            sensor_class=UNRECORDED,
            scale_source="floor",
            state_e=0.4118,
            v_deviation_magnitude=2.1,
        ),
        # Stamped SN1 row.
        _row(
            agent_id="sn1-beh",
            sensor_class="behavioral",
            scale_source="floor",
            v_deviation_magnitude=0.08,
            eisv_instrument={
                "era": "SN1",
                "id": "SN1:fa9417b331219443",
                "carried_from": "RK1:92a47c19ddf301d8",
                "updates_since_change": 60,
            },
        ),
        # Stamped SH1 behavioral firing vs SH1 physical vs SH1 cold-start untagged.
        _row(
            agent_id="sh1-beh",
            agent_label="Watcher",
            sensor_class="behavioral",
            scale_source="floor",
            v_deviation_magnitude=3.5,
            would_action="coherence_pause",
            eisv_instrument={
                "era": "SH1",
                "id": "SH1:fbc957e0556229e2",
                "carried_from": "SN1:fa9417b331219443",
                "updates_since_change": 110,
            },
            hold_unread=True,
            v_readings=110,
            v_since_reading=0,
        ),
        _row(
            agent_id="sh1-phys",
            agent_label="Lumen",
            sensor_class="physical",
            scale_source="floor",
            v_deviation_magnitude=0.48,
            eisv_instrument={
                "era": "SH1",
                "id": "SH1:fbc957e0556229e2",
                "carried_from": "SN1:fa9417b331219443",
                "updates_since_change": 80,
            },
        ),
        _row(
            agent_id="sh1-ephemeral",
            sensor_class=UNRECORDED,
            eligible=False,
            eligibility_reason="behavioral_baseline_immature",
            v_deviation_magnitude=None,
            state_e=0.725,
            eisv_instrument={
                "era": "SH1",
                "id": "SH1:fbc957e0556229e2",
                "carried_from": None,
                "updates_since_change": 1,
            },
        ),
        # Post-registry event with no matched state row must NOT leak into pre_registry or SH1.
        _row(
            agent_id="late-unmatched",
            sensor_class=UNMATCHED,
            ts="2026-12-02T14:52:12Z",
            v_deviation_magnitude=0.3,
        ),
    ]

    assert classify_era(rows[1]) == PRE_REGISTRY_ERA
    assert classify_era(rows[4]) == "SN1"
    assert classify_era(rows[5]) == "SH1"
    assert classify_era(rows[-1]) == UNMATCHED

    report = summarize_by_era_and_sensor(rows)
    assert list(report["era_counts"].keys()) == [
        PRE_REGISTRY_ERA,
        "SN1",
        "SH1",
        UNMATCHED,
    ]
    assert report["pooled_across_eras"] is True
    assert report["n_rows"] == 9
    assert report["n_v2"] == 8
    assert report["n_pre_v2_excluded"] == 1

    pre = report["by_era"][PRE_REGISTRY_ERA]
    assert pre["n_rows"] == 4
    assert pre["n_v2"] == 3
    assert pre["n_pre_v2_excluded"] == 1
    assert pre["by_sensor_class"]["behavioral"]["magnitude_percentiles"]["max"] == 0.05
    assert pre["by_sensor_class"]["physical"]["magnitude_percentiles"]["max"] == 2.4
    assert pre["unrecorded_agents"][0]["label"] == "Steward"
    assert pre["unrecorded_agents"][0]["state_e_p50"] == pytest.approx(0.4118)
    assert pre["unrecorded_agents"][0]["n_eligible"] == 1

    sh1 = report["by_era"]["SH1"]
    assert sh1["instrument_id_counts"] == {"SH1:fbc957e0556229e2": 3}
    sh1_beh = sh1["by_sensor_class"]["behavioral"]
    sh1_phys = sh1["by_sensor_class"]["physical"]
    sh1_unrec = sh1["by_sensor_class"][UNRECORDED]
    assert sh1_beh["would_actions"] == {"coherence_pause": 1}
    assert sh1_beh["floor_scale_share"] == 1.0
    assert sh1_beh["magnitude_summary"] == {
        "n": 1,
        "p50": 3.5,
        "mean": 3.5,
        "p90": 3.5,
        "p99": 3.5,
        "max": 3.5,
    }
    assert sh1_phys["would_actions"] == {"proceed": 1}
    assert sh1_phys["magnitude_percentiles"]["max"] == 0.48
    assert sh1_unrec["n_eligible"] == 0
    assert sh1_unrec["ineligible_reasons"] == {"behavioral_baseline_immature": 1}

    rendered = render_soak_report(report)
    assert "=== era: pre_registry ===" in rendered
    assert "=== era: SH1 ===" in rendered
    assert "UNTAGGED (sensor_eisv_source absent) CALLOUT" in rendered
    assert "(Steward)" in rendered
    assert "POLICY & SEQUENCING GUARD" in rendered


def test_sh1_settlement_and_held_axis_v_freshness_splits():
    rows = [
        # Unsettled carried monitor (< 50 updates since SH1 cutover).
        _row(
            agent_id="carried-resident",
            sensor_class="physical",
            v_deviation_magnitude=0.20,
            eisv_instrument={
                "era": "SH1",
                "id": "SH1:fbc957e0556229e2",
                "carried_from": "SN1:fa9417b331219443",
                "updates_since_change": 12,
            },
        ),
        # Settled carried monitor (>= 50 updates), V never read in SH1 (held-axis echo).
        _row(
            agent_id="held-sentinel",
            sensor_class="behavioral",
            v_deviation_magnitude=1.206,
            eisv_instrument={
                "era": "SH1",
                "id": "SH1:fbc957e0556229e2",
                "carried_from": "SN1:fa9417b331219443",
                "updates_since_change": 75,
            },
            hold_unread=True,
            v_readings=0,
            v_since_reading=75,
        ),
        # Settled fresh monitor (carried_from=None is settled from first check-in), V stepped.
        _row(
            agent_id="fresh-worker",
            sensor_class="behavioral",
            v_deviation_magnitude=0.45,
            eisv_instrument={
                "era": "SH1",
                "id": "SH1:fbc957e0556229e2",
                "carried_from": None,
                "updates_since_change": 35,
            },
            hold_unread=True,
            v_readings=32,
            v_since_reading=0,
        ),
        # Held stale (>= 10 check-ins since last V reading).
        _row(
            agent_id="stale-watcher",
            sensor_class="behavioral",
            v_deviation_magnitude=2.10,
            eisv_instrument={
                "era": "SH1",
                "id": "SH1:fbc957e0556229e2",
                "carried_from": "SN1:fa9417b331219443",
                "updates_since_change": 200,
            },
            hold_unread=True,
            v_readings=50,
            v_since_reading=18,
        ),
    ]

    assert classify_settlement(rows[0]) == ("unsettled", "unsettled_carried")
    assert classify_settlement(rows[1]) == ("settled", "settled_carried")
    assert classify_settlement(rows[2]) == ("settled", "settled_fresh")

    assert classify_v_freshness(rows[1]) == "v_never_read_in_era"
    assert classify_v_freshness(rows[2]) == "v_stepped_this_checkin"
    assert classify_v_freshness(rows[3]) == "v_held_stale_ge10"

    sh1 = summarize_by_era_and_sensor(rows)["by_era"]["SH1"]
    assert sh1["settlement_counts"] == {"settled": 3, "unsettled": 1}
    assert sh1["settlement_detail_counts"] == {
        "settled_carried": 2,
        "settled_fresh": 1,
        "unsettled_carried": 1,
    }
    assert (
        sh1["by_settlement"]["unsettled"]["by_sensor_class"]["physical"]["n_eligible"]
        == 1
    )
    assert (
        sh1["by_settlement"]["settled"]["by_sensor_class"]["behavioral"]["n_eligible"]
        == 3
    )

    freshness = sh1["behavioral_v_freshness"]
    assert list(freshness.keys()) == [
        "v_stepped_this_checkin",
        "v_held_stale_ge10",
        "v_never_read_in_era",
    ]
    assert sh1["behavioral_v_freshness_counts"] == {
        "v_stepped_this_checkin": 1,
        "v_held_recent_lt10": 0,
        "v_held_stale_ge10": 1,
        "v_never_read_in_era": 1,
        "v_freshness_ambiguous": 0,
    }
    assert freshness["v_stepped_this_checkin"]["magnitude_percentiles"]["p50"] == 0.45
    assert freshness["v_never_read_in_era"]["magnitude_percentiles"]["p50"] == 1.206


def test_rk1_subwindows_split_rr1_and_td1_by_hash_and_time():
    rows = [
        _row(
            agent_id="rk1-a",
            sensor_class="behavioral",
            ts="2026-10-18T12:00:00Z",
            v_deviation_magnitude=0.10,
            eisv_instrument={"era": "RK1", "id": "RK1:a2579740d3bea62a"},
        ),
        _row(
            agent_id="rr1-a",
            sensor_class="behavioral",
            ts="2026-10-28T12:00:00Z",
            v_deviation_magnitude=0.20,
            eisv_instrument={"era": "RK1", "id": "RK1:92a47c19ddf301d8"},
        ),
        _row(
            agent_id="td1-a",
            sensor_class="behavioral",
            ts="2026-11-04T12:00:00Z",
            v_deviation_magnitude=0.35,
            eisv_instrument={"era": "RK1", "id": "RK1:92a47c19ddf301d8"},
        ),
    ]
    rk1 = summarize_by_era_and_sensor(rows)["by_era"]["RK1"]
    assert list(rk1["rk1_subwindows"].keys()) == [
        "RK1_pre_RR1",
        "RR1_pre_TD1",
        "TD1",
    ]
    assert (
        rk1["rk1_subwindows"]["TD1"]["by_sensor_class"]["behavioral"][
            "magnitude_percentiles"
        ]["max"]
        == 0.35
    )


def test_single_era_flag_resolves_without_cross_era_slack_bleed(monkeypatch):
    """--era SN1 and --era SH1 must pass the pre-connect era guard without --allow-cross-era."""
    _forbid_connect(monkeypatch)
    for era_id in ("RK1", "SN1", "SH1"):
        win = resolve_era_window(era_id)
        assert win.end > win.start
        with pytest.raises(_ConnectCalled):
            reader.main(["--era", era_id, "--until", "2026-12-05T00:00:00Z"])

    # --era and --since are mutually exclusive.
    assert reader.main(["--era", "SH1", "--since", "2026-11-20T00:00:00Z"]) == 2


def test_cli_jsonl_with_positive_control_and_output_file(tmp_path: Path):
    export = tmp_path / "mixed.jsonl"
    out_json = tmp_path / "receipt.json"
    rows = [
        _row(
            agent_id="beh-1",
            sensor_class="behavioral",
            v_deviation_magnitude=0.6,
            eisv_instrument={"era": "SH1", "id": "SH1:fbc957e0556229e2"},
        ),
        _row(
            agent_id="phys-1",
            sensor_class="physical",
            v_deviation_magnitude=0.4,
            eisv_instrument={"era": "SH1", "id": "SH1:fbc957e0556229e2"},
        ),
    ]
    export.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    proc = subprocess.run(
        [
            sys.executable,
            "scripts/analysis/coherence_gate_shadow_read.py",
            "--input",
            str(export),
            "--with-positive-control",
            "--output",
            str(out_json),
            "--json",
        ],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    written = json.loads(out_json.read_text(encoding="utf-8"))
    assert written["era_counts"] == {"SH1": 2}
    assert written["by_era"]["SH1"]["sensor_class_counts"] == {
        "behavioral": 1,
        "physical": 1,
    }
    assert all(r["passed"] for r in written["positive_control"])
    assert written["reachability"]["all_attainable"] is True


def test_render_tolerates_compact_summary_without_per_agent():
    empty_compact = summarize([], include_per_agent=False)
    assert "per_agent" not in empty_compact
    rendered_empty = render(empty_compact)
    assert "(agents: 0)" in rendered_empty
    assert "per-agent (eligible): omitted in compact summary" in rendered_empty

    populated_compact = summarize(
        [_row(agent_id="a1"), _row(agent_id="a2")], include_per_agent=False
    )
    rendered_pop = render(populated_compact)
    assert "(agents: 2)" in rendered_pop
    assert "per-agent (eligible): omitted in compact summary" in rendered_pop

    sensor_compact = summarize_by_sensor_class(
        [_row(sensor_class="behavioral")], include_per_agent=False
    )
    assert "omitted in compact summary" in render_by_sensor_class(sensor_compact)


def test_v_freshness_isolates_each_correlation_guard_independently():
    """Each +/-10s correlation guard must reject an ambiguous match on its own."""
    # Baseline: strictly bracketed in [e.ts, next_event_ts), unique in bracket,
    # updates stepped +1 (109 -> 110), and behavioral_eisv.V matches current_v.
    good_rec = {
        "agent_id": "a1",
        "payload": {
            "statistic_version": STATISTIC_VERSION,
            "eligible": True,
            "v_deviation_magnitude": 0.6,
            "current_v": 0.054371,
        },
        "matched_state": True,
        "sensor_class": "behavioral",
        "hold_unread_raw": "true",
        "v_readings_raw": "110",
        "v_since_raw": "0",
        "state_beh_v_raw": "0.0544",
        "strictly_bracketed": True,
        "bracketed_state_count": 1,
        "cur_updates_raw": 110,
        "prev_updates_raw": 109,
    }
    good_row = reader._row_from_record(good_rec)
    assert "v_freshness_ambiguous" not in good_row
    assert classify_v_freshness(good_row) == "v_stepped_this_checkin"

    # First persisted check-in of a fresh monitor (prev_updates_raw=None, cur_updates_raw=1) is valid.
    first_checkin_rec = dict(good_rec, cur_updates_raw=1, prev_updates_raw=None, v_readings_raw="1")
    assert classify_v_freshness(reader._row_from_record(first_checkin_rec)) == "v_stepped_this_checkin"

    # Guard 1 ONLY: matched state row fell outside [e.ts, next_event_ts) or at/before
    # prev_event_ts (e.g., check-in A's state write failed and check-in B at t_A + 5s
    # persisted at sr.recorded_at >= next_event_ts with held V).
    outside_bracket_rec = dict(good_rec, strictly_bracketed=False)
    assert classify_v_freshness(reader._row_from_record(outside_bracket_rec)) == "v_freshness_ambiguous"

    # Guard 2 ONLY: bracketed_state_count != 1 (0 when A's state write failed; 2 when
    # an extra state row landed inside [e.ts, next_event_ts)).
    zero_bracket_rec = dict(good_rec, bracketed_state_count=0)
    assert classify_v_freshness(reader._row_from_record(zero_bracket_rec)) == "v_freshness_ambiguous"
    two_bracket_rec = dict(good_rec, bracketed_state_count=2)
    assert classify_v_freshness(reader._row_from_record(two_bracket_rec)) == "v_freshness_ambiguous"

    # Guard 3 ONLY: updates_contiguous is False (check-in A failed state write AND
    # intervening check-in B held V without emitting a shadow event, so updates jumped
    # 108 -> 110; or first persisted row already had cur_updates_raw=2).
    skipped_update_rec = dict(good_rec, v_since_raw="1", prev_updates_raw=108)
    assert classify_v_freshness(reader._row_from_record(skipped_update_rec)) == "v_freshness_ambiguous"
    skipped_first_rec = dict(good_rec, cur_updates_raw=2, prev_updates_raw=None)
    assert classify_v_freshness(reader._row_from_record(skipped_first_rec)) == "v_freshness_ambiguous"

    # Guard 4 ONLY: behavioral_eisv.V disagrees with payload.current_v (or is missing).
    mismatch_rec = dict(good_rec, state_beh_v_raw="-0.1200")
    assert classify_v_freshness(reader._row_from_record(mismatch_rec)) == "v_freshness_ambiguous"
    missing_v_rec = dict(good_rec, state_beh_v_raw=None)
    assert classify_v_freshness(reader._row_from_record(missing_v_rec)) == "v_freshness_ambiguous"

    # Direct classify_v_freshness checks on plain row dicts (without _row_from_record).
    base_plain = {
        "hold_unread": True,
        "v_readings": 110,
        "v_since_reading": 0,
        "current_v": 0.054371,
        "state_beh_v": 0.0544,
        "strictly_bracketed": True,
        "bracketed_state_count": 1,
        "updates_contiguous": True,
    }
    assert classify_v_freshness(base_plain) == "v_stepped_this_checkin"
    assert classify_v_freshness(dict(base_plain, strictly_bracketed=False)) == "v_freshness_ambiguous"
    assert classify_v_freshness(dict(base_plain, bracketed_state_count=2)) == "v_freshness_ambiguous"
    assert classify_v_freshness(dict(base_plain, updates_contiguous=False)) == "v_freshness_ambiguous"
    assert classify_v_freshness(dict(base_plain, state_beh_v=-0.12)) == "v_freshness_ambiguous"


def test_committed_2026_12_05_soak_receipt_reconciles():
    import re

    repo_root = Path(__file__).resolve().parents[1]
    eval_dir = repo_root / "docs" / "evaluations" / "coherence-gate-shadow-2026-12-05"
    receipt = json.loads((eval_dir / "results.json").read_text(encoding="utf-8"))
    report_md = (eval_dir / "result.md").read_text(encoding="utf-8")

    assert re.fullmatch(r"[0-9a-f]{64}", receipt["script_sha256"])
    assert f"sha256 = {receipt['script_sha256']}" in report_md
    sh1_fresh_counts = receipt["by_era"]["SH1"]["behavioral_v_freshness_counts"]
    sh1_beh_total = receipt["by_era"]["SH1"]["sensor_class_counts"]["behavioral"]
    assert sum(sh1_fresh_counts.values()) == sh1_beh_total
    assert (
        f"`v_freshness_ambiguous` (`{sh1_fresh_counts['v_freshness_ambiguous']} / {sh1_beh_total:,}`"
        in report_md
    )
    assert receipt["n_rows"] == sum(receipt["era_counts"].values())
    assert receipt["n_rows"] == sum(receipt["sensor_class_counts"].values())
    assert receipt["n_v2"] + receipt["n_pre_v2_excluded"] == receipt["n_rows"]
    assert set(receipt["era_counts"].keys()) >= {"pre_registry", "RK1", "SN1", "SH1"}
    assert all(r["passed"] for r in receipt["positive_control"])

    for era, era_data in receipt["by_era"].items():
        assert era_data["n_rows"] == receipt["era_counts"][era]
        assert era_data["n_rows"] == sum(era_data["sensor_class_counts"].values())
        for _cls, summary in era_data["by_sensor_class"].items():
            assert summary["n_eligible"] == sum(summary["scale_sources"].values())
            assert summary["n_eligible"] == sum(summary["would_actions"].values())
            assert summary["magnitude_summary"]["n"] == summary["n_eligible"]
            sweep_counts = [summary["k_sweep"][str(k)] for k in K_SWEEP]
            assert sweep_counts == sorted(sweep_counts, reverse=True)

    # Reconcile Table 1A in result.md directly against results.json so prose and
    # receipt counts cannot drift.
    expected_slices = [
        ("pre_registry", "behavioral", receipt["by_era"]["pre_registry"]["by_sensor_class"]["behavioral"]),
        ("pre_registry", "physical", receipt["by_era"]["pre_registry"]["by_sensor_class"]["physical"]),
        ("pre_registry", "unrecorded", receipt["by_era"]["pre_registry"]["by_sensor_class"]["unrecorded"]),
        ("RK1", "behavioral", receipt["by_era"]["RK1"]["by_sensor_class"]["behavioral"]),
        ("RK1", "physical", receipt["by_era"]["RK1"]["by_sensor_class"]["physical"]),
        ("RK1", "unrecorded", receipt["by_era"]["RK1"]["by_sensor_class"]["unrecorded"]),
        ("SN1", "behavioral", receipt["by_era"]["SN1"]["by_sensor_class"]["behavioral"]),
        ("SN1", "physical", receipt["by_era"]["SN1"]["by_sensor_class"]["physical"]),
        ("SN1", "unrecorded", receipt["by_era"]["SN1"]["by_sensor_class"]["unrecorded"]),
        ("SH1 (all stamped)", "behavioral", receipt["by_era"]["SH1"]["by_sensor_class"]["behavioral"]),
        ("SH1 (V stepped only)", "behavioral", receipt["by_era"]["SH1"]["behavioral_v_freshness"]["v_stepped_this_checkin"]),
        ("SH1 (all stamped)", "physical", receipt["by_era"]["SH1"]["by_sensor_class"]["physical"]),
        ("SH1 (all stamped)", "unrecorded", receipt["by_era"]["SH1"]["by_sensor_class"]["unrecorded"]),
        ("no_state_row", "no_state_row", receipt["by_era"]["no_state_row"]["by_sensor_class"]["no_state_row"]),
    ]
    table_lines = [
        line
        for line in report_md.split("### Table 1A")[1].split("### Table 1B")[0].splitlines()
        if line.startswith("| ") and not line.startswith("| Era |") and not line.startswith("|---")
    ]
    assert len(table_lines) == len(expected_slices)
    for line, (_era_label, _cls_label, expected) in zip(table_lines, expected_slices):
        cells = [re.sub(r"[*`]", "", c).strip() for c in line.strip("|").split("|")]
        v2_nums = [int(x.replace(",", "")) for x in re.findall(r"[\d,]+", cells[2])]
        elig_nums = [int(x.replace(",", "")) for x in re.findall(r"[\d,]+", cells[3])]
        assert v2_nums == [expected["n_v2"], expected["n_agents_v2"]]
        assert elig_nums == [expected["n_eligible"], expected["n_agents_eligible"]]
        imm_match = re.search(r"immature:\s*([\d,]+)", cells[4])
        short_match = re.search(r"short_hist:\s*([\d,]+)", cells[4])
        assert (int(imm_match.group(1).replace(",", "")) if imm_match else 0) == expected[
            "ineligible_reasons"
        ].get("behavioral_baseline_immature", 0)
        assert (int(short_match.group(1).replace(",", "")) if short_match else 0) == expected[
            "ineligible_reasons"
        ].get("insufficient_recent_history", 0)
