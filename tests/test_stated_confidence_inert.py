"""A stated confidence changes nothing in the estimator (era ``CI1``).

Runs the same check-in sequence through the real ``UNITARESMonitor`` once
without a confidence and once per stated pattern, and compares everything the
estimator produced. With ``UNITARES_STATED_CONFIDENCE_ESTIMATOR_INERT`` on (the
default) the runs must be identical; with it off, the earlier behaviour (a
stated 0.8 followed by 0.3 lowers Phi on the check-in where it moves) must
still be there, so the switch is shown to be what changed it.
"""

from __future__ import annotations

import random
from unittest.mock import patch

import pytest

import tests.eisv_preservation_driver as driver
from src.confidence import (
    STATED_CONFIDENCE_ESTIMATOR_INERT_ENV,
    STATED_CONFIDENCE_ESTIMATOR_INERT_MODE,
    confidence_statement_inert_enabled,
)

CHECKINS = 32
SHIFT_AT = 25

TEXTS = (
    "I edited the parser and ran pytest on the touched module. I updated two "
    "handlers and re-ran the focused tests.\n\nNext I will look at the cache "
    "layer because it shares the same pattern.",
    "I reworked the retry logic and checked the diff with git. I renamed the CLI "
    "flags and ran ruff and fixed two warnings.\n\nNext I will look at a "
    "migration helper because it shares the same pattern.",
)

STATED_PATTERNS = {
    "constant_0.30": lambda i: 0.30,
    "constant_0.80": lambda i: 0.80,
    "constant_0.95": lambda i: 0.95,
    "0.80_then_0.30": lambda i: 0.80 if i < SHIFT_AT else 0.30,
    "alternating": lambda i: 0.90 if i % 2 == 0 else 0.20,
}


def _estimator_outputs(monitor, result) -> dict:
    """Everything the estimator computed on this check-in, unrounded."""
    metrics = result["metrics"]
    decision = result["decision"]
    behavioral = monitor._behavioral_state
    return {
        "E": metrics["E"], "I": metrics["I"], "S": metrics["S"], "V": metrics["V"],
        "ode": dict(metrics["ode"]),
        "phi": metrics["phi"],
        "coherence": metrics["coherence"],
        "risk_score": metrics["risk_score"],
        "phi_risk_latest": metrics["phi_risk_latest"],
        "verdict": metrics["verdict"],
        "verdict_source": metrics["verdict_source"],
        "regime": metrics["regime"],
        "status": result["status"],
        "action": decision.get("action"),
        "sub_action": decision.get("sub_action"),
        "lambda1": metrics["lambda1"],
        "lambda1_skipped": metrics["lambda1_skipped"],
        "lambda1_update_skips": metrics["lambda1_update_skips"],
        "confidence": metrics["confidence"],
        "confidence_source": result["confidence_reliability"]["source"],
        "drift": list(monitor._last_drift_vector.to_list()),
        "drift_norm": monitor._last_drift_vector.norm,
        "trajectory_validation": result.get("trajectory_validation"),
        "behavioral": (
            behavioral.E, behavioral.I, behavioral.S, behavioral.V,
            behavioral.confidence, behavioral.update_count,
        ),
    }


def _run(agent_id: str, stated) -> tuple[list[dict], list[dict], object]:
    """One sequence. Returns (estimator outputs, raw results, monitor)."""
    rng = random.Random(7)
    driver._reset_process_global_state()
    driver._Clock.now = driver.START
    monitor = driver._new_monitor(agent_id)
    outputs, results = [], []
    for i in range(CHECKINS):
        driver._Clock.now = driver._Clock.now + driver._dt.timedelta(seconds=rng.uniform(30, 90))
        result = monitor.process_update(
            {"response_text": rng.choice(TEXTS), "complexity": 0.35},
            confidence=stated(i),
            task_type="mixed",
        )
        outputs.append(_estimator_outputs(monitor, result))
        results.append(result)
    return outputs, results, monitor


@pytest.fixture
def estimator():
    with driver.injected_environment():
        yield
    driver._reset_process_global_state()


def test_the_switch_defaults_on(monkeypatch):
    monkeypatch.delenv(STATED_CONFIDENCE_ESTIMATOR_INERT_ENV, raising=False)
    assert confidence_statement_inert_enabled() is True
    assert STATED_CONFIDENCE_ESTIMATOR_INERT_MODE == "stated_confidence_inert_v1"
    for off in ("0", "false", "no", "off", ""):
        monkeypatch.setenv(STATED_CONFIDENCE_ESTIMATOR_INERT_ENV, off)
        assert confidence_statement_inert_enabled() is False
    for on in ("1", "true", "yes", "on"):
        monkeypatch.setenv(STATED_CONFIDENCE_ESTIMATOR_INERT_ENV, on)
        assert confidence_statement_inert_enabled() is True


