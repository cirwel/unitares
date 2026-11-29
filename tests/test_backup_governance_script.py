"""Hermetic tests for scripts/ops/backup_governance.sh."""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKUP_SCRIPT = ROOT / "scripts" / "ops" / "backup_governance.sh"
HEALTH_SCRIPT = ROOT / "scripts" / "ops" / "check_governance_backup_health.sh"


def _write_fake_pg_bin(bin_dir: Path) -> Path:
    pg_isready = bin_dir / "pg_isready"
    pg_isready.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    pg_isready.chmod(0o755)

    pg_dump = bin_dir / "pg_dump"
    pg_dump.write_text(
        """#!/usr/bin/env python3
import os, sys

mode = os.environ.get("FAKE_PG_DUMP_MODE", "ok")
if mode == "exit_nonzero_after_trailer":
    sys.stdout.write("-- PostgreSQL database dump\\nSELECT 1;\\n-- PostgreSQL database dump complete\\n")
    sys.stdout.flush()
    sys.exit(2)
if mode == "truncated":
    sys.stdout.write("-- partial dump without completion marker\\n")
    sys.exit(0)
sys.stdout.write("-- PostgreSQL database dump\\nSELECT 1;\\n-- PostgreSQL database dump complete\\n")
sys.exit(0)
""",
        encoding="utf-8",
    )
    pg_dump.chmod(0o755)
    return bin_dir


