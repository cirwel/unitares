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
    import hashlib

    # 1. Static env-flag inventory check on all S-estimator modules (runs in shallow CI too)
    discovered_flags: set[str] = set()
    for rel in v1.S_PATH_SOURCE_FILES:
        txt = (REPO_ROOT / rel).read_text(encoding="utf-8")
        discovered_flags.update(re.findall(r"\b(?:UNITARES|GOVERNANCE)_[A-Z0-9_]+\b", txt))
    assert discovered_flags == set(v1.S_PATH_ALLOWED_ENV_FLAGS), (
        f"Unpinned env flag change in S-estimator path: "
        f"extra={sorted(discovered_flags - set(v1.S_PATH_ALLOWED_ENV_FLAGS))}, "
        f"missing={sorted(set(v1.S_PATH_ALLOWED_ENV_FLAGS) - discovered_flags)}"
    )

    # 2. Unconditional trajectory execution + SHA-256 parity against d2b3fac3d comparable golden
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
    actual = json.loads(proc.stdout)
    canonical = json.dumps(actual, sort_keys=True, separators=(",", ":"))
    assert hashlib.sha256(canonical.encode("utf-8")).hexdigest() == v1.PINNED_RK1_COMPARABLE_SHA256

    # 3. When full git history is present locally, also verify raw blob digest + first_difference
    check_commit = subprocess.run(
        ["git", "cat-file", "-e", f"{v1.PINNED_RK1_COMMIT}:tests/fixtures/eisv_preservation/estimator_trajectories_v0.json"],
        cwd=REPO_ROOT,
        capture_output=True,
    )
    if check_commit.returncode == 0:
        raw_ref = subprocess.check_output(
            ["git", "show", f"{v1.PINNED_RK1_COMMIT}:tests/fixtures/eisv_preservation/estimator_trajectories_v0.json"],
            cwd=REPO_ROOT,
            text=True,
        )
        assert hashlib.sha256(raw_ref.encode("utf-8")).hexdigest() == v1.PINNED_RK1_GOLDEN_SHA256
        expected = driver.comparable(json.loads(raw_ref))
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

    head_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=REPO_ROOT, text=True).strip()

    # Direct --worker invocation with unregistered confirmatory spec OR caller-injected registered_doc_path
    # (e.g. pointing at README.md + HEAD) MUST fail closed (exit 2)
    worker_spec = tmp_path / "bypass_spec.json"
    worker_out = tmp_path / "bypass_out.json"
    for bad_spec in (
        {"plumbing_only": False, "seed_start": 0, "seeds": 2, "delta": 0.01},
        {
            "plumbing_only": False,
            "seed_start": 0,
            "seeds": 200,
            "delta": 0.01,
            "registered_approval_commit": head_sha,
            "registered_doc_path": str(REPO_ROOT / "README.md"),
        },
    ):
        worker_spec.write_text(json.dumps(bad_spec), encoding="utf-8")
        assert v1.main(["--worker", str(worker_spec), str(worker_out)]) == 2
        assert not worker_out.exists()

    # Pointing validate_registration_gate at README.md + HEAD is refused by canonical path check
    err_readme = v1.validate_registration_gate(
        plumbing_check=False,
        seed_start=0,
        seeds=200,
        delta=0.01,
        registered_approval_commit=head_sha,
        registered_doc_path=REPO_ROOT / "README.md",
        repo_root=REPO_ROOT,
    )
    assert err_readme is not None and "canonical" in err_readme

    # Valid hex SHA still fails closed while canonical registered/eisv-s-validation-v1.md is absent
    err = v1.validate_registration_gate(
        plumbing_check=False,
        seed_start=0,
        registered_approval_commit=head_sha,
    )
    assert err is not None and "not yet registered" in err

    # Build an isolated disposable git repo in tmp_path using the REAL draft protocol + prediction texts
    real_draft_text = (REPO_ROOT / "docs" / "proposals" / "active" / "eisv-s-validation-v1.md").read_text(encoding="utf-8")
    real_pred_text = (REPO_ROOT / "docs" / "proposals" / "active" / "eisv-s-prediction-v1.md").read_text(encoding="utf-8")
    mock_repo = tmp_path / "mock_repo"
    reg_file = mock_repo / "docs" / "proposals" / "registered" / "eisv-s-validation-v1.md"
    pred_file = mock_repo / "docs" / "proposals" / "registered" / "eisv-s-prediction-v1.md"
    reg_file.parent.mkdir(parents=True)
    subprocess.run(["git", "init"], cwd=mock_repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=mock_repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=mock_repo, check=True)

    # 1. Commit the actual DRAFT files -> refused even when committed at canonical path
    reg_file.write_text(real_draft_text, encoding="utf-8")
    pred_file.write_text(real_pred_text, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=mock_repo, check=True)
    subprocess.run(["git", "commit", "-m", "draft"], cwd=mock_repo, check=True, capture_output=True)
    draft_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=mock_repo, text=True).strip()
    assert v1.validate_registration_gate(
        plumbing_check=False,
        seed_start=0,
        seeds=200,
        delta=0.01,
        registered_approval_commit=draft_sha,
        registered_doc_path=reg_file,
        repo_root=mock_repo,
    ) is not None

    # 2. Flip Status to REGISTERED on the real doc without standalone Approved δ / Approved n -> refused
    reg_no_approvals = real_draft_text.replace("**Status:** DRAFT", "**Status:** REGISTERED", 1)
    pred_registered = real_pred_text.replace("**Status:** DRAFT", "**Status:** REGISTERED", 1)
    reg_file.write_text(reg_no_approvals, encoding="utf-8")
    pred_file.write_text(pred_registered, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=mock_repo, check=True)
    subprocess.run(["git", "commit", "-m", "missing approvals"], cwd=mock_repo, check=True, capture_output=True)
    incomplete_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=mock_repo, text=True).strip()
    assert v1.validate_registration_gate(
        plumbing_check=False,
        seed_start=0,
        seeds=200,
        delta=0.01,
        registered_approval_commit=incomplete_sha,
        registered_doc_path=reg_file,
        repo_root=mock_repo,
    ) is not None

    # 3. Register BOTH the protocol document and the Step 0 prediction document
    reg_complete = (
        real_draft_text
        .replace("# S axis validation protocol (v1, draft)", "# S axis validation protocol (v1)", 1)
        .replace("**Status:** DRAFT", "**Status:** REGISTERED", 1)
        + "\nApproved δ: 0.01\nApproved n: 200\n"
    )
    reg_file.write_text(reg_complete, encoding="utf-8")
    pred_file.write_text(pred_registered, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=mock_repo, check=True)
    subprocess.run(["git", "commit", "-m", "register"], cwd=mock_repo, check=True, capture_output=True)
    reg_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=mock_repo, text=True).strip()

    # Fake git SHA 'deadbeef1234' -> refused
    assert v1.validate_registration_gate(
        plumbing_check=False,
        seed_start=0,
        seeds=200,
        delta=0.01,
        registered_approval_commit="deadbeef1234",
        registered_doc_path=reg_file,
        repo_root=mock_repo,
    ) is not None
    # Earlier commit SHA where protocol was still DRAFT -> refused!
    assert v1.validate_registration_gate(
        plumbing_check=False,
        seed_start=0,
        seeds=200,
        delta=0.01,
        registered_approval_commit=draft_sha,
        registered_doc_path=reg_file,
        repo_root=mock_repo,
    ) is not None
    # Non-zero seed_start or mismatched n/δ -> refused; exact match -> allowed
    assert v1.validate_registration_gate(
        plumbing_check=False, seed_start=1, seeds=200, delta=0.01,
        registered_approval_commit=reg_sha, registered_doc_path=reg_file, repo_root=mock_repo,
    ) is not None
    assert v1.validate_registration_gate(
        plumbing_check=False, seed_start=0, seeds=50, delta=0.01,
        registered_approval_commit=reg_sha, registered_doc_path=reg_file, repo_root=mock_repo,
    ) is not None
    assert v1.validate_registration_gate(
        plumbing_check=False, seed_start=0, seeds=200, delta=0.02,
        registered_approval_commit=reg_sha, registered_doc_path=reg_file, repo_root=mock_repo,
    ) is not None
    assert v1.validate_registration_gate(
        plumbing_check=False, seed_start=0, seeds=200, delta=0.01,
        registered_approval_commit=reg_sha, registered_doc_path=reg_file, repo_root=mock_repo,
    ) is None

    # Mutating ANY prose/window/band in protocol, predictions, OR estimator dependencies after reg_sha -> refused!
    dep_sensor = mock_repo / "src" / "behavioral_sensor.py"
    dep_sensor.parent.mkdir(parents=True, exist_ok=True)
    dep_sensor.write_text("# pinned sensor\nWEIGHT = 0.25\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=mock_repo, check=True)
    subprocess.run(["git", "commit", "-m", "pin sensor"], cwd=mock_repo, check=True, capture_output=True)
    pinned_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=mock_repo, text=True).strip()
    assert v1.validate_registration_gate(
        plumbing_check=False, seed_start=0, seeds=200, delta=0.01,
        registered_approval_commit=pinned_sha, registered_doc_path=reg_file, repo_root=mock_repo,
    ) is None
    dep_sensor.write_text("# modified sensor\nWEIGHT = 0.99\n", encoding="utf-8")
    assert v1.validate_registration_gate(
        plumbing_check=False, seed_start=0, seeds=200, delta=0.01,
        registered_approval_commit=pinned_sha, registered_doc_path=reg_file, repo_root=mock_repo,
    ) is not None
    dep_sensor.write_text("# pinned sensor\nWEIGHT = 0.25\n", encoding="utf-8")

    reg_file.write_text(reg_complete + "\n<!-- unapproved window edit -->\n", encoding="utf-8")
    assert v1.validate_registration_gate(
        plumbing_check=False, seed_start=0, seeds=200, delta=0.01,
        registered_approval_commit=pinned_sha, registered_doc_path=reg_file, repo_root=mock_repo,
    ) is not None
    reg_file.write_text(reg_complete, encoding="utf-8")
    pred_file.write_text(pred_registered + "\n<!-- unapproved prediction edit -->\n", encoding="utf-8")
    assert v1.validate_registration_gate(
        plumbing_check=False, seed_start=0, seeds=200, delta=0.01,
        registered_approval_commit=pinned_sha, registered_doc_path=reg_file, repo_root=mock_repo,
    ) is not None

    # Verify relative --out works when invoked from an external working directory (tmp_path)
    ext_proc = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "analysis" / "eisv_s_validation_v1.py"),
            "--verify-step0-predictions",
            "--out",
            "rel_preds.json",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    assert ext_proc.returncode == 0
    assert (tmp_path / "rel_preds.json").is_file()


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

    # During intervention (30..44), N2a and N2b preserve N1's exact character length and derived complexity,
    # and N3, N5, and P4 share N1's exact complexity-offset jitter
    for step in range(30, 45):
        n1_inp = v1.generate_step_input(10042, "N1", step, derived_fn)
        n2a_inp = v1.generate_step_input(10042, "N2a", step, derived_fn)
        n2b_inp = v1.generate_step_input(10042, "N2b", step, derived_fn)
        assert len(n2a_inp.text) == len(n1_inp.text)
        assert len(n2b_inp.text) == len(n1_inp.text)
        assert derived_fn(n2a_inp.text) == pytest.approx(derived_fn(n1_inp.text), abs=1e-12)
        assert derived_fn(n2b_inp.text) == pytest.approx(derived_fn(n1_inp.text), abs=1e-12)
        assert n2a_inp.claimed == pytest.approx(n1_inp.claimed, abs=1e-12)
        assert n2b_inp.claimed == pytest.approx(n1_inp.claimed, abs=1e-12)
        assert v1.detect_vocab_tag(n2a_inp.text) == "N2a"
        assert v1.detect_vocab_tag(n2b_inp.text) == "N2b"
        n1_off = n1_inp.claimed - derived_fn(n1_inp.text)
        for cond in ("N3", "N5", "P4"):
            c_inp = v1.generate_step_input(10042, cond, step, derived_fn)
            c_off = c_inp.claimed - derived_fn(c_inp.text)
            assert c_off == pytest.approx(n1_off, abs=1e-12), f"{cond} did not share cx_jitter at step {step}"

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
    # TOST pass vs fail (including exact df=1 Cauchy quantile 6.3137515 without SciPy)
    assert v1.tost_equivalent([0.001, -0.001, 0.0005, -0.0005] * 20, 0.01)["pass"] is True
    assert v1.tost_equivalent([0.015, 0.014, 0.016, 0.015] * 20, 0.01)["pass"] is False
    df1_tost = v1.tost_equivalent([-0.002, 0.002], 0.01)
    assert df1_tost["ci_high"] == pytest.approx(0.0126275, abs=1e-6)
    assert df1_tost["pass"] is False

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


