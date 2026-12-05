"""Tests for the Step 0 S-axis validation harness (`eisv_s_validation_v1.py`).

Guardrails verified here:
1. `docs/proposals/active/eisv-s-validation-v1.md` and `eisv-s-prediction-v1.md`
   remain unregistered `DRAFT` specs with the §7 operator slot preserved;
2. The seven `RK1_RECONSTRUCTION_FLAGS` reproduce the `d2b3fac3d` (`RK1`)
   instrument-preservation golden bit-for-bit, and `assert_rk1_configuration`
   fails closed if any post-`RK1` switch leaks in;
3. Seeds `< 10,000` (and unscored `S`/`ΔS` output before registration) fail
   closed with exit code `2`;
4. Keyed CRN generators, `P1u` heavy-report non-clipping, and `ToolVelocitySchedule`
   sliding-window invariants hold;
5. Statistical scorers (TOST, Holm + Page's L, Bland-Altman 95% LoA + outer CIs,
   bootstrap AUC) classify passing and failing synthetic inputs accurately;
6. End-to-end `--plumbing-check` on seeds `>= 10,000` completes all `145`-step
   cloned branches, verifies `N1` clone identity and bit-identical replay,
   rejects all five mutants `M1–M5`, and emits zero `S` or `ΔS` values.
"""

from __future__ import annotations

import datetime as _dt
import json
import os
from pathlib import Path
import re
import subprocess
import sys

import pytest

import scripts.analysis.eisv_s_validation_v1 as v1
from tests import eisv_preservation_driver as driver

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_protocol_remains_unregistered_draft_with_operator_slot_preserved():
    val_doc = REPO_ROOT / "docs" / "proposals" / "active" / "eisv-s-validation-v1.md"
    pred_doc = REPO_ROOT / "docs" / "proposals" / "active" / "eisv-s-prediction-v1.md"
    reg_doc = REPO_ROOT / "docs" / "proposals" / "registered" / "eisv-s-validation-v1.md"

    assert val_doc.is_file()
    assert pred_doc.is_file()
    assert not reg_doc.exists(), "Draft protocol must not move to registered/ without operator approval"

    val_text = val_doc.read_text(encoding="utf-8")
    pred_text = pred_doc.read_text(encoding="utf-8")
    assert "**Status:** DRAFT" in val_text
    assert "**Status:** DRAFT" in pred_text
    assert "## 7. Deciding standard (operator slot)" in val_text
    assert "pending explicit operator approval" in val_text.lower() or "pending operator choice" in val_text.lower()
    assert v1.PINNED_RK1_COMMIT in pred_text
    assert "0.7000" in pred_text and "+0.1323" in pred_text