def _run_backup(tmp_path: Path, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    pg_bin = _write_fake_pg_bin(tmp_path / "pg_bin") if (tmp_path / "pg_bin").exists() else None
    if pg_bin is None:
        (tmp_path / "pg_bin").mkdir(parents=True, exist_ok=True)
        pg_bin = _write_fake_pg_bin(tmp_path / "pg_bin")

    backup_dir = tmp_path / "backups"
    env = {
        **os.environ,
        "PG_BIN": str(pg_bin),
        "BACKUP_DIR": str(backup_dir),
        "DUMP_RETRIES": "1",
        "DUMP_RETRY_SLEEP_SEC": "0",
        "UNITARES_BACKUP_NO_ALERT": "1",
    }
    if extra_env:
        env.update(extra_env)

    # Run under permissive ambient umask 022 to verify script sets umask 077 + chmod 600/700.
    return subprocess.run(
        ["bash", "-c", f'umask 022 && exec bash "{BACKUP_SCRIPT}"'],
        cwd="/",
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_backup_governance_enforces_0700_dir_and_0600_artifacts_and_remediates_0644(tmp_path: Path):
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir(mode=0o755)

    # Pre-seed world-readable (0644) legacy dump and status files.
    legacy_dump = backup_dir / "governance_20260101_0300.sql.gz"
    legacy_dump.write_bytes(b"legacy")
    legacy_dump.chmod(0o644)
    for name in ("last_backup_status.json", "last_backup_success.txt", "backup.log"):
        f = backup_dir / name
        f.write_text("old\n", encoding="utf-8")
        f.chmod(0o644)

    res = _run_backup(tmp_path)
    assert res.returncode == 0, res.stderr

    assert stat.S_IMODE(backup_dir.stat().st_mode) == 0o700
    dumps = sorted(backup_dir.glob("governance_*.sql.gz"))
    assert len(dumps) == 2
    assert list(backup_dir.glob(".governance_*.tmp.*")) == []

    for artifact in (
        *dumps,
        backup_dir / "last_backup_status.json",
        backup_dir / "last_backup_success.txt",
        backup_dir / "backup.log",
    ):
        mode = stat.S_IMODE(artifact.stat().st_mode)
        assert mode == 0o600, f"{artifact.name} expected 0600, got {oct(mode)}"

    status = json.loads((backup_dir / "last_backup_status.json").read_text(encoding="utf-8"))
    assert status["status"] == "ok"

    health = subprocess.run(
        ["bash", str(HEALTH_SCRIPT)],
        env={**os.environ, "BACKUP_DIR": str(backup_dir)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert health.returncode == 0, health.stderr


def test_backup_governance_rejects_failed_or_truncated_pg_dump_without_advancing_success(tmp_path: Path):
    for bad_mode in ("exit_nonzero_after_trailer", "truncated"):
        case_dir = tmp_path / bad_mode
        backup_dir = case_dir / "backups"
        backup_dir.mkdir(parents=True)
        prior_ts = "2026-11-27T03:00:00Z"
        (backup_dir / "last_backup_success.txt").write_text(prior_ts + "\n", encoding="utf-8")

        res = _run_backup(case_dir, {"FAKE_PG_DUMP_MODE": bad_mode})
        assert res.returncode != 0
        assert list(backup_dir.glob("governance_*.sql.gz")) == []
        assert list(backup_dir.glob(".governance_*.tmp.*")) == []
        assert (backup_dir / "last_backup_success.txt").read_text(encoding="utf-8").strip() == prior_ts

        status = json.loads((backup_dir / "last_backup_status.json").read_text(encoding="utf-8"))
        assert status["status"] == "error"
        assert stat.S_IMODE((backup_dir / "last_backup_status.json").stat().st_mode) == 0o600


def test_backup_governance_prunes_paths_with_spaces_safely_and_validates_keep_days(tmp_path: Path):
    import time

    spaced_root = tmp_path / "dir with spaces"
    spaced_root.mkdir(parents=True)
    sibling_canary = tmp_path / "dir"
    sibling_canary.write_text("must-survive\n", encoding="utf-8")

    backup_dir = spaced_root / "governance backups"
    backup_dir.mkdir(parents=True)

    # Seed 3 older dumps and a >24h orphaned staging file + 250-line 0644 launchd log.
    now = time.time()
    for idx in range(3):
        p = backup_dir / f"governance_2026010{idx + 1}_030000.sql.gz"
        p.write_bytes(b"old")
        os.utime(p, (now - 86400 * (10 - idx), now - 86400 * (10 - idx)))

    stale_tmp = backup_dir / ".governance_20260101_030000.sql.gz.tmp.99999"
    stale_tmp.write_bytes(b"orphaned-stage")
    os.utime(stale_tmp, (now - 90000, now - 90000))  # 25h old (> 1440 min)

    launchd_log = backup_dir / "backup-launchd.log"
    launchd_log.write_text("line\n" * 250, encoding="utf-8")
    launchd_log.chmod(0o644)

    pg_bin = _write_fake_pg_bin(tmp_path / "pg_bin_spaced") if (tmp_path / "pg_bin_spaced").exists() else None
    if pg_bin is None:
        (tmp_path / "pg_bin_spaced").mkdir(parents=True, exist_ok=True)
        pg_bin = _write_fake_pg_bin(tmp_path / "pg_bin_spaced")

    res = subprocess.run(
        ["bash", "-c", f'umask 022 && exec bash "{BACKUP_SCRIPT}"'],
        cwd="/",
        env={
            **os.environ,
            "PG_BIN": str(pg_bin),
            "BACKUP_DIR": str(backup_dir),
            "KEEP_DAYS": "2",
            "DUMP_RETRIES": "1",
            "DUMP_RETRY_SLEEP_SEC": "0",
            "UNITARES_BACKUP_NO_ALERT": "1",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    assert sibling_canary.exists(), "space-containing BACKUP_DIR must never word-split rm onto sibling paths"
    assert not stale_tmp.exists(), ">24h orphaned staging file should be swept"
    assert len(list(backup_dir.glob("governance_*.sql.gz"))) == 2
    assert stat.S_IMODE(launchd_log.stat().st_mode) == 0o600
    assert len(launchd_log.read_text(encoding="utf-8").splitlines()) == 200

    # KEEP_DAYS=0, 00, 000, negative, or non-numeric must fail closed before touching backups.
    for invalid_keep in ("0", "00", "000", "-1", "abc"):
        bad_keep = _run_backup(tmp_path / f"bad_keep_{invalid_keep}", {"KEEP_DAYS": invalid_keep})
        assert bad_keep.returncode != 0, f"KEEP_DAYS={invalid_keep} should fail closed"

    # Leading-zero decimal values like 08 or 010 must parse in base 10 without octal/arithmetic errors.
    octal_trap = _run_backup(tmp_path / "leading_zero_08", {"KEEP_DAYS": "08"})
    assert octal_trap.returncode == 0, octal_trap.stderr