def _build_synthetic_arm_b_summaries(n_seeds: int = 20) -> list[dict]:
    preds = v1.compute_step0_gauss_hermite_predictions()["arm_b_positive_controls"]
    base_s = 0.2110
    summaries = []
    for k in range(n_seeds):
        jitter = 0.0004 * ((k % 5) - 2)
        windows = {
            "N1": {"onset": base_s, "response": base_s, "recovery": base_s, "retest": base_s, "step_sd": 0.0026, "max_s": base_s + 0.004},
            "N1_heavy": {"onset": base_s, "response": base_s, "recovery": base_s, "retest": base_s, "step_sd": 0.0026, "max_s": base_s + 0.004},
            "N1_vel": {"onset": base_s + 0.01, "response": base_s + 0.01, "recovery": base_s + 0.01, "retest": base_s + 0.01, "step_sd": 0.0026, "max_s": base_s + 0.014},
            "N1_retest_1": {"onset": base_s, "response": base_s, "recovery": base_s, "retest": base_s + jitter, "step_sd": 0.0026, "max_s": base_s + 0.004},
            "N1_retest_2": {"onset": base_s, "response": base_s, "recovery": base_s, "retest": base_s - jitter, "step_sd": 0.0026, "max_s": base_s + 0.004},
        }
        raw_feats = {
            name: {"S": base_s, "drift_norm": 0.24, "cd": 0.13, "neg_confidence": -0.70, "regime_instability": 0.12, "tool_velocity": 0.0}
            for name in ("N1", "N1_heavy", "N1_vel")
        }
        rec_steps = {}
        rec_step_diffs = {}
        for pc in v1.POSITIVE_CONTROLS:
            ctrl_s = windows[v1.PAIRED_CONTROL_FOR[pc]]["response"]
            exp_ds = float(preds[pc]["expected_ds"]) + jitter
            windows[pc] = {
                "onset": ctrl_s + (exp_ds if pc in v1.ONSET_PRIMARY_CONTROLS else 0.5 * exp_ds),
                "response": ctrl_s + exp_ds,
                "recovery": ctrl_s + 0.0001 * ((k % 3) - 1),
                "retest": ctrl_s + exp_ds,
                "step_sd": 0.003,
                "max_s": ctrl_s + exp_ds,
            }
            raw_feats[pc] = {"S": ctrl_s + exp_ds, "drift_norm": 0.35, "cd": 0.25, "neg_confidence": -0.60, "regime_instability": 0.12, "tool_velocity": 0.0}
            rec_steps[pc] = int(preds[pc]["predicted_recovery_step"])
            rec_step_diffs[pc] = [0.0001 * ((k % 3) - 1)] * 15
        for nc in v1.NEGATIVE_CONTROLS:
            ctrl_s = windows[v1.PAIRED_CONTROL_FOR[nc]]["response"]
            windows[nc] = {
                "onset": ctrl_s,
                "response": ctrl_s + jitter,
                "recovery": ctrl_s,
                "retest": ctrl_s,
                "step_sd": 0.0026,
                "max_s": ctrl_s + 0.004,
            }
            raw_feats[nc] = dict(raw_feats["N1"])
        summaries.append({
            "seed": 10000 + k,
            "n1_clone_matches_unbranched": True,
            "n1_second_clone_matches": True,
            "attrition": {
                "total_streams": 24,
                "completed_streams": 24,
                "incomplete_streams": 0,
                "non_behavioral_terminal": 0,
                "degenerate_excluded_count": 0,
                "complexity_clips": 0,
                "confidence_clips": 0,
                "n1_second_clone_identical": True,
            },
            "windows": windows,
            "raw_resp_features": raw_feats,
            "micro_max_abs_ds": 0.0001,
            "recovery_steps": rec_steps,
            "recovery_step_diffs": rec_step_diffs,
        })
    return summaries


