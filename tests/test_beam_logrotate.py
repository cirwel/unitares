"""Unit tests for copy-truncate BEAM log rotation and its LaunchAgent template."""

from __future__ import annotations

import gzip
import os
import plistlib
import re
import shutil
import stat
import subprocess
import sys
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


def test_lowering_keep_prunes_all_excess_generations_including_keep_zero(tmp_path):
    log = tmp_path / "unitares-portal.log"
    for gen in range(1, 6):
        log.write_text(f"gen-{gen}-" + ("a" * 100), encoding="utf-8")
        res = _run(tmp_path, max_bytes=50, keep=5)
        assert res.returncode == 0, res.stderr + res.stdout

    for n in range(1, 6):
        assert (tmp_path / f"unitares-portal.log.{n}.gz").is_file()

    # Lowering KEEP from 5 -> 2 must prune .3.gz, .4.gz, and .5.gz (not just .3.gz).
    log.write_text("gen-6-" + ("a" * 100), encoding="utf-8")
    res_two = _run(tmp_path, max_bytes=50, keep=2)
    assert res_two.returncode == 0, res_two.stderr + res_two.stdout
    assert gzip.decompress((tmp_path / "unitares-portal.log.1.gz").read_bytes()).startswith(b"gen-6-")
    assert gzip.decompress((tmp_path / "unitares-portal.log.2.gz").read_bytes()).startswith(b"gen-5-")
    for n in (3, 4, 5):
        assert not (tmp_path / f"unitares-portal.log.{n}.gz").exists()

    # Lowering KEEP to 0 must also prune all remaining numbered archives.
    log.write_text("gen-7-" + ("a" * 100), encoding="utf-8")
    res_zero = _run(tmp_path, max_bytes=50, keep=0)
    assert res_zero.returncode == 0, res_zero.stderr + res_zero.stdout
    assert log.stat().st_size == 0
    for n in range(1, 6):
        assert not (tmp_path / f"unitares-portal.log.{n}.gz").exists()


def test_shift_failure_aborts_before_overwriting_gen1_and_preserves_staging(tmp_path):
    log = tmp_path / "unitares-sentinel-beam.log"
    new_payload = "new-payload-" + ("n" * 100) + "\n"
    log.write_text(new_payload, encoding="utf-8")

    gen1 = tmp_path / "unitares-sentinel-beam.log.1.gz"
    gen2 = tmp_path / "unitares-sentinel-beam.log.2.gz"
    gen1.write_bytes(gzip.compress(b"retained-gen-1"))
    gen2.write_bytes(gzip.compress(b"retained-gen-2"))

    real_mv = shutil.which("mv")
    assert real_mv, "mv executable required for test"

    # Fail specifically when shifting .1.gz -> .2.gz (simulating an immutable .2.gz).
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    failing_mv = fake_bin / "mv"
    failing_mv.write_text(
        "#!/bin/sh\n"
        f'case "$*" in *.1.gz*.2.gz) exit 1 ;; *) exec "{real_mv}" "$@" ;; esac\n',
        encoding="utf-8",
    )
    failing_mv.chmod(0o755)

    env = os.environ.copy()
    env.update(
        PATH=f"{fake_bin}:{env.get('PATH', '/usr/bin:/bin')}",
        LOG_DIR=str(tmp_path),
        MAX_BYTES="50",
        KEEP="2",
    )
    res = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True, check=False)
    assert res.returncode == 1
    assert "failed to shift" in res.stderr

    # Existing .1.gz and .2.gz must remain untouched; finalized compressed
    # staging archive must be preserved and recovered on the next healthy run.
    assert gzip.decompress(gen1.read_bytes()) == b"retained-gen-1"
    assert gzip.decompress(gen2.read_bytes()) == b"retained-gen-2"
    pending_gz = list(tmp_path.glob("unitares-sentinel-beam.log.pending.*.gz"))
    assert len(pending_gz) == 1
    assert gzip.decompress(pending_gz[0].read_bytes()).decode("utf-8") == new_payload
    assert [p for p in tmp_path.glob("unitares-sentinel-beam.log.pending.*") if not p.name.endswith(".gz")] == []

    recovered_shift = _run(tmp_path, max_bytes=50, keep=2)
    assert recovered_shift.returncode == 0, recovered_shift.stderr + recovered_shift.stdout
    assert list(tmp_path.glob("unitares-sentinel-beam.log.pending.*")) == []
    assert gzip.decompress(gen1.read_bytes()).decode("utf-8") == new_payload
    assert gzip.decompress(gen2.read_bytes()) == b"retained-gen-1"

    # Directory blocking an archive slot must also fail before overwriting .1.gz.
    dir_case = tmp_path / "dir-slot"
    dir_case.mkdir()
    dir_log = dir_case / "unitares-sentinel-beam.log"
    dir_log.write_text("dir-test-" + ("d" * 100) + "\n", encoding="utf-8")
    dir_gen1 = dir_case / "unitares-sentinel-beam.log.1.gz"
    dir_gen1.write_bytes(gzip.compress(b"keep-gen-1"))
    (dir_case / "unitares-sentinel-beam.log.2.gz").mkdir()

    dir_res = _run(dir_case, max_bytes=50, keep=2)
    assert dir_res.returncode == 1
    assert "is a directory" in dir_res.stderr
    assert gzip.decompress(dir_gen1.read_bytes()) == b"keep-gen-1"
    assert len(list(dir_case.glob("unitares-sentinel-beam.log.pending.*.gz"))) == 1


