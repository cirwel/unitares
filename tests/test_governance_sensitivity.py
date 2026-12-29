"""Tests for scripts/dev/check_governance_sensitivity.sh and its manifest."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent.parent
CHECKER = REPO_ROOT / "scripts" / "dev" / "check_governance_sensitivity.sh"


def _run_checker(
    *args: str,
    root: Path = REPO_ROOT,
    manifest: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["GOVERNANCE_SENSITIVITY_ROOT"] = str(root)
    if manifest is not None:
        env["GOVERNANCE_SENSITIVITY_MANIFEST"] = str(manifest)
    return subprocess.run(
        ["bash", str(CHECKER), *args],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_live_manifest_passes_check() -> None:
    res = _run_checker("--check")
    assert res.returncode == 0, res.stderr
    assert "paths and static declarations all verified" in res.stdout


def test_check_rejects_missing_file_and_malformed_row(tmp_path: Path) -> None:
    manifest = tmp_path / "manifest.tsv"
    manifest.write_text("src/does_not_exist.py\tFOO\tmissing file probe\n", encoding="utf-8")
    res = _run_checker("--check", root=tmp_path, manifest=manifest)
    assert res.returncode == 1
    assert "names a missing path: src/does_not_exist.py" in res.stderr

    bad_manifest = tmp_path / "bad_manifest.tsv"
    bad_manifest.write_text("only_two_columns\tFOO\n", encoding="utf-8")
    res_bad = _run_checker("--check", root=tmp_path, manifest=bad_manifest)
    assert res_bad.returncode == 1
    assert "expected 3 non-empty tab-separated columns" in res_bad.stderr


def test_check_rejects_hollow_reexport_after_modular_extraction(tmp_path: Path) -> None:
    """Regression for #3169/#1671: a `from other import X as X` re-export must fail --check."""
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    (src_dir / "extracted_owner.py").write_text(
        "_MIN_TACTICAL_EVIDENCE_WEIGHT = 0.65\n",
        encoding="utf-8",
    )
    (src_dir / "legacy_handler.py").write_text(
        "from src.extracted_owner import (\n"
        "    _MIN_TACTICAL_EVIDENCE_WEIGHT as _MIN_TACTICAL_EVIDENCE_WEIGHT,\n"
        ")\n",
        encoding="utf-8",
    )
    manifest = tmp_path / "manifest.tsv"
    manifest.write_text(
        "src/legacy_handler.py\t_MIN_TACTICAL_EVIDENCE_WEIGHT\textracted constant left as re-export\n",
        encoding="utf-8",
    )
    res = _run_checker("--check", root=tmp_path, manifest=manifest)
    assert res.returncode == 1
    assert "not statically declared in src/legacy_handler.py" in res.stderr
    assert "_MIN_TACTICAL_EVIDENCE_WEIGHT" in res.stderr

    manifest.write_text(
        "src/extracted_owner.py\t_MIN_TACTICAL_EVIDENCE_WEIGHT\tanchored to defining module\n",
        encoding="utf-8",
    )
    res_fixed = _run_checker("--check", root=tmp_path, manifest=manifest)
    assert res_fixed.returncode == 0, res_fixed.stderr


def test_check_accepts_static_top_level_dataclass_method_and_init_declarations(tmp_path: Path) -> None:
    mod = tmp_path / "monitor.py"
    mod.write_text(
        "from dataclasses import dataclass\n"
        "\n"
        "BASE_TAGS = frozenset({'ephemeral', 'scratch'})\n"
        "\n"
        "@dataclass\n"
        "class Config:\n"
        "    DT = 0.1\n"
        "    DT_EXPECTED = 15.0\n"
        "    DT_MAX = 1.0\n"
        "    ARM_SECONDS = DT_MAX * DT_EXPECTED / DT\n"
        "\n"
        "class Monitor:\n"
        "    def __init__(self) -> None:\n"
        "        self._window_remaining: int = 0\n"
        "    async def _gate_effect(self) -> bool:\n"
        "        return True\n"
        "\n"
        "def top_helper() -> bool:\n"
        "    return True\n",
        encoding="utf-8",
    )
    manifest = tmp_path / "manifest.tsv"
    manifest.write_text(
        "monitor.py\tBASE_TAGS|DT_MAX|ARM_SECONDS|_window_remaining|_gate_effect|top_helper\tvalid static declarations\n",
        encoding="utf-8",
    )
    res = _run_checker("--check", root=tmp_path, manifest=manifest)
    assert res.returncode == 0, res.stderr