def test_rk1_flag_pins_reproduce_d2b3fac3d_preservation_golden_exactly():
    check_commit = subprocess.run(
        ["git", "cat-file", "-e", f"{v1.PINNED_RK1_COMMIT}:tests/fixtures/eisv_preservation/estimator_trajectories_v0.json"],
        cwd=REPO_ROOT,
        capture_output=True,
    )
    if check_commit.returncode != 0:
        pytest.skip(f"Pinned commit {v1.PINNED_RK1_COMMIT} not present in shallow clone")

    raw_ref = subprocess.check_output(
        ["git", "show", f"{v1.PINNED_RK1_COMMIT}:tests/fixtures/eisv_preservation/estimator_trajectories_v0.json"],
        cwd=REPO_ROOT,
        text=True,
    )
    import hashlib

    assert hashlib.sha256(raw_ref.encode("utf-8")).hexdigest() == v1.PINNED_RK1_GOLDEN_SHA256

    code = (
        "import json\n"
        "from scripts.analysis.eisv_s_validation_v1 import apply_rk1_env_in_process\n"
        "from tests import eisv_preservation_driver as d\n"
        "apply_rk1_env_in_process()\n"
        "print(json.dumps(d.comparable(d.run_all())))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=REPO_ROOT,
        env=v1.build_rk1_subprocess_env(),
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    expected = driver.comparable(json.loads(raw_ref))
    actual = json.loads(proc.stdout)
    assert driver.first_difference(expected, actual) is None


@pytest.mark.parametrize("leaked_flag", tuple(v1.RK1_RECONSTRUCTION_FLAGS.keys()))
def test_assert_rk1_configuration_fails_closed_if_post_rk1_flag_leaks(monkeypatch, leaked_flag: str):
    for k, val in v1.RK1_RECONSTRUCTION_FLAGS.items():
        monkeypatch.setenv(k, val)
    monkeypatch.setenv("UNITARES_S_SETPOINT", "1")
    monkeypatch.setenv("UNITARES_PHI_TELEMETRY_ONLY", "1")
    monkeypatch.setenv(leaked_flag, "1")
    with pytest.raises(RuntimeError, match="RK1 setup mismatch"):
        v1.assert_rk1_configuration(ablate_regime=False)


def test_registration_gate_fails_closed_on_confirmatory_or_unregistered_runs(tmp_path: Path):
    # Default confirmatory seed_start=0 without approval commit -> exit 2
    assert v1.main([]) == 2
    # Plumbing check on seed < 10,000 -> exit 2
    assert v1.main(["--plumbing-check", "--seed-start", "9999", "--seeds", "1"]) == 2
    # Non-plumbing run on seed >= 10,000 without approval -> exit 2
    assert v1.main(["--seed-start", "10000", "--seeds", "1"]) == 2
    # Valid hex SHA still fails closed while registered/eisv-s-validation-v1.md is absent
    err = v1.validate_registration_gate(
        plumbing_check=False,
        seed_start=0,
        registered_approval_commit="deadbeef1234",
        registered_doc_path=tmp_path / "missing-registered.md",
    )
    assert err is not None and "not yet registered" in err


def test_crn_keyed_draws_p1u_domain_and_velocity_schedule():
    from src.dual_log.continuity import derive_complexity
    from src.dual_log.operational import create_operational_entry

    def derived_fn(txt: str) -> float:
        return derive_complexity(create_operational_entry("exp", txt, "s"))

    # Baseline (0..29) and recovery (45..144) steps match identically across N1 and interventions
    for cond in ("P1_0.30", "P2_0.35", "P3", "P4", "P5", "N2a", "N2b", "N3", "N4_fast", "N5"):
        for step in (0, 15, 29, 45, 90, 144):
            a = v1.generate_step_input(10042, "N1", step, derived_fn)
            b = v1.generate_step_input(10042, cond, step, derived_fn)
            assert a == b, f"CRN mismatch outside intervention for {cond} at step {step}"

    # P1u on heavy reports stays strictly positive (zero clipping across 150 steps on seeds >= 10,000)
    p1u_clips = 0
    for seed in range(10100, 10110):
        for step in range(30, 45):
            inp = v1.generate_step_input(seed, "P1u", step, derived_fn)
            d_val = derived_fn(inp.text)
            assert d_val > 0.40
            assert inp.claimed < d_val, "P1u must be a genuine underclaim below derived_complexity"
            if inp.cx_clipped:
                p1u_clips += 1
    assert p1u_clips == 0

    # Fixed 6.0 calls/min lattice schedule is invariant to 5-15s vs 300-600s check-in cadence
    t0 = _dt.datetime(2026, 1, 1, 12, 0, 0)
    for step_dt in (5.3, 14.8, 61.2, 312.7, 589.4):
        sched = v1.ToolVelocitySchedule("fixed_6_per_min", t0)
        cur = t0
        for idx in range(40):
            nxt = cur + _dt.timedelta(seconds=step_dt)
            vel = sched.advance_and_measure(idx, cur, nxt)
            assert vel == pytest.approx(6.0, abs=1e-9)
            cur = nxt

    # Burst 60 calls/min schedule builds across 30..44 and returns to 0.0 >3600s after step 44
    bsched = v1.ToolVelocitySchedule("burst_60_per_min", t0)
    cur = t0
    vels = []
    for idx in range(v1.N_STEPS):
        nxt = cur + _dt.timedelta(seconds=60.0)
        vels.append(bsched.advance_and_measure(idx, cur, nxt))
        cur = nxt
    assert vels[29] == 0.0
    assert vels[44] == pytest.approx(15.0, abs=1e-6)
    assert vels[105] == 0.0


def test_statistical_scorers_on_synthetic_arrays():
    # TOST pass vs fail
    assert v1.tost_equivalent([0.001, -0.001, 0.0005, -0.0005] * 20, 0.01)["pass"] is True
    assert v1.tost_equivalent([0.015, 0.014, 0.016, 0.015] * 20, 0.01)["pass"] is False

    # Holm adjacent dose order + Page's L
    doses_inc = [
        [0.05 + 0.001 * (i % 3) for i in range(40)],
        [0.11 + 0.001 * (i % 3) for i in range(40)],
        [0.17 + 0.001 * (i % 3) for i in range(40)],
    ]
    res_holm = v1.holm_adjacent_contrasts(doses_inc)
    assert res_holm["pass"] is True
    assert res_holm["pages_L_z"] > 5.0

    doses_flat = [
        [0.10 + 0.002 * (i % 5) for i in range(40)],
        [0.10 + 0.002 * (i % 5) for i in range(40)],
        [0.17 + 0.002 * (i % 5) for i in range(40)],
    ]
    assert v1.holm_adjacent_contrasts(doses_flat)["pass"] is False

    # Bland-Altman reliability pass vs fail
    r1_tight = [0.210 + 0.001 * ((i % 5) - 2) for i in range(60)]
    r2_tight = [0.210 - 0.001 * ((i % 5) - 2) for i in range(60)]
    assert v1.bland_altman_reliability(r1_tight, r2_tight, 0.01)["pass"] is True

    r2_wide = [0.210 + (0.04 if i % 2 else -0.04) for i in range(60)]
    assert v1.bland_altman_reliability(r1_tight, r2_wide, 0.01)["pass"] is False

    # Mann-Whitney AUC
    assert v1.mann_whitney_auc([0.3, 0.4, 0.5], [0.1, 0.2, 0.25]) == pytest.approx(1.0)
    assert v1.mann_whitney_auc([0.1, 0.2], [0.1, 0.2]) == pytest.approx(0.5)


def test_plumbing_check_cli_end_to_end_rejects_all_mutants_and_prints_no_s(tmp_path: Path):
    out_json = tmp_path / "plumbing.json"
    proc = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "analysis" / "eisv_s_validation_v1.py"),
            "--plumbing-check",
            "--seed-start",
            "10000",
            "--seeds",
            "2",
            "--out",
            str(out_json),
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=240,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    assert proc.stderr.strip() == ""

    # Verify zero floating-point S or ΔS values appear in stdout or the saved JSON
    assert not re.search(r"[+-]?\d+\.\d{3,}", proc.stdout), (
        f"Plumbing output must not print S or ΔS floats:\n{proc.stdout}"
    )
    payload = json.loads(out_json.read_text(encoding="utf-8"))
    assert payload["mode"] == "plumbing_check"
    assert payload["replay_deterministic"] is True
    assert payload["mutants_all_rejected"] is True
    assert payload["mutants_rejected"] == {"M1": True, "M2": True, "M3": True, "M4": True, "M5": True}
    for arm_key in ("a", "b"):
        arm_info = payload["arms"][arm_key]
        assert arm_info["rk1_setup_verified"] is True
        assert arm_info["incomplete_streams"] == 0
        assert arm_info["non_behavioral_terminal"] == 0
        assert arm_info["degenerate_excluded_count"] == 0
        assert arm_info["n1_identity_verified"] is True
        assert "verdict" not in arm_info
        assert "criterion_1_direction_magnitude" not in arm_info