def test_recovery_after_install_failure_and_mid_shift_crash_does_not_lose_archives(tmp_path):
    log = tmp_path / "unitares-sentinel-beam.log"
    new_payload = "fresh-" + ("f" * 100) + "\n"
    log.write_text(new_payload, encoding="utf-8")

    gen1 = tmp_path / "unitares-sentinel-beam.log.1.gz"
    gen2 = tmp_path / "unitares-sentinel-beam.log.2.gz"
    gen3 = tmp_path / "unitares-sentinel-beam.log.3.gz"
    gen1.write_bytes(gzip.compress(b"archive-A"))
    gen2.write_bytes(gzip.compress(b"archive-B"))
    gen3.write_bytes(gzip.compress(b"archive-C"))

    real_mv = shutil.which("mv")
    assert real_mv, "mv executable required for test"

    # Let finalize (.gz.tmp -> .gz) and shifts (.2 -> .3, .1 -> .2) succeed,
    # then fail ONLY the final atomic install of .pending.*.gz -> .1.gz.
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    failing_install_mv = fake_bin / "mv"
    failing_install_mv.write_text(
        "#!/bin/sh\n"
        f'case "$*" in *.pending.*.gz*.1.gz) exit 1 ;; *) exec "{real_mv}" "$@" ;; esac\n',
        encoding="utf-8",
    )
    failing_install_mv.chmod(0o755)

    env = os.environ.copy()
    env.update(
        PATH=f"{fake_bin}:{env.get('PATH', '/usr/bin:/bin')}",
        LOG_DIR=str(tmp_path),
        MAX_BYTES="50",
        KEEP="3",
    )
    failed = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True, check=False)
    assert failed.returncode == 1
    assert "failed to install" in failed.stderr
    assert not gen1.exists()
    assert gzip.decompress(gen2.read_bytes()) == b"archive-A"
    assert gzip.decompress(gen3.read_bytes()) == b"archive-B"
    # Uncompressed copy is already gone; only the single finalized .pending.*.gz remains.
    assert [p for p in tmp_path.glob("unitares-sentinel-beam.log.pending.*") if not p.name.endswith(".gz")] == []
    assert len(list(tmp_path.glob("unitares-sentinel-beam.log.pending.*.gz"))) == 1

    # Recovery must see slot 1 is already free and atomically rename the single
    # .pending.*.gz into .1.gz without double-shifting A -> 3 (preserving B).
    recovered = _run(tmp_path, max_bytes=50, keep=3)
    assert recovered.returncode == 0, recovered.stderr + recovered.stdout
    assert list(tmp_path.glob("unitares-sentinel-beam.log.pending.*")) == []
    assert gzip.decompress(gen1.read_bytes()).decode("utf-8") == new_payload
    assert gzip.decompress(gen2.read_bytes()) == b"archive-A"
    assert gzip.decompress(gen3.read_bytes()) == b"archive-B"

    # Crash between finalizing .pending.T.gz and unlinking .pending.T: both
    # exist on disk alongside an orphaned .gz.tmp. Recovery must clean up the
    # duplicate and install the snapshot ONCE (never shifting twice).
    dup_dir = tmp_path / "post-compress-crash"
    dup_dir.mkdir()
    (dup_dir / "unitares-sentinel-beam.log").write_text("small\n", encoding="utf-8")
    (dup_dir / "unitares-sentinel-beam.log.1.gz").write_bytes(gzip.compress(b"dup-A"))
    (dup_dir / "unitares-sentinel-beam.log.2.gz").write_bytes(gzip.compress(b"dup-B"))
    stem = dup_dir / "unitares-sentinel-beam.log.pending.20261128T000000Z.xyz999"
    stem.write_text("dup-new\n", encoding="utf-8")
    (dup_dir / f"{stem.name}.gz").write_bytes(gzip.compress(b"dup-new\n"))
    (dup_dir / f"{stem.name}.gz.tmp").write_bytes(b"partial-garbage")

    dup_res = _run(dup_dir, max_bytes=1024, keep=3)
    assert dup_res.returncode == 0, dup_res.stderr + dup_res.stdout
    assert list(dup_dir.glob("unitares-sentinel-beam.log.pending.*")) == []
    assert gzip.decompress((dup_dir / "unitares-sentinel-beam.log.1.gz").read_bytes()) == b"dup-new\n"
    assert gzip.decompress((dup_dir / "unitares-sentinel-beam.log.2.gz").read_bytes()) == b"dup-A"
    assert gzip.decompress((dup_dir / "unitares-sentinel-beam.log.3.gz").read_bytes()) == b"dup-B"

    # Mid-shift crash case: slot 2 is free while 1=A and 3=B exist alongside a
    # finalized pending archive. Recovery must shift only 1 -> 2 and preserve 3=B.
    mid_dir = tmp_path / "mid-shift"
    mid_dir.mkdir()
    (mid_dir / "unitares-sentinel-beam.log").write_text("small\n", encoding="utf-8")
    (mid_dir / "unitares-sentinel-beam.log.1.gz").write_bytes(gzip.compress(b"mid-A"))
    (mid_dir / "unitares-sentinel-beam.log.3.gz").write_bytes(gzip.compress(b"mid-B"))
    (mid_dir / "unitares-sentinel-beam.log.pending.20261128T000000Z.abc123.gz").write_bytes(
        gzip.compress(b"mid-new\n")
    )

    mid_res = _run(mid_dir, max_bytes=1024, keep=3)
    assert mid_res.returncode == 0, mid_res.stderr + mid_res.stdout
    assert list(mid_dir.glob("unitares-sentinel-beam.log.pending.*")) == []
    assert gzip.decompress((mid_dir / "unitares-sentinel-beam.log.1.gz").read_bytes()) == b"mid-new\n"
    assert gzip.decompress((mid_dir / "unitares-sentinel-beam.log.2.gz").read_bytes()) == b"mid-A"
    assert gzip.decompress((mid_dir / "unitares-sentinel-beam.log.3.gz").read_bytes()) == b"mid-B"