def test_check_rejects_aliases_control_flow_blocks_rebinds_and_local_shadows(tmp_path: Path) -> None:
    """Aliases, annotation-only decls, nested locals, multi-binds, and if/try/with/loop blocks fail by design."""
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    (src_dir / "real_owner.py").write_text("A = 1\nB = 2\nC = 3\nD = 4\nE = 5\n", encoding="utf-8")
    (src_dir / "shim.py").write_text(
        "import contextlib\n"
        "import src.real_owner as owner\n"
        "from src.real_owner import B as _B, C\n"
        "A = owner.A\n"
        "B = _B\n"
        "C: int\n"
        "G = getattr(owner, 'A')\n"
        "D = 99\n"
        "from src.real_owner import D\n"
        "REBOUND = 1\n"
        "REBOUND = 2\n"
        "DELETED = 1\n"
        "del DELETED\n"
        "def unrelated_helper() -> int:\n"
        "    LOCAL_ONLY = 42\n"
        "    return LOCAL_ONLY\n"
        "if True:\n"
        "    IF_WRAPPED = 0.65\n"
        "try:\n"
        "    from src.real_owner import E as FALLBACK_E\n"
        "except ImportError:\n"
        "    FALLBACK_E = 5\n"
        "with contextlib.nullcontext():\n"
        "    WITH_WRAPPED = 0.65\n"
        "for _ in range(1):\n"
        "    LOOP_WRAPPED = 0.65\n"
        "TUPLE_A, TUPLE_B = 1, 2\n"
        "def fake_decorator(fn):\n"
        "    return fn\n"
        "@fake_decorator\n"
        "def DECORATED_FN() -> bool:\n"
        "    return True\n",
        encoding="utf-8",
    )
    rejected = (
        "A",
        "B",
        "C",
        "G",
        "D",
        "REBOUND",
        "DELETED",
        "LOCAL_ONLY",
        "IF_WRAPPED",
        "FALLBACK_E",
        "WITH_WRAPPED",
        "LOOP_WRAPPED",
        "TUPLE_A",
        "DECORATED_FN",
    )
    for sym in rejected:
        manifest = tmp_path / f"manifest_{sym}.tsv"
        manifest.write_text(f"src/shim.py\t{sym}\tprobe {sym}\n", encoding="utf-8")
        res = _run_checker("--check", root=tmp_path, manifest=manifest)
        assert res.returncode == 1, f"expected {sym} in shim.py to be rejected"
        assert "not statically declared in src/shim.py" in res.stderr


