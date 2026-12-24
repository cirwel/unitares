"""Unit tests for the analysis half of scripts/analysis/eisv_response_chart.py.

The worker half runs the estimator in a subprocess and is exercised by the
recorded run (docs/evaluations/eisv-response-chart/result-v0.md); these tests
pin the arithmetic that turns streams into the chart.
"""

import importlib.util
import json
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "eisv_response_chart", REPO / "scripts" / "analysis" / "eisv_response_chart.py"
)
chart = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(chart)


def _run(e_shift=0.0, i_shift=0.0, s_shift=0.0, jitter=0.0):
    rows = []
    for i in range(chart.N_STEPS):
        active = chart.INT_START <= i < chart.INT_END
        wobble = jitter * (1 if i % 2 else -1)
        rows.append({
            "i": i,
            "E": 0.9 + (e_shift if active else 0.0) + wobble,
            "I": 0.8 + (i_shift if active else 0.0),
            "S": 0.1 + (s_shift if active else 0.0),
            "V": 0.0, "risk": 0.0, "verdict": "safe", "action": "proceed",
            "obs_source": "behavioral", "divergence": 0.0,
            "read": {"E": True, "I": False, "S": True},
            "scored": {"E": True, "I": False, "S": True, "V": False},
            "beh_confidence": 1.0,
        })
    return rows


def _results(**shifted):
    results = {name: [_run() for _ in range(4)] for name in chart.CONTROLS.values()}
    for name, shift in shifted.items():
        results[name] = [_run(**shift) for _ in range(4)]
    return results


def test_predictions_name_known_profiles_and_signs():
    for name, (profile, signs) in chart.PREDICTIONS.items():
        assert profile in chart.CONTROLS
        assert name[0] == profile[0]
        assert len(signs) == 3 and set(signs) <= {-1, 0, 1}
    for control in chart.CONTROLS.values():
        assert chart.PREDICTIONS[control][1] == (0, 0, 0)


def test_summarize_reports_sign_size_and_match():
    summary = chart.summarize(_results(**{"a_overclaim_0.30": {"e_shift": -0.2, "s_shift": 0.2}}))
    entry = summary["conditions"]["a_overclaim_0.30"]
    assert entry["observed"] == {"E": -1, "I": 0, "S": 1}
    assert entry["matches_prediction"] is True
    assert abs(entry["axes"]["E"]["during_mean"] + 0.2) < 1e-9
    assert entry["axes"]["E"]["steps_to_half"] == 0
    assert entry["scored_share_last10"]["I"] == 0.0
    assert entry["window_verdicts"] == {"safe/proceed": 4 * (chart.INT_END - chart.INT_START)}


def test_change_below_threshold_is_not_movement():
    small = chart.MOVE / 2
    summary = chart.summarize(_results(**{"a_confidence_drop": {"e_shift": small}}))
    entry = summary["conditions"]["a_confidence_drop"]
    assert entry["observed"] == {"E": 0, "I": 0, "S": 0}
    assert entry["matches_prediction"] is True


def test_unpredicted_movement_is_reported_as_a_miss():
    summary = chart.summarize(_results(**{"i_outcomes_stop": {"e_shift": 0.05}}))
    entry = summary["conditions"]["i_outcomes_stop"]
    assert entry["observed"]["E"] == 1
    assert entry["matches_prediction"] is False


def test_recorded_summary_matches_the_result_headline():
    recorded = json.loads(
        (REPO / "docs" / "evaluations" / "eisv-response-chart" / "summary-v0.json").read_text()
    )
    conditions = recorded["conditions"]
    assert set(conditions) == set(chart.PREDICTIONS)
    assert recorded["pre_run_predictions"] == {"n": 26, "matched": 23}
    assert recorded["post_review_conditions"] == {"n": 4, "matched": 3}
    assert all(c["n_seeds"] == 12 for c in conditions.values())
    assert recorded["retest_identical"] is True
    assert all(set(c["window_verdicts"]) == {"safe/proceed"} for c in conditions.values())