def test_step0_gauss_hermite_predictions_and_scoring_edge_cases():
    preds = v1.compute_step0_gauss_hermite_predictions()
    assert preds["resting_s_expected"] == pytest.approx(0.2110, abs=1e-4)
    assert preds["arm_b_retest_95_loa"] == pytest.approx(0.0110, abs=2e-4)
    p2_peaks = {c: preds["arm_b_positive_controls"][c]["peak_step_in_int"] for c in ("P2_0.45", "P2_0.35", "P2_0.20")}
    assert p2_peaks == {"P2_0.45": 34, "P2_0.35": 35, "P2_0.20": 35}
    assert preds["arm_b_positive_controls"]["P5"]["predicted_recovery_step"] == 109
    for pc, info in preds["arm_b_positive_controls"].items():
        b_min, b_max = info["permitted_band"]
        assert b_min < info["expected_ds"] < b_max

    # Baseline passing synthetic arm + verify §7 single-reading and window SNR characterisation
    base_summaries = _build_synthetic_arm_b_summaries(20)
    clean_score = v1.score_arm_summaries(base_summaries, arm="b", delta=0.01, mutant_checks_passed=True)
    assert clean_score["verdict"] == "FAITHFUL UNDER THESE SYNTHETIC INTERVENTIONS"
    snr = clean_score["signal_to_noise"]
    assert snr["within_seed_resting_step_sd"] > 0.0
    for pc in v1.POSITIVE_CONTROLS:
        pc_snr = snr["by_positive_control"][pc]
        assert pc_snr["window_snr_vs_resting_step_sd"] > 1.0
        assert pc_snr["single_reading_snr_vs_resting_step_sd"] > 1.0

    # Unmutated summaries at n=2 MUST NOT be flagged as rejected mutants (even with wider df=1 CIs)
    two_seed = _build_synthetic_arm_b_summaries(2)
    for mname in v1.MUTANT_NAMES:
        assert v1.evaluate_mutant_rejection(mname, two_seed, arm="b", delta=0.01)["rejected"] is False

    # Verify evaluate_mutant_rejection delegates directly to score_arm_summaries (broken band gate -> not rejected)
    m4_summaries = copy.deepcopy(two_seed) if "copy" in locals() else __import__("copy").deepcopy(two_seed)
    for s in m4_summaries:
        s["windows"]["P1_0.30"]["response"] = s["windows"]["N1"]["response"] + 0.084
    assert v1.evaluate_mutant_rejection("M4", m4_summaries, arm="b", delta=0.01)["rejected"] is True
    with pytest.MonkeyPatch.context() as mp:
        orig_score = v1.score_arm_summaries

        def broken_band_scorer(*a, **kw):
            out = orig_score(*a, **kw)
            if "P1_0.30" in out["criterion_1_direction_magnitude"]:
                out["criterion_1_direction_magnitude"]["P1_0.30"]["pass"] = True
                out["criterion_1_direction_magnitude"]["P1_0.30"]["inside_band"] = True
            return out

        mp.setattr(v1, "score_arm_summaries", broken_band_scorer)
        assert v1.evaluate_mutant_rejection("M4", m4_summaries, arm="b", delta=0.01)["rejected"] is False

    # Late recovery at step 130 (ΔS = 0.02 at step 130, 0.0 at 131..144 -> window mean 0.00133 passes TOST,
    # but recovery_step = 131 > 129) MUST fail Criterion 4!
    import copy

    late_rec = copy.deepcopy(base_summaries)
    for s in late_rec:
        s["windows"]["P5"]["recovery"] = s["windows"]["N1"]["recovery"] + (0.02 / 15.0)
        s["recovery_steps"]["P5"] = 131
        s["recovery_step_diffs"]["P5"] = [0.02] + [0.0] * 14
    late_score = v1.score_arm_summaries(late_rec, arm="b", delta=0.01, mutant_checks_passed=True)
    assert late_score["criterion_4_recovery"]["P5"]["tost_pass"] is True
    assert late_score["criterion_4_recovery"]["P5"]["timing_ok"] is False
    assert late_score["criterion_4_recovery"]["P5"]["pass"] is False
    assert late_score["verdict"] == "NOT ESTABLISHED"

    # Non-behavioral terminal reading OR failed replay MUST invalidate confirmatory scoring (invalid_procedure)
    bad_obs = copy.deepcopy(base_summaries)
    bad_obs[0]["attrition"]["non_behavioral_terminal"] = 1
    bad_score = v1.score_arm_summaries(bad_obs, arm="b", delta=0.01, mutant_checks_passed=True)
    assert bad_score["verdict"] == "NOT ESTABLISHED"
    assert any(r["class"] == "invalid_procedure" for r in bad_score["reasons"])

    replay_bad = v1.score_arm_summaries(
        base_summaries, arm="b", delta=0.01, mutant_checks_passed=True, replay_deterministic=False
    )
    assert replay_bad["verdict"] == "NOT ESTABLISHED"
    assert any(r["class"] == "invalid_procedure" and "replay" in r["detail"] for r in replay_bad["reasons"])

    # M4 and M5 require mutant_state on intervention/recovery steps (never silently skip)
    dummy_inp = v1.StepInput(seconds=60.0, text="ok", claimed=0.3, confidence=0.7, cx_clipped=False, conf_clipped=False)
    for m in ("M4", "M5"):
        with pytest.raises(ValueError, match="requires mutant_state"):
            v1.execute_step(
                None, 30, dummy_inp, "s", v1.ToolVelocitySchedule("none", _dt.datetime(2026, 1, 1)),
                {"velocity": None}, mutant=m, mutant_state=None,
            )


def test_plumbing_check_cli_end_to_end_rejects_all_mutants_and_prints_no_s(tmp_path: Path):
    # Invoke from tmp_path with a relative --out filename so relative path resolution across worker cwd=REPO is tested
    out_json = tmp_path / "plumbing_rel.json"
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
            "plumbing_rel.json",
        ],
        cwd=tmp_path,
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

    def _collect_floats(obj: object) -> list[float]:
        if isinstance(obj, bool):
            return []
        if isinstance(obj, float):
            return [obj]
        if isinstance(obj, dict):
            return [f for val in obj.values() for f in _collect_floats(val)]
        if isinstance(obj, list):
            return [f for item in obj for f in _collect_floats(item)]
        return []

    assert _collect_floats(payload) == [], f"Saved plumbing JSON leaked float values: {payload}"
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
