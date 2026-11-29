"""Unit tests for copy-truncate BEAM log rotation and its LaunchAgent template."""

from __future__ import annotations

import gzip
import os
import plistlib
import re
import shutil
import stat
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "ops" / "rotate-beam-logs.sh"
PLIST_TEMPLATE = REPO / "scripts" / "ops" / "com.unitares.beam-logrotate.plist.template"


def _run(log_dir: Path, *args: str, max_bytes: int = 100, keep: int = 3) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.update(
        LOG_DIR=str(log_dir),
        MAX_BYTES=str(max_bytes),
        KEEP=str(keep),
    )
    return subprocess.run(
        ["bash", str(SCRIPT), *args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_script_is_executable_and_valid_bash():
    assert SCRIPT.is_file()
    assert SCRIPT.stat().st_mode & stat.S_IXUSR
    proc = subprocess.run(["bash", "-n", str(SCRIPT)], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr


def test_copy_truncate_rotates_above_threshold_preserves_inode_and_skips_at_or_below(tmp_path):
    big = tmp_path / "unitares-sentinel-beam.log"
    small = tmp_path / "unitares-lease-plane.log"
    exact = tmp_path / "unitares-agent-orchestrator.log"

    big_payload = "x" * 101 + "\n"
    small_payload = "y" * 50
    exact_payload = "z" * 100

    big.write_text(big_payload, encoding="utf-8")
    small.write_text(small_payload, encoding="utf-8")
    exact.write_text(exact_payload, encoding="utf-8")

    # Hold an open fd on big to verify the inode is preserved across copy-truncate
    # (simulating launchd's held StandardOutPath descriptor).
    with big.open("a", encoding="utf-8") as held_fd:
        inode_before = big.stat().st_ino

        res = _run(tmp_path, max_bytes=100, keep=3)
        assert res.returncode == 0, res.stderr + res.stdout

        assert big.stat().st_ino == inode_before
        assert big.stat().st_size == 0

        gz1 = tmp_path / "unitares-sentinel-beam.log.1.gz"
        assert gz1.is_file()
        assert gzip.decompress(gz1.read_bytes()).decode("utf-8") == big_payload

        # Continued writes through the already-open fd land in the live file.
        held_fd.write("after-rotate\n")
        held_fd.flush()

    assert big.read_text(encoding="utf-8") == "after-rotate\n"
    # Files <= MAX_BYTES are untouched.
    assert small.read_text(encoding="utf-8") == small_payload
    assert not (tmp_path / "unitares-lease-plane.log.1.gz").exists()
    assert exact.read_text(encoding="utf-8") == exact_payload
    assert not (tmp_path / "unitares-agent-orchestrator.log.1.gz").exists()


def test_generations_shift_and_prune_to_keep(tmp_path):
    log = tmp_path / "unitares-portal.log"
    for gen in range(1, 5):
        log.write_text(f"generation-{gen}-" + ("a" * 100), encoding="utf-8")
        res = _run(tmp_path, max_bytes=50, keep=2)
        assert res.returncode == 0, res.stderr + res.stdout

    assert (tmp_path / "unitares-portal.log.1.gz").is_file()
    assert (tmp_path / "unitares-portal.log.2.gz").is_file()
    assert not (tmp_path / "unitares-portal.log.3.gz").exists()

    assert gzip.decompress((tmp_path / "unitares-portal.log.1.gz").read_bytes()).startswith(b"generation-4-")
    assert gzip.decompress((tmp_path / "unitares-portal.log.2.gz").read_bytes()).startswith(b"generation-3-")


def test_dry_run_and_force_flags(tmp_path):
    log = tmp_path / "unitares-dialectic-live.log"
    log.write_text("short\n", encoding="utf-8")

    dry = _run(tmp_path, "--force", "--dry-run", max_bytes=1024, keep=2)
    assert dry.returncode == 0
    assert "would rotate" in dry.stdout
    assert log.read_text(encoding="utf-8") == "short\n"
    assert not (tmp_path / "unitares-dialectic-live.log.1.gz").exists()

    forced = _run(tmp_path, "--force", max_bytes=1024, keep=2)
    assert forced.returncode == 0
    assert log.stat().st_size == 0
    assert gzip.decompress((tmp_path / "unitares-dialectic-live.log.1.gz").read_bytes()) == b"short\n"


def test_gzip_failure_preserves_staging_copy_and_existing_generations(tmp_path):
    log = tmp_path / "unitares-lease-plane.log"
    payload = "critical-log-line-" + ("x" * 100) + "\n"
    log.write_text(payload, encoding="utf-8")

    # Seed existing rotated generations that must not be shifted/overwritten on failure.
    gen1 = tmp_path / "unitares-lease-plane.log.1.gz"
    gen2 = tmp_path / "unitares-lease-plane.log.2.gz"
    gen1.write_bytes(gzip.compress(b"old-gen-1"))
    gen2.write_bytes(gzip.compress(b"old-gen-2"))

    # Shadow gzip with a failing stub while keeping standard utilities reachable.
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    bad_gzip = fake_bin / "gzip"
    bad_gzip.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    bad_gzip.chmod(0o755)

    env = os.environ.copy()
    env.update(
        PATH=f"{fake_bin}:{env.get('PATH', '/usr/bin:/bin')}",
        LOG_DIR=str(tmp_path),
        MAX_BYTES="50",
        KEEP="2",
    )
    res = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True, check=False)
    assert res.returncode == 1
    assert "preserved uncompressed copy" in res.stderr

    # Existing generations must remain intact (not shifted/lost).
    assert gzip.decompress(gen1.read_bytes()) == b"old-gen-1"
    assert gzip.decompress(gen2.read_bytes()) == b"old-gen-2"
    assert not (tmp_path / "unitares-lease-plane.log.3.gz").exists()

    # The uncompressed staging copy must still exist with the original content.
    preserved = list(tmp_path.glob("unitares-lease-plane.log.pending.*"))
    assert len(preserved) == 1
    assert preserved[0].read_text(encoding="utf-8") == payload

    # Once gzip works again, the next run automatically recovers the preserved
    # staging copy into .1.gz even when the live log is still empty/small.
    recovery = _run(tmp_path, max_bytes=50, keep=2)
    assert recovery.returncode == 0, recovery.stderr + recovery.stdout
    assert list(tmp_path.glob("unitares-lease-plane.log.pending.*")) == []
    assert gzip.decompress(gen1.read_bytes()).decode("utf-8") == payload
    assert gzip.decompress(gen2.read_bytes()) == b"old-gen-1"
    assert not (tmp_path / "unitares-lease-plane.log.3.gz").exists()


def test_recovery_orders_multiple_pending_files_oldest_first_and_ignores_partial_copies(tmp_path):
    log = tmp_path / "unitares-wave3a-handlers.log"
    log.write_text("small\n", encoding="utf-8")

    # Seed two pending files whose lexicographic names contradict their mtimes:
    # "zzzzzz" sorts AFTER "aaaaaa" by name, but has an older mtime. Recovery
    # must sort by mtime oldest-first so the newer copy lands in .1.gz and the
    # older one in .2.gz.
    older = tmp_path / "unitares-wave3a-handlers.log.pending.zzzzzz"
    newer = tmp_path / "unitares-wave3a-handlers.log.pending.aaaaaa"
    partial = tmp_path / "unitares-wave3a-handlers.log.copying.abcdef"
    older.write_text("older-log-body\n", encoding="utf-8")
    newer.write_text("newer-log-body\n", encoding="utf-8")
    partial.write_text("partial-interrupted-copy\n", encoding="utf-8")

    os.utime(older, (1_700_000_100, 1_700_000_100))
    os.utime(newer, (1_700_000_200, 1_700_000_200))

    res = _run(tmp_path, max_bytes=1024, keep=2)
    assert res.returncode == 0, res.stderr + res.stdout

    # Partial .copying.* file is removed without being archived.
    assert not partial.exists()
    assert list(tmp_path.glob("unitares-wave3a-handlers.log.pending.*")) == []
    assert gzip.decompress((tmp_path / "unitares-wave3a-handlers.log.1.gz").read_bytes()) == b"newer-log-body\n"
    assert gzip.decompress((tmp_path / "unitares-wave3a-handlers.log.2.gz").read_bytes()) == b"older-log-body\n"


def test_lock_prevents_concurrent_runs_without_disturbing_active_holder(tmp_path):
    log = tmp_path / "unitares-sentinel-beam.log"
    payload = "x" * 200
    log.write_text(payload, encoding="utf-8")

    lock_dir = tmp_path / ".rotate-beam-logs.lock"
    lock_dir.mkdir()
    # Current test process PID is live, simulating an active concurrent run.
    (lock_dir / "pid").write_text(f"{os.getpid()}\n", encoding="utf-8")

    res = _run(tmp_path, max_bytes=50, keep=2)
    assert res.returncode == 0
    assert "already running" in res.stderr
    assert lock_dir.is_dir()
    assert log.read_text(encoding="utf-8") == payload
    assert not (tmp_path / "unitares-sentinel-beam.log.1.gz").exists()


def test_lock_error_exits_nonzero_and_stale_locks_are_reclaimed(tmp_path):
    # A non-directory blocking the lock path causes mkdir to fail for a
    # non-existence reason (works even under root in CI): must exit non-zero.
    blocked_dir = tmp_path / "blocked"
    blocked_dir.mkdir()
    (blocked_dir / ".rotate-beam-logs.lock").write_text("not-a-dir\n", encoding="utf-8")
    blocked = _run(blocked_dir, max_bytes=50, keep=2)
    assert blocked.returncode == 1
    assert "cannot create lock directory" in blocked.stderr

    # Unwritable LOG_DIR also exits non-zero when running non-root.
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        ro_dir = tmp_path / "readonly"
        ro_dir.mkdir()
        ro_dir.chmod(0o555)
        try:
            unwritable = _run(ro_dir, max_bytes=50, keep=2)
            assert unwritable.returncode == 1
            assert "cannot create lock directory" in unwritable.stderr
        finally:
            ro_dir.chmod(0o755)

    # Stale lock with missing pid file aged > 60s is reclaimed and log rotates.
    stale_dir = tmp_path / "stale"
    stale_dir.mkdir()
    log = stale_dir / "unitares-sentinel-beam.log"
    log.write_text("x" * 120, encoding="utf-8")
    stale_lock = stale_dir / ".rotate-beam-logs.lock"
    stale_lock.mkdir()
    old_ts = 1_700_000_000
    os.utime(stale_lock, (old_ts, old_ts))

    reclaimed = _run(stale_dir, max_bytes=50, keep=2)
    assert reclaimed.returncode == 0, reclaimed.stderr + reclaimed.stdout
    assert log.stat().st_size == 0
    assert (stale_dir / "unitares-sentinel-beam.log.1.gz").is_file()
    assert not stale_lock.exists()


def test_partial_recovery_failure_stops_before_newer_pending_and_live_log(tmp_path):
    log = tmp_path / "unitares-sentinel-beam.log"
    live_payload = "live-" + ("y" * 100) + "\n"
    log.write_text(live_payload, encoding="utf-8")

    older = tmp_path / "unitares-sentinel-beam.log.pending.zzzzzz"
    newer = tmp_path / "unitares-sentinel-beam.log.pending.aaaaaa"
    older.write_text("older-body\n", encoding="utf-8")
    newer.write_text("newer-body\n", encoding="utf-8")
    os.utime(older, (1_700_000_100, 1_700_000_100))
    os.utime(newer, (1_700_000_200, 1_700_000_200))

    real_gzip = shutil.which("gzip")
    assert real_gzip, "gzip executable required for test"

    # Fail only on the older file; succeed on anything else. If recovery kept
    # going, newer or live_payload would be archived ahead of older.
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    selective_gzip = fake_bin / "gzip"
    selective_gzip.write_text(
        "#!/bin/sh\n"
        f'case "$2" in *zzzzzz) exit 1 ;; *) exec "{real_gzip}" "$@" ;; esac\n',
        encoding="utf-8",
    )
    selective_gzip.chmod(0o755)

    env = os.environ.copy()
    env.update(
        PATH=f"{fake_bin}:{env.get('PATH', '/usr/bin:/bin')}",
        LOG_DIR=str(tmp_path),
        MAX_BYTES="50",
        KEEP="2",
    )
    res = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True, check=False)
    assert res.returncode == 1
    assert older.is_file()
    assert newer.is_file()
    assert log.read_text(encoding="utf-8") == live_payload
    assert not (tmp_path / "unitares-sentinel-beam.log.1.gz").exists()


def test_non_regular_copying_entry_does_not_abort_rotation(tmp_path):
    first = tmp_path / "unitares-sentinel-beam.log"
    second = tmp_path / "unitares-lease-plane.log"
    first.write_text("a" * 100, encoding="utf-8")
    second.write_text("b" * 100, encoding="utf-8")

    # A symlink named *.copying.* must be skipped cleanly without aborting the run.
    target = tmp_path / "elsewhere.txt"
    target.write_text("keep-me\n", encoding="utf-8")
    (tmp_path / "unitares-sentinel-beam.log.copying.link").symlink_to(target)

    res = _run(tmp_path, max_bytes=50, keep=2)
    assert res.returncode == 0, res.stderr + res.stdout
    assert target.read_text(encoding="utf-8") == "keep-me\n"
    assert (tmp_path / "unitares-sentinel-beam.log.1.gz").is_file()
    assert (tmp_path / "unitares-lease-plane.log.1.gz").is_file()


def test_plist_template_is_valid_and_operator_neutral():
    raw = PLIST_TEMPLATE.read_text(encoding="utf-8")
    for value in re.findall(r"<string>([^<]*)</string>", raw):
        assert "/Users/" not in value, value
    assert not re.search(r"(?:\$HOME|~)/projects", raw)

    rendered = raw.replace("__UNITARES_ROOT__", "/srv/unitares").replace("__HOME__", "/home/operator")
    doc = plistlib.loads(rendered.encode("utf-8"))
    assert doc["Label"] == "com.unitares.beam-logrotate"
    assert doc["ProgramArguments"] == ["/bin/bash", "/srv/unitares/scripts/ops/rotate-beam-logs.sh"]
    assert doc["StartCalendarInterval"] == {"Hour": 4, "Minute": 30}
    assert doc["RunAtLoad"] is False
    assert "UNITARES_SECRETS_ENV" not in doc.get("EnvironmentVariables", {})