def test_truncating_recovery_distinguishes_pre_vs_post_truncate_crash(tmp_path):
    # Case 1: Crash BEFORE truncation completed. Live log still starts with the
    # exact bytes of .truncating.* (plus a newly appended line). Recovery must
    # discard .truncating.* and rotate the live log ONCE so .2.gz retains the
    # previous archive rather than getting pushed out by a duplicate.
    pre_dir = tmp_path / "pre-truncate"
    pre_dir.mkdir()
    pre_log = pre_dir / "unitares-sentinel-beam.log"
    initial_bytes = "line-1-" + ("a" * 80) + "\n"
    full_bytes = initial_bytes + "line-2-appended-after-crash\n"
    pre_log.write_text(full_bytes, encoding="utf-8")
    (pre_dir / "unitares-sentinel-beam.log.1.gz").write_bytes(gzip.compress(b"prev-archive"))
    (pre_dir / "unitares-sentinel-beam.log.truncating.20261128T043000Z.abc123").write_text(
        initial_bytes, encoding="utf-8"
    )

    pre_res = _run(pre_dir, max_bytes=50, keep=2)
    assert pre_res.returncode == 0, pre_res.stderr + pre_res.stdout
    assert list(pre_dir.glob("unitares-sentinel-beam.log.truncating.*")) == []
    assert list(pre_dir.glob("unitares-sentinel-beam.log.pending.*")) == []
    assert pre_log.stat().st_size == 0
    assert gzip.decompress((pre_dir / "unitares-sentinel-beam.log.1.gz").read_bytes()).decode("utf-8") == full_bytes
    assert gzip.decompress((pre_dir / "unitares-sentinel-beam.log.2.gz").read_bytes()) == b"prev-archive"

    # Case 2: Crash AFTER truncation completed (before mv .truncating -> .pending).
    # Live log now has new post-truncate bytes (different prefix). Recovery must
    # promote .truncating.* to .pending.* and archive it without data loss.
    post_dir = tmp_path / "post-truncate"
    post_dir.mkdir()
    post_log = post_dir / "unitares-sentinel-beam.log"
    post_log.write_text("new-post-truncate-line\n", encoding="utf-8")
    (post_dir / "unitares-sentinel-beam.log.1.gz").write_bytes(gzip.compress(b"prev-archive"))
    (post_dir / "unitares-sentinel-beam.log.truncating.20261128T043000Z.def456").write_text(
        "captured-before-truncate-" + ("b" * 80) + "\n", encoding="utf-8"
    )

    post_res = _run(post_dir, max_bytes=1024, keep=2)
    assert post_res.returncode == 0, post_res.stderr + post_res.stdout
    assert list(post_dir.glob("unitares-sentinel-beam.log.truncating.*")) == []
    assert list(post_dir.glob("unitares-sentinel-beam.log.pending.*")) == []
    assert post_log.read_text(encoding="utf-8") == "new-post-truncate-line\n"
    assert gzip.decompress((post_dir / "unitares-sentinel-beam.log.1.gz").read_bytes()).decode("utf-8") == (
        "captured-before-truncate-" + ("b" * 80) + "\n"
    )
    assert gzip.decompress((post_dir / "unitares-sentinel-beam.log.2.gz").read_bytes()) == b"prev-archive"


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

    # Dead PID lock is reclaimed immediately without waiting for LOCK_STALE_SECONDS.
    dead_proc = subprocess.Popen(["/bin/sh", "-c", "exit 0"])
    dead_proc.wait()
    dead_dir = tmp_path / "dead-pid"
    dead_dir.mkdir()
    dead_log = dead_dir / "unitares-sentinel-beam.log"
    dead_log.write_text("d" * 120, encoding="utf-8")
    dead_lock = dead_dir / ".rotate-beam-logs.lock"
    dead_lock.mkdir()
    (dead_lock / "pid").write_text(f"{dead_proc.pid}\n", encoding="utf-8")

    dead_res = _run(dead_dir, max_bytes=50, keep=2)
    assert dead_res.returncode == 0, dead_res.stderr + dead_res.stdout
    assert dead_log.stat().st_size == 0
    assert (dead_dir / "unitares-sentinel-beam.log.1.gz").is_file()
    assert not dead_lock.exists()

    # Aged lock whose PID belongs to an unrelated live process (not
    # rotate-beam-logs) is treated as PID reuse and reclaimed.
    reused_proc = subprocess.Popen(["sleep", "60"])
    try:
        reused_dir = tmp_path / "reused-pid"
        reused_dir.mkdir()
        reused_log = reused_dir / "unitares-sentinel-beam.log"
        reused_log.write_text("r" * 120, encoding="utf-8")
        reused_lock = reused_dir / ".rotate-beam-logs.lock"
        reused_lock.mkdir()
        (reused_lock / "pid").write_text(f"{reused_proc.pid}\n", encoding="utf-8")
        os.utime(reused_lock, (old_ts, old_ts))

        reused_res = _run(reused_dir, max_bytes=50, keep=2)
        assert reused_res.returncode == 0, reused_res.stderr + reused_res.stdout
        assert reused_log.stat().st_size == 0
        assert (reused_dir / "unitares-sentinel-beam.log.1.gz").is_file()
        assert not reused_lock.exists()
    finally:
        reused_proc.terminate()
        reused_proc.wait()

    # Aged lock whose PID is still a live rotate-beam-logs process must NOT be
    # reclaimed (e.g. after machine sleep or slow disk I/O), even when the
    # command line exceeds 80 columns under a narrow terminal width.
    slow_holder = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)", ("/" + "x" * 90 + "/rotate-beam-logs.sh")]
    )
    try:
        slow_dir = tmp_path / "slow-holder"
        slow_dir.mkdir()
        slow_log = slow_dir / "unitares-sentinel-beam.log"
        slow_payload = "s" * 120
        slow_log.write_text(slow_payload, encoding="utf-8")
        slow_lock = slow_dir / ".rotate-beam-logs.lock"
        slow_lock.mkdir()
        (slow_lock / "pid").write_text(f"{slow_holder.pid}\n", encoding="utf-8")
        os.utime(slow_lock, (old_ts, old_ts))

        slow_env = os.environ.copy()
        slow_env.update(LOG_DIR=str(slow_dir), MAX_BYTES="50", KEEP="2", COLUMNS="40")
        slow_res = subprocess.run(["bash", str(SCRIPT)], env=slow_env, capture_output=True, text=True, check=False)
        assert slow_res.returncode == 0
        assert "already running" in slow_res.stderr
        assert slow_lock.is_dir()
        assert slow_log.read_text(encoding="utf-8") == slow_payload
        assert not (slow_dir / "unitares-sentinel-beam.log.1.gz").exists()
    finally:
        slow_holder.terminate()
        slow_holder.wait()

    # LOCK_STALE_SECONDS below the 60s floor is rejected (cannot disable locking).
    for bad_val in ("0", "59", "abc"):
        env = os.environ.copy()
        env.update(LOG_DIR=str(tmp_path), MAX_BYTES="50", KEEP="2", LOCK_STALE_SECONDS=bad_val)
        bad_res = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True, check=False)
        assert bad_res.returncode == 2
        assert "invalid LOCK_STALE_SECONDS" in bad_res.stderr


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