@pytest.mark.parametrize("pattern", sorted(STATED_PATTERNS))
def test_stating_a_confidence_changes_no_estimator_output(monkeypatch, estimator, pattern):
    monkeypatch.delenv(STATED_CONFIDENCE_ESTIMATOR_INERT_ENV, raising=False)
    omitted, _, _ = _run("inert-probe", lambda i: None)
    stated, _, _ = _run("inert-probe", STATED_PATTERNS[pattern])
    for i, (a, b) in enumerate(zip(omitted, stated, strict=True)):
        assert a == b, f"check-in {i + 1} differs when a confidence is stated ({pattern})"


def test_the_comparison_covers_trajectory_validation_and_calibration(monkeypatch, estimator):
    """The equality above is not vacuous for the retrospective step.

    The driver's injected clock moves `src.monitor_calibration`'s monotonic
    time, so trajectory validation runs between check-ins. A statement still
    leaves a row in the self-relative `trajectory` channel of the calibration
    record. That channel is reporting only: the strategic bins the estimator
    reads for its calibration penalty, and the aggregate tactical bins the
    drift fallback reads, get nothing from it.
    """
    from src.calibration import calibration_checker

    monkeypatch.setenv(STATED_CONFIDENCE_ESTIMATOR_INERT_ENV, "1")
    calibration_checker.tactical_bin_stats_by_channel.clear()
    omitted, _, _ = _run("inert-probe", lambda i: None)
    assert sum(o["trajectory_validation"] is not None for o in omitted) >= CHECKINS - 2
    assert not calibration_checker.tactical_bin_stats_by_channel.get("trajectory")

    stated, _, _ = _run("inert-probe", STATED_PATTERNS["0.80_then_0.30"])
    assert [o["trajectory_validation"] for o in stated] == [
        o["trajectory_validation"] for o in omitted
    ]
    channel = calibration_checker.tactical_bin_stats_by_channel.get("trajectory") or {}
    assert sum(row["count"] for row in channel.values()) > 0
    assert not any(row["count"] for row in calibration_checker.bin_stats.values())
    assert not any(row["count"] for row in calibration_checker.tactical_bin_stats.values())
    calibration_checker.tactical_bin_stats_by_channel.clear()


def test_with_the_switch_off_a_moving_statement_still_lowers_phi(monkeypatch, estimator):
    """The pre-CI1 behaviour, kept reachable: the switch is what removed it."""
    monkeypatch.setenv(STATED_CONFIDENCE_ESTIMATOR_INERT_ENV, "0")
    omitted, _, _ = _run("inert-probe", lambda i: None)
    stated, results, _ = _run("inert-probe", STATED_PATTERNS["0.80_then_0.30"])

    assert stated[SHIFT_AT]["phi"] < omitted[SHIFT_AT]["phi"] - 0.05
    assert stated[SHIFT_AT]["drift_norm"] > omitted[SHIFT_AT]["drift_norm"] + 0.1
    assert stated[SHIFT_AT]["confidence"] == 0.30
    reliability = results[SHIFT_AT]["confidence_reliability"]
    assert reliability["source"] == "external"
    assert "stated_confidence_reported" not in reliability

    monkeypatch.setenv(STATED_CONFIDENCE_ESTIMATOR_INERT_ENV, "1")
    inert, _, _ = _run("inert-probe", STATED_PATTERNS["0.80_then_0.30"])
    assert inert[SHIFT_AT]["phi"] == omitted[SHIFT_AT]["phi"]
    assert inert[SHIFT_AT]["drift_norm"] == omitted[SHIFT_AT]["drift_norm"]


def test_with_the_switch_off_a_statement_still_gates_lambda1(monkeypatch, estimator):
    """Derived confidence sits under the controller threshold in this sequence,
    so lambda1 updates are skipped; a stated 0.95 used to let them through."""
    monkeypatch.setenv(STATED_CONFIDENCE_ESTIMATOR_INERT_ENV, "0")
    off, _, _ = _run("inert-probe", lambda i: 0.95)
    monkeypatch.setenv(STATED_CONFIDENCE_ESTIMATOR_INERT_ENV, "1")
    on, _, _ = _run("inert-probe", lambda i: 0.95)
    omitted, _, _ = _run("inert-probe", lambda i: None)

    assert omitted[-1]["lambda1_update_skips"] > 0
    assert off[-1]["lambda1_update_skips"] < omitted[-1]["lambda1_update_skips"]
    assert on[-1]["lambda1_update_skips"] == omitted[-1]["lambda1_update_skips"]
    assert [row["lambda1"] for row in on] == [row["lambda1"] for row in omitted]