def test_check_verifies_anchored_static_dict_lookups_and_rejects_unanchored_or_stale_keys(
    tmp_path: Path,
) -> None:
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    (src_dir / "__init__.py").write_text("", encoding="utf-8")
    (src_dir / "policy_table.py").write_text(
        "LOW = 'low'\n"
        "HIGH = 'high'\n"
        "WEIGHTS = {LOW: 0.2, HIGH: 0.8}\n",
        encoding="utf-8",
    )
    (src_dir / "consumer.py").write_text(
        "from src.policy_table import WEIGHTS, HIGH\n"
        "ADMISSION_FLOOR = WEIGHTS[HIGH]\n",
        encoding="utf-8",
    )
    # Unanchored WEIGHTS must fail even when consumer imports a valid dict.
    unanchored = tmp_path / "manifest_unanchored.tsv"
    unanchored.write_text(
        "src/consumer.py\tADMISSION_FLOOR\tderived from unanchored table\n",
        encoding="utf-8",
    )
    res_unanchored = _run_checker("--check", root=tmp_path, manifest=unanchored)
    assert res_unanchored.returncode == 1
    assert "not statically declared in src/consumer.py" in res_unanchored.stderr

    # Anchoring WEIGHTS (even if consumer row appears first in the manifest) passes.
    anchored = tmp_path / "manifest_anchored.tsv"
    anchored.write_text(
        "src/consumer.py\tADMISSION_FLOOR\tderived from anchored table\n"
        "src/policy_table.py\tWEIGHTS\tanchored policy table\n",
        encoding="utf-8",
    )
    res_anchored = _run_checker("--check", root=tmp_path, manifest=anchored)
    assert res_anchored.returncode == 0, res_anchored.stderr

    # Missing key or rebound key in the source module fails static resolution.
    (src_dir / "bad_key_consumer.py").write_text(
        "from src.policy_table import WEIGHTS\n"
        "MISSING_KEY_FLOOR = WEIGHTS['nonexistent']\n",
        encoding="utf-8",
    )
    missing_key = tmp_path / "manifest_missing_key.tsv"
    missing_key.write_text(
        "src/policy_table.py\tWEIGHTS\tanchored policy table\n"
        "src/bad_key_consumer.py\tMISSING_KEY_FLOOR\tmissing key probe\n",
        encoding="utf-8",
    )
    res_missing = _run_checker("--check", root=tmp_path, manifest=missing_key)
    assert res_missing.returncode == 1

    (src_dir / "rebound_key_table.py").write_text(
        "LOW = 'low'\n"
        "HIGH = 'high'\n"
        "WEIGHTS = {LOW: 0.2, HIGH: 0.8}\n"
        "HIGH = 'missing'\n",
        encoding="utf-8",
    )
    (src_dir / "rebound_key_consumer.py").write_text(
        "from src.rebound_key_table import WEIGHTS, HIGH\n"
        "STALE_FLOOR = WEIGHTS[HIGH]\n",
        encoding="utf-8",
    )
    rebound_key = tmp_path / "manifest_rebound_key.tsv"
    rebound_key.write_text(
        "src/rebound_key_table.py\tWEIGHTS\tanchored policy table\n"
        "src/rebound_key_consumer.py\tSTALE_FLOOR\trebound key probe\n",
        encoding="utf-8",
    )
    res_rebound = _run_checker("--check", root=tmp_path, manifest=rebound_key)
    assert res_rebound.returncode == 1


def test_diff_mode_flags_symbol_and_whole_file_touches(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True)

    (tmp_path / "gates.py").write_text("FLOOR = 0.65\nUNRELATED = 1\n", encoding="utf-8")
    (tmp_path / "test_anti_gaming.py").write_text("def test_gate():\n    assert True\n", encoding="utf-8")
    manifest = tmp_path / "manifest.tsv"
    manifest.write_text(
        "gates.py\tFLOOR\tadmission floor\n"
        "test_anti_gaming.py\t-\tanti-gaming test\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "base"], cwd=tmp_path, check=True)

    (tmp_path / "gates.py").write_text("FLOOR = 0.65\nUNRELATED = 2\n", encoding="utf-8")
    (tmp_path / "test_anti_gaming.py").write_text("def test_gate():\n    assert 1 == 1\n", encoding="utf-8")
    subprocess.run(["git", "commit", "-qam", "unrelated + test"], cwd=tmp_path, check=True)

    res1 = _run_checker("--diff", "HEAD~1", root=tmp_path, manifest=manifest)
    assert res1.returncode == 0
    assert "gates.py\t" not in res1.stdout
    assert "test_anti_gaming.py\tanti-gaming test" in res1.stdout

    (tmp_path / "gates.py").write_text("FLOOR = 0.35\nUNRELATED = 2\n", encoding="utf-8")
    subprocess.run(["git", "commit", "-qam", "weaken floor"], cwd=tmp_path, check=True)

    res2 = _run_checker("--diff", "HEAD~1", root=tmp_path, manifest=manifest)
    assert res2.returncode == 0
    assert "gates.py\tadmission floor" in res2.stdout