def test_the_statement_is_still_recorded(monkeypatch, estimator):
    """The estimator ignores it; the records of the statement keep it."""
    import src.audit_log as audit_log

    monkeypatch.delenv(STATED_CONFIDENCE_ESTIMATOR_INERT_ENV, raising=False)
    with patch.object(audit_log.audit_logger, "log_auto_attest") as attest:
        _, results, monitor = _run("inert-probe", lambda i: 0.85)
    result = results[-1]

    reliability = result["confidence_reliability"]
    assert reliability["stated_confidence_reported"] is True
    assert reliability["source"] != "external"
    assert result["metrics"]["confidence"] != 0.85

    # The prediction record_result pairs with, and the calibration fallback.
    assert monitor._prev_confidence == 0.85
    assert monitor._last_prediction_id is not None
    assert monitor._open_predictions[monitor._last_prediction_id]["confidence"] == 0.85

    # The audit row still carries the claim, and says what the estimator used.
    row = attest.call_args.kwargs
    assert row["confidence"] == 0.85
    assert row["details"]["confidence_source"] == "reported"
    assert row["details"]["estimator_confidence"] == result["metrics"]["confidence"]
    assert row["details"]["estimator_confidence_source"] == f"derived:{reliability['source']}"

    with patch.object(audit_log.audit_logger, "log_auto_attest") as attest:
        _, results, monitor = _run("inert-probe", lambda i: None)
    assert results[-1]["confidence_reliability"]["stated_confidence_reported"] is False
    assert monitor._last_prediction_id is None
    row = attest.call_args.kwargs
    assert row["details"]["confidence_source"].startswith("derived:")
    assert "estimator_confidence" not in row["details"]
    assert row["confidence"] == results[-1]["metrics"]["confidence"]


def test_a_dampened_statement_is_still_labelled_in_the_audit_row(monkeypatch, estimator):
    import src.audit_log as audit_log

    monkeypatch.delenv(STATED_CONFIDENCE_ESTIMATOR_INERT_ENV, raising=False)
    driver._reset_process_global_state()
    driver._Clock.now = driver.START
    monitor = driver._new_monitor("inert-probe")
    with patch.object(audit_log.audit_logger, "log_auto_attest") as attest:
        monitor.process_update(
            {"response_text": TEXTS[0], "complexity": 0.35, "confidence_dampened": True},
            confidence=0.55,
        )
    row = attest.call_args.kwargs
    assert row["confidence"] == 0.55
    assert row["details"]["confidence_source"] == "reported_dampened"


def test_a_relay_default_is_not_marked_as_a_statement(monkeypatch, estimator):
    """The gateway's 0.7 stands in for a caller that stated nothing."""
    import src.audit_log as audit_log

    monkeypatch.setenv(STATED_CONFIDENCE_ESTIMATOR_INERT_ENV, "1")
    driver._reset_process_global_state()
    driver._Clock.now = driver.START
    monitor = driver._new_monitor("inert-probe")
    with patch.object(audit_log.audit_logger, "log_auto_attest") as attest:
        result = monitor.process_update(
            {"response_text": TEXTS[0], "complexity": 0.35, "confidence_defaulted": True},
            confidence=0.7,
        )
    assert result["confidence_reliability"]["stated_confidence_reported"] is False
    # Like an omission everywhere a statement is recorded.
    assert monitor._prev_confidence is None
    assert monitor._last_prediction_id is None
    assert not monitor._open_predictions
    row = attest.call_args.kwargs
    assert row["confidence"] == result["metrics"]["confidence"]
    assert row["details"]["confidence_source"].startswith("derived:")
    assert "estimator_confidence" not in row["details"]


def test_the_ablation_label_says_a_statement_was_kept_out(monkeypatch, estimator):
    from src.confidence import APPLIES_TO_STATEMENT_KEPT_OUT

    def labels(result):
        ablations = result["confidence_reliability"].get("shadow_ablations") or {}
        return {a["applies_to"] for a in ablations.values() if "applies_to" in a}

    monkeypatch.setenv(STATED_CONFIDENCE_ESTIMATOR_INERT_ENV, "1")
    _, stated, _ = _run("inert-probe", lambda i: 0.85)
    _, omitted, _ = _run("inert-probe", lambda i: None)
    seen_stated = set().union(*(labels(r) for r in stated))
    seen_omitted = set().union(*(labels(r) for r in omitted))
    assert seen_omitted == {"omitted_confidence_fallback_only"}
    assert seen_stated == {APPLIES_TO_STATEMENT_KEPT_OUT}


@pytest.mark.parametrize("switch, says_it_can", [("1", False), ("0", True)])
def test_the_risk_text_follows_the_switch(monkeypatch, estimator, switch, says_it_can):
    monkeypatch.setenv(STATED_CONFIDENCE_ESTIMATOR_INERT_ENV, switch)
    _, results, _ = _run("inert-probe", lambda i: 0.85)
    text = str(results[0]["risk_attribution"])
    assert ("compares the confidence this agent reports" in text) is says_it_can
    assert ("can depend on the confidence you report" in text) is says_it_can
    assert ("whether or not this agent states a confidence" in text) is not says_it_can


@pytest.mark.parametrize("stated, says_none_reported", [(True, False), (False, True)])
def test_the_mirror_does_not_deny_a_statement_it_received(stated, says_none_reported):
    """Guards the `observed` source label. `derive_confidence` currently ends with
    `eisv_with_variance`, so the line is not reached in production today."""
    from src.confidence import STATEMENT_REPORTED_KEY
    from src.mcp_handlers.response_formatter import _format_mirror

    result = _format_mirror(
        {"confidence_reliability": {"source": "observed", STATEMENT_REPORTED_KEY: stated}},
        saved_trust_tier=None,
    )
    assert ("No confidence reported" in str(result)) is says_none_reported
